#!/usr/bin/env python3
"""Render an Agensh team Compose stack: shared services, the model proxy and one worker/router pair per agent.

    gen_compose_prod.py --benchmark programbench --env-file .env.<profile> --output out/compose/<profile>.yml

The stack itself is benchmark-neutral. A benchmark describes what it adds in
tasks/<benchmark>/compose_profile.py as PROFILE, a dict whose fields DEFAULT_PROFILE lists.
Relative paths in the output resolve against core/docker/, the Compose project directory
(`docker compose --project-directory core/docker -f <output>`).
"""

import argparse
import importlib.util
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'core/agent'))
from harness_config import load_config, mcp_tool_prefix  # noqa: E402

HARNESSES = ('pi', 'copilot', 'codex', 'claude')
ALLOWLIST_PROXY = 'http://egress-filter:3128'
MODEL_ROUTE = 'http://egress-proxy:4180/raw'
NETWORK_MODES = ('offline', 'open', 'allowlist')
# The ports of a Linux bridge, so the containers one network of a stack holds.
BRIDGE_PORTS = 1023
# Tools that ask a human; no one answers in a team run, so the proxy removes them from requests.
DISABLED_TOOLS = ('functions.request_user_input,functions.request_user_input_async,'
                  'request_user_input,request_user_input_async')

# What a benchmark's PROFILE may set; these are the neutral values.
DEFAULT_PROFILE = dict(
    board='team',                       # shared context board id (BOARD_ID overrides)
    channel='team-task',                # Mattermost task channel name (CHANNEL_NAME overrides)
    workers_variable='AGENSH_WORKERS',  # the variable of the env file that holds the team's size
    brief=None,                         # benchmark brief, mounted at /opt/agensh/prompts/benchmark_brief.md
                                        # (the role itself is the run's skills': /opt/skills/prompts/agents.md)
    agent_mounts=(),                    # more worker volumes ("source:target[:mode]")
    agent_environment={},               # more worker environment
    agent_entrypoint=None,              # a worker entrypoint other than the image's
    archive_ignored='true',             # whether shutdown archives keep Git-ignored workspace files
    router_environment={},              # more router environment
    secret_service_environment={},      # more identity service environment
    host_gateway=True,                  # workers and routers resolve host.docker.internal
    act_runner=False,                   # may run a Gitea Actions runner (only with AGENSH_CI_GATE, see ACT_RUNNER)
    subnets={},                         # fixed subnets for the default/egress/edge networks
    public_port_variable=None,          # env-file variable naming an extra published Gitea port
    slice='',                           # cgroup parent of every container ('' = Docker's own)
    proxy=dict(
        image='python:3.13-slim',
        restart='unless-stopped',       # or None
        mem_limit=None,                 # for example '1g'
        env_file=None,                  # a file with UPSTREAM and its credential, instead of environment
        environment={},                 # where UPSTREAM, the credential and the limits come from
        usage_log=False,                # keep the token ledger under <data>/usage
    ),
)


def load_profile(benchmark):
    path = ROOT / 'tasks' / benchmark / 'compose_profile.py'
    if not re.fullmatch(r'[a-z][a-z0-9_]*', benchmark) or not path.is_file():
        raise ValueError('Unsupported benchmark: ' + benchmark)
    spec = importlib.util.spec_from_file_location('compose_profile_' + benchmark, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    supplied = dict(module.PROFILE)
    unknown = set(supplied) - set(DEFAULT_PROFILE)
    unknown |= set(supplied.get('proxy', {})) - set(DEFAULT_PROFILE['proxy'])
    if unknown:
        raise ValueError(f'tasks/{benchmark}/compose_profile.py has unknown fields: ' + ', '.join(sorted(unknown)))
    profile = dict(DEFAULT_PROFILE, **supplied)
    profile['proxy'] = dict(DEFAULT_PROFILE['proxy'], **supplied.get('proxy', {}))
    if not profile['brief']:
        raise ValueError(f'tasks/{benchmark}/compose_profile.py must set brief')
    return profile


def read_env_file(path):
    """An env file's values as Compose reads them: a value in matching quotes without them, and an
    unquoted one without a comment that follows a blank."""
    values = {}
    for line in Path(path).read_text().splitlines():
        key, separator, value = line.partition('=')
        if separator and key and not key.lstrip().startswith('#'):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            else:
                value = re.split(r'\s+#', value, maxsplit=1)[0].rstrip()
            values[key.strip()] = value
    return values


def flag(environ, name):
    return (environ.get(name) or '').strip().lower() in ('1', 'true', 'yes')


def items(value, separators=';,'):
    return [part.strip() for part in re.split('[' + separators + ']', value or '') if part.strip()]


def literal(value):
    """A value of the generator's inputs as the inside of a double-quoted YAML scalar that Compose
    does not interpolate. A profile's own values are written as they are, so they may interpolate."""
    return str(value).replace('\\', '\\\\').replace('"', '\\"').replace('$', '$$')


def worker_cpus(value, workers, host_cpus=None):
    # Empty keeps the unlimited default; `auto` shares 80% of the host evenly.
    value = (value or '').strip()
    if not value:
        return None
    if value == 'auto':
        host = host_cpus or os.cpu_count() or 1
        return max(0.5, round(host * 0.8 / max(1, workers), 2))
    cpus = float(value)
    if cpus <= 0:
        raise ValueError('WORKER_CPUS must be positive, "auto" or empty')
    return cpus


def worker_resources(environ, workers):
    memory = (environ.get('WORKER_MEMORY') or '64g').strip()
    lines = [f'  mem_limit: {memory}', f'  memswap_limit: {memory}']
    cpus = worker_cpus(environ.get('WORKER_CPUS'), workers)
    if cpus is not None:
        lines.append(f'  cpus: {cpus:g}')
    return '\n'.join(lines)


def network_mode(environ):
    mode = (environ.get('AGENSH_RUN_NETWORK') or environ.get('AGENSH_NETWORK') or 'offline').strip().lower()
    if mode == 'auto':
        raise ValueError('network mode "auto" must be resolved before the stack is rendered (set AGENSH_RUN_NETWORK)')
    if mode not in NETWORK_MODES:
        raise ValueError('network mode must be ' + ', '.join(NETWORK_MODES))
    return mode


def mapping(values, indent):
    """YAML lines for a str -> str mapping; each value is emitted as a double-quoted scalar."""
    pad = ' ' * indent
    return ''.join(f'{pad}{key}: "{value}"\n' for key, value in values.items())


# Shared anchors keep model settings, limits and board access identical across workers.
HEADER = '''
name: agensh

x-agent: &agent-base
  init: true
  working_dir: /work
  stop_grace_period: 10m
  cgroup_parent: __SLICE__
__WORKER_RESOURCES__
  image: "${AGENT_IMAGE:?AGENT_IMAGE required}"
  restart: unless-stopped
__HOST_GATEWAY__
x-agent-env: &agent-env-base
  GITEA_HOST: "http://gitea:3000"
  ANTHROPIC_BASE_URL: "${ANTHROPIC_BASE_URL:?ANTHROPIC_BASE_URL required}"
  ANTHROPIC_API_KEY: "${ANTHROPIC_API_KEY:?ANTHROPIC_API_KEY required}"
  JOBS: "${JOBS:-8}"
  AGENT_HARNESS: "${AGENT_HARNESS:-__HARNESS__}"
  ACP_TRAJECTORY_DIR: "/opt/trajectories"
  AGENSH_RUN_CONTROL_FILE: "/run/agensh/control/run.json"
__HARNESS_ENV__
  GITEA_ORG: "${ORG_NAME:?ORG_NAME required}"
  # The team's repositories; a replacement worker opens the first.
  REPOS: "${REPOS:-main}"
  MATTERMOST_HOST: "http://mattermost:8065"
  ACP_CHILD_UID: "10000"
  ACP_CHILD_GID: "10000"
  TEAM_WORKERS: "__WORKERS__"
  TASK_CHANNEL_NAME: "__TASK_CHANNEL__"
  BOARD_SERVICE_URL: "http://board-service:8660"
  BOARD_IDS: "__BOARD_ID__"
  BENCHMARK_BRIEF_FILE: "/opt/agensh/prompts/benchmark_brief.md"
  AGENT_SHUTDOWN_ARCHIVE_IGNORED: "${AGENT_SHUTDOWN_ARCHIVE_IGNORED:-__ARCHIVE_IGNORED__}"
__AGENT_ENV__
x-mini-router: &mini-router-base
  user: "10000:10000"
  cgroup_parent: __SLICE__
  mem_limit: 8g
  memswap_limit: 8g
  image: "${MINI_ROUTER_IMAGE:-agensh-mini-router:local}"
  restart: unless-stopped
__HOST_GATEWAY__
x-mini-router-env: &mini-router-env-base
  GITEA_HOST: "http://gitea:3000"
  MYSQL_DSN: "mysql://agensh:${MYSQL_PASSWORD}@mysql:3306/agensh"
  SECRET_SERVICE_URL: "http://secret-service:8650"
  SECRET_SERVICE_INTERNAL_AUTH: "${SECRET_SERVICE_INTERNAL_AUTH}"
  ACP_SOCKET_PATH: "/var/run/acp/agent.sock"
  MINI_ROUTER_PORT: "8645"
  MATTERMOST_HOST: "http://mattermost:8065"
  AGENSH_RUN_START_MS: "${AGENSH_RUN_START_MS:-}"
  # A new session's first prompt is its kickoff: the direct message of the account every runner
  # (and the identity service, for a replacement) posts it as. Other events wait for it this long.
  KICKOFF_SENDER: "${MATTERMOST_ADMIN_USER:-mmadmin}"
  KICKOFF_WAIT_MS: "${KICKOFF_WAIT_MS:-}"
  BOARD_SERVICE_URL: "http://board-service:8660"
  BOARD_IDS: "__BOARD_ID__"
__ROUTER_ENV__'''

# Shared services and one-shot provisioning are independent of worker activation.
INFRA = '''
services:
  gitea:
    image: docker.gitea.com/gitea:1.22.6
    restart: unless-stopped
    cgroup_parent: __SLICE__
    depends_on:
      mysql: { condition: service_healthy }
    ulimits:
      nofile: { soft: "${GITEA_NOFILE:-65536}", hard: "${GITEA_NOFILE:-65536}" }
    environment:
      USER_UID: "1000"
      USER_GID: "1000"
      GITEA__server__ROOT_URL: "http://gitea.${EDGE_DOMAIN:-localhost}:${EDGE_HTTP_PORT}/"
      GITEA__server__DOMAIN: "gitea.${EDGE_DOMAIN:-localhost}"
      GITEA__server__HTTP_PORT: "3000"
      GITEA__security__INSTALL_LOCK: "true"
      GITEA__service__DISABLE_REGISTRATION: "true"
      GITEA__service__REQUIRE_SIGNIN_VIEW: "false"
      GITEA__service__AUTO_WATCH_ON_CHANGES: "false"
      GITEA__service__AUTO_WATCH_NEW_REPOS: "false"
      GITEA__actions__ENABLED: "__ACTIONS_ENABLED__"
      GITEA__actions__DEFAULT_ACTIONS_URL: "github"
      GITEA__database__DB_TYPE: "sqlite3"
      GITEA__database__MAX_OPEN_CONNS: "100"
      GITEA__database__SQLITE_TIMEOUT: "10000"
      GITEA__log__LEVEL: Info
__GITEA_NETWORKS__    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/gitea:/data
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://localhost:3000/api/v1/version || exit 1"]
      interval: 5s
      timeout: 5s
      retries: 60

  # The only service on the edge network. It is published on the loopback interface unless the
  # env file sets EDGE_BIND (for example 0.0.0.0) to open it to other hosts.
  nginx-edge:
    image: nginx:1.27-alpine
    restart: unless-stopped
    cgroup_parent: __SLICE__
    depends_on:
      gitea:
        condition: service_healthy
    networks:
      - default
      - edge
    ports:
      - "${EDGE_BIND:-127.0.0.1}:${EDGE_HTTP_PORT}:80"
      - "${EDGE_BIND:-127.0.0.1}:${EDGE_MM_PORT}:81"
__PUBLIC_PORT__    volumes:
      - ./nginx-edge/nginx.conf:/etc/nginx/nginx.conf:ro
      - ./nginx-edge/conf.d:/etc/nginx/conf.d:ro
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- --header='Host: gitea.localhost' http://127.0.0.1/api/v1/version >/dev/null 2>&1 || exit 1"]
      interval: 10s
      timeout: 5s
      retries: 12

  gitea-admin-init:
    image: docker.gitea.com/gitea:1.22.6
    restart: "no"
    cgroup_parent: __SLICE__
    depends_on:
      gitea:
        condition: service_healthy
    environment:
      GITEA_ADMIN_USER: "${GITEA_ADMIN_USER:-chairman}"
      GITEA_ADMIN_PASSWORD: "${GITEA_ADMIN_PASSWORD}"
      GITEA_ADMIN_EMAIL: "chairman@${ORG_NAME}.local"
    user: "1000:1000"
    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/gitea:/data
    entrypoint:
      - /bin/sh
      - -c
      - |
        set -e
        cfg=/data/gitea/conf/app.ini
        export GITEA_WORK_DIR=/data/gitea
        export GITEA_CUSTOM=/data/gitea
        if gitea --config "$$cfg" admin user list 2>/dev/null | awk 'NR>1 {print $$2}' | grep -qx "$$GITEA_ADMIN_USER"; then
          echo "[admin-init] admin user $$GITEA_ADMIN_USER already exists"; exit 0;
        fi
        echo "[admin-init] creating admin user $$GITEA_ADMIN_USER";
        # Gitea's CLI takes a password only as an argument, which the host's process list shows: the account
        # is made with a random one, and its own is set through the API, from files only this user can read.
        gitea --config "$$cfg" admin user create --username "$$GITEA_ADMIN_USER" --random-password \\
          --email "$$GITEA_ADMIN_EMAIL" --admin --must-change-password=false >/dev/null
        umask 077
        secrets=$$(mktemp -d)
        trap 'rm -rf "$$secrets"' EXIT
        token=$$(gitea --config "$$cfg" admin user generate-access-token --username "$$GITEA_ADMIN_USER" \\
          --token-name admin-init --scopes write:admin --raw)
        printf 'header = "Authorization: token %s"\\n' "$$token" > "$$secrets/auth"
        escaped=$$(printf '%s' "$$GITEA_ADMIN_PASSWORD" | sed 's/[\\\\"]/\\\\&/g')
        printf '{"login_name":"%s","source_id":0,"must_change_password":false,"password":"%s"}' \\
          "$$GITEA_ADMIN_USER" "$$escaped" > "$$secrets/body"
        curl -fsS -K "$$secrets/auth" -X PATCH -H 'Content-Type: application/json' --data-binary "@$$secrets/body" \\
          "http://gitea:3000/api/v1/admin/users/$$GITEA_ADMIN_USER" >/dev/null
        # The token served only this; it is removed with the account's own password.
        printf 'user = "%s:%s"\\n' "$$GITEA_ADMIN_USER" "$$escaped" > "$$secrets/auth"
        curl -fsS -K "$$secrets/auth" -X DELETE "http://gitea:3000/api/v1/users/$$GITEA_ADMIN_USER/tokens/admin-init"

  bootstrap:
    build:
      context: ./bootstrap
    image: "${BOOTSTRAP_IMAGE:-agensh-bootstrap:local}"
    restart: "no"
    cgroup_parent: __SLICE__
    depends_on:
      gitea: { condition: service_healthy }
      gitea-admin-init: { condition: service_completed_successfully }
      mattermost: { condition: service_healthy }
    environment:
      GITEA_HOST: "http://gitea:3000"
      GITEA_ADMIN_USER: "${GITEA_ADMIN_USER:-chairman}"
      GITEA_ADMIN_PASSWORD: "${GITEA_ADMIN_PASSWORD}"
      GITEA_ORG: "${ORG_NAME:?ORG_NAME required}"
      AGENTS: "__AGENTS_CSV__"
      REPOS: "${REPOS:-main}"
      BOOTSTRAP_DATA_DIR: "/data"
      MATTERMOST_HOST: "http://mattermost:8065"
      MATTERMOST_ADMIN_USER: "${MATTERMOST_ADMIN_USER:-mmadmin}"
      MATTERMOST_ADMIN_PASSWORD: "${MATTERMOST_ADMIN_PASSWORD:?MATTERMOST_ADMIN_PASSWORD required}"
      MATTERMOST_ADMIN_EMAIL: "mmadmin@${ORG_NAME}.local"
      MATTERMOST_TEAM_NAME: "${ORG_NAME}"
      MATTERMOST_TEAM_DISPLAY: "${ORG_NAME}"
__BOOTSTRAP_ENV__    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}:/data

  # The identity service; its image is built from core/ so it can take core/common/.
  secret-service:
    build:
      context: ..
      dockerfile: secret-service/Dockerfile
    image: "${SECRET_SERVICE_IMAGE:-agensh-secret-service:local}"
    # With an init process SIGTERM ends the server at once; as the container's first process it would
    # ignore the signal and every teardown would wait out the stop timeout.
    init: true
    restart: unless-stopped
    cgroup_parent: __SLICE__
    depends_on:
      bootstrap: { condition: service_completed_successfully }
    environment:
      SECRET_SERVICE_INTERNAL_AUTH: "${SECRET_SERVICE_INTERNAL_AUTH:?SECRET_SERVICE_INTERNAL_AUTH required}"
      SECRET_SERVICE_TOKENS_DIR: /data/tokens
      SECRET_SERVICE_PORT: "8650"
      SECRET_SERVICE_IDENTITY_DIR: /data/identities
      AGENTS: "__AGENTS_CSV__"
      GITEA_HOST: "http://gitea:3000"
      GITEA_ORG: "${ORG_NAME}"
      REPOS: "${REPOS:-main}"
      MATTERMOST_HOST: "http://mattermost:8065"
      MATTERMOST_ADMIN_USER: "${MATTERMOST_ADMIN_USER:-mmadmin}"
      MATTERMOST_ADMIN_PASSWORD: "${MATTERMOST_ADMIN_PASSWORD}"
      AGENSH_RUN_CONTROL_FILE: "/run/agensh/control/run.json"
__SECRET_SERVICE_ENV__    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/tokens:/data/tokens:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/identities:/data/identities
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/control:/run/agensh/control:ro
      # The kickoff the run's skills wrote (prompts/kickoff.txt), which a replacement worker is woken with.
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/skills/shared:/opt/skills:ro
    expose: ["8650"]
    healthcheck:
      test: ["CMD-SHELL", "python -c \\"import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8650/healthz', timeout=2).read()==b'ok\\\\n' else 1)\\""]
      interval: 5s
      timeout: 5s
      retries: 12

  mysql:
    image: mysql:8.4
    restart: unless-stopped
    cgroup_parent: __SLICE__
    command: ["--innodb-use-native-aio=0", "--max-connections=${MYSQL_MAX_CONNECTIONS:-1000}", "--innodb-buffer-pool-size=${MYSQL_INNODB_BUFFER_POOL_SIZE:-134217728}"]
    environment:
      MYSQL_ROOT_PASSWORD: "${MYSQL_ROOT_PASSWORD:?MYSQL_ROOT_PASSWORD required}"
      MYSQL_DATABASE: agensh
      MYSQL_USER: agensh
      MYSQL_PASSWORD: "${MYSQL_PASSWORD:?MYSQL_PASSWORD required}"
    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/mysql:/var/lib/mysql
      - ./mysql-init:/docker-entrypoint-initdb.d:ro
    expose: ["3306"]
    # TCP readiness waits for the serving database rather than its initialization socket.
    healthcheck:
      # The password from the environment, not the command line, which the host's process list shows.
      test: ["CMD-SHELL", "MYSQL_PWD=$$MYSQL_ROOT_PASSWORD mysqladmin ping -h 127.0.0.1 -P 3306 --protocol=TCP -uroot"]
      interval: 5s
      timeout: 3s
      retries: 30
      start_period: 300s

  mattermost:
    image: mattermost/mattermost-team-edition:10.6
    restart: unless-stopped
    cgroup_parent: __SLICE__
    ulimits:
      nofile: { soft: "${MM_NOFILE:-65536}", hard: "${MM_NOFILE:-65536}" }
    environment:
      MM_SQLSETTINGS_DRIVERNAME: mysql
      MM_SQLSETTINGS_DATASOURCE: "agensh:${MYSQL_PASSWORD}@tcp(mysql:3306)/mattermost?charset=utf8mb4,utf8&readTimeout=30s&writeTimeout=30s"
      MM_SERVICESETTINGS_SITEURL: "${MATTERMOST_SITE_URL:-http://mattermost:8065}"
      MM_SERVICESETTINGS_ENABLELOCALMODE: "true"
      MM_PLUGINSETTINGS_ENABLE: "true"
      MM_PLUGINSETTINGS_ENABLEUPLOADS: "true"
      MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS: "true"
      MM_TEAMSETTINGS_ENABLEOPENSERVER: "true"
      MM_TEAMSETTINGS_MAXUSERSPERTEAM: "${MM_MAX_USERS_PER_TEAM:-200}"
      MM_SQLSETTINGS_MAXOPENCONNS: "${MM_SQL_MAX_OPEN_CONNS:-300}"
      MM_SQLSETTINGS_MAXIDLECONNS: "${MM_SQL_MAX_IDLE_CONNS:-20}"
    depends_on:
      mysql: { condition: service_healthy }
    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/mattermost/data:/mattermost/data
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/mattermost/logs:/mattermost/logs
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/mattermost/config:/mattermost/config
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/mattermost/plugins:/mattermost/plugins
    expose: ["8065"]
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://localhost:8065/api/v4/system/ping || exit 1"]
      interval: 10s
      timeout: 5s
      retries: 30

  board-service:
    image: "${BOARD_IMAGE:-agensh-board:local}"
    restart: unless-stopped
    cgroup_parent: __SLICE__
    depends_on:
      mysql: { condition: service_healthy }
    environment:
      MYSQL_DSN: "mysql://agensh:${MYSQL_PASSWORD}@mysql:3306/agensh"
      BOARD_LISTEN_PORT: "8660"
      BOARD_LIFECYCLE_DIR: "/data/lifecycle"
      BOARD_ACP_ROOT: "/data/acp"
      SECRET_SERVICE_INTERNAL_AUTH: "${SECRET_SERVICE_INTERNAL_AUTH}"
      SYSTEM_AGENTS: "__AGENTS_CSV__"
      # How the workers' harness names the board's tools, so the board's text names them that way.
      MCP_BOARD: "__MCP_BOARD__"
      BOARD_MEMBERS_JSON: >-
        {"__BOARD_ID__":[
__BOARD_MEMBERS__
        ]}
    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/board-lifecycle:/data/lifecycle
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/acp:/data/acp
    healthcheck:
      test: ["CMD-SHELL", "python3 -c \\"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8660/healthz', timeout=2)\\""]
      interval: 10s
      timeout: 5s
      retries: 12
'''

# Workers reach the model only through this proxy, which holds the real credential; they use a
# local placeholder. core/proxy is mounted whole, so every module the proxy imports is present.
PROXY = '''
  egress-proxy:
    image: "__PROXY_IMAGE__"
    init: true
__PROXY_OPTIONS__    cgroup_parent: __SLICE__
    networks:
      - default
      - egress
__CI_NETWORK__    environment:
      LISTEN_HOST: "0.0.0.0"
      LISTEN_PORT: "4180"
      PYTHONUNBUFFERED: "1"
      UPSTREAM_DISABLED_TOOLS: "__DISABLED_TOOLS__"
      UPSTREAM_CODE_MODE_OUTPUT_TOKENS: "${CODE_MODE_OUTPUT_TOKENS:-0}"
      UPSTREAM_MAX_OUTPUT_TOKENS: "${OUTPUT_TOKENS:-0}"
      MESSAGES_MAX_TOKENS: "${MESSAGES_MAX_TOKENS:-0}"
      UPSTREAM_REQUEST_TIMEOUT_SECONDS: "600"
      UPSTREAM_CONNECT_TIMEOUT_SECONDS: "${UPSTREAM_CONNECT_TIMEOUT_SECONDS:-15}"
__PROXY_ENV__    volumes:
      - ../proxy:/opt/proxy:ro
__PROXY_VOLUMES__    command: ["python3", "/opt/proxy/model_proxy.py"]
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4180/healthz', timeout=2).read()"]
      interval: 2s
      timeout: 3s
      retries: 60
'''

# network = "allowlist": workers stay on the internal network and reach package registries only
# through this filter (core/proxy/egress_filter.py), which joins the egress bridge.
EGRESS_FILTER = '''
  egress-filter:
    image: python:3.13-slim
    init: true
    restart: unless-stopped
    cgroup_parent: __SLICE__
    networks:
      - default
      - egress
__CI_NETWORK__    environment:
      LISTEN_PORT: "3128"
      ALLOW_DOMAINS: "${AGENSH_ALLOW_DOMAINS:-}"
      EGRESS_LOG: /data/egress/egress.jsonl
    volumes:
      - ../proxy:/opt/proxy:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/egress:/data/egress
    command: ["python3", "/opt/proxy/egress_filter.py"]
    healthcheck:
      test: ["CMD-SHELL", "python3 -c \\"import socket,sys; s=socket.socket(); s.settimeout(2); sys.exit(0 if s.connect_ex(('127.0.0.1',3128))==0 else 1)\\""]
      interval: 10s
      timeout: 5s
      retries: 12
'''

# The Actions runner runs the jobs of the team's workflows in containers of the worker image. Any worker
# who can push can start a job, with a workflow of its own: a job is the team's code, run as root in its
# container. So the runner is rendered only for a stack that asks for the CI gate (AGENSH_CI_GATE), its
# jobs get no Docker socket (`docker_host: "-"`), no privileges and no host volume, and it sees only its
# own registration token. Jobs run on a network of their own (`ci`, which Gitea, the model proxy and the
# allowlist filter join), so a job's or a service's name cannot take a team service's name on the workers'
# network. A job's own container options still reach the Docker daemon (act appends them to the runner's),
# so give the runner a daemon of its own: ACT_RUNNER_DOCKER_SOCKET is the socket it uses (a rootless
# daemon's, say), and the host's daemon only by default.
ACT_RUNNER = '''
  act-runner:
    image: gitea/act_runner:0.2.11
    restart: unless-stopped
    cgroup_parent: __SLICE__
    depends_on:
      bootstrap: { condition: service_completed_successfully }
    environment:
      GITEA_INSTANCE_URL: "http://gitea:3000"
      GITEA_RUNNER_NAME: "agensh-${PROFILE}-runner"
      GITEA_RUNNER_LABELS: "ubuntu-latest:docker://${AGENT_IMAGE:?AGENT_IMAGE required}"
      ACT_JOB_NETWORK: "agensh-${PROFILE}_ci"
      ACT_CAPACITY: "${ACT_CAPACITY:-2}"
      ACT_JOB_LIMITS: "${ACT_JOB_LIMITS:---memory=8g --memory-swap=8g --cpus=4 --pids-limit=512 --cgroup-parent=__SLICE__}"
__ACT_RUNNER_ENV__    volumes:
      - ${ACT_RUNNER_DOCKER_SOCKET:-/var/run/docker.sock}:/var/run/docker.sock
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/tokens/runner.token:/run/agensh/tokens/runner.token:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/act-runner:/data
    working_dir: /data
    entrypoint:
      - /bin/sh
      - -c
      - |
        set -e
        cat > /data/config.yaml <<EOF
        runner:
          capacity: $$ACT_CAPACITY
          timeout: $$ACT_JOB_TIMEOUT
        container:
          network: "$$ACT_JOB_NETWORK"
          options: "$$ACT_JOB_LIMITS --security-opt=no-new-privileges"
          privileged: false
          docker_host: "-"
          valid_volumes: []
        EOF
        if [ ! -f /data/.runner ]; then
          tok=$$(cat /run/agensh/tokens/runner.token)
          /usr/local/bin/act_runner register --no-interactive \\
            --instance "$$GITEA_INSTANCE_URL" --token "$$tok" \\
            --name "$$GITEA_RUNNER_NAME" --labels "$$GITEA_RUNNER_LABELS"
        fi
        exec /usr/local/bin/act_runner daemon --config /data/config.yaml
'''

# The files of this checkout a worker runs, mounted over its image's copy, so a run always uses the
# sources it was launched from. Source paths are relative to core/.
WORKER_FILES = (
    ('agent/config/mcp_deny_tools.json', 'config/mcp_deny_tools.json'),
    ('agent/config/mcp_allowed_tools.json', 'config/mcp_allowed_tools.json'),
    ('agent/config/mcp_tool_metadata.json', 'config/mcp_tool_metadata.json'),
    ('agent/config/mcp.json.tmpl', 'config/mcp.json.tmpl'),
    ('agent/config/harness.json', 'config/harness.json'),
    ('agent/mcp/board.cjs', 'mcp/board.cjs'),
    ('agent/mcp/notice_shim.cjs', 'mcp/notice_shim.cjs'),
    ('agent/entrypoint.sh', 'entrypoint.sh'),
    ('agent/askpass.sh', 'askpass.sh'),
    ('agent/acp_bridge.py', 'acp_bridge.py'),
    ('agent/acp_watchdog.py', 'acp_watchdog.py'),
    ('agent/acp_events.py', 'acp_events.py'),
    ('agent/acp_stdio.py', 'acp_stdio.py'),
    ('agent/acp_adapter.py', 'acp_adapter.py'),
    ('agent/archive.py', 'archive.py'),
    ('agent/worker_session.py', 'worker_session.py'),
    ('common/run_control.py', 'run_control.py'),
    ('agent/harness_config.py', 'harness_config.py'),
    ('agent/check_harness.py', 'check_harness.py'),
)
# One harness directory per image (core/agent/check_harness.py refuses any other).
HARNESS_FILES = dict(copilot=('config.sh',), pi=('acp.py', 'config.py'), codex=('acp.py', 'config.py'),
                     claude=('acp.py', 'config.py', 'skill_guard.py'))

# Each worker owns a persistent HOME and socket directory; runtime inputs are mounted. /opt/skills is what
# the run's harness skills share with the workers (skills/README.md): their briefs, optional prompt overrides,
# and published artifacts. The runner creates its source before the stack starts.
AGENT_BLOCK = '''
  agent-__SHORT__:
    <<: *agent-base
__AGENT_ENTRYPOINT__    depends_on:
      bootstrap:
        condition: service_completed_successfully
      secret-service:
        condition: service_healthy
    environment:
      <<: *agent-env-base
      AGENT_NAME: "${ORG_NAME}-__SHORT__"
      ANTHROPIC_API_KEY: "local-proxy-${ORG_NAME}-__SHORT__"
      ACP_IDENTITY_FILE: "/run/agensh/identity/current.json"
      GITEA_TOKEN_FILE: "/run/agensh/tokens/agent-${ORG_NAME}-__SHORT__.token"
    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/agents/${ORG_NAME}-__SHORT__:/opt/data
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/trajectories/${ORG_NAME}-__SHORT__:/opt/trajectories
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/identities/${ORG_NAME}-__SHORT__:/run/agensh/identity:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/control:/run/agensh/control:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/skills/shared:/opt/skills:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/acp/${ORG_NAME}-__SHORT__:/var/run/acp
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/tokens/agent-${ORG_NAME}-__SHORT__.token:/run/agensh/tokens/agent-${ORG_NAME}-__SHORT__.token:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/tokens/agent-${ORG_NAME}-__SHORT__-mm.token:/run/agensh/tokens/agent-${ORG_NAME}-__SHORT__-mm.token:ro
__AGENT_MOUNTS__'''

# Mount the worker's socket and its group-message directory, not all of its HOME.
ROUTER_BLOCK = '''
  mini-router-__SHORT__:
    <<: *mini-router-base
    depends_on:
      mysql:
        condition: service_healthy
      secret-service:
        condition: service_healthy
      agent-__SHORT__:
        condition: service_started
    environment:
      <<: *mini-router-env-base
      AGENT_NAME: "${ORG_NAME}-__SHORT__"
    volumes:
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/acp/${ORG_NAME}-__SHORT__:/var/run/acp:ro
      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/agents/${ORG_NAME}-__SHORT__/home/group-messages:/opt/data/home/group-messages
    expose: ["8645"]
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:8645/healthz >/dev/null 2>&1 || exit 1"]
      interval: 15s
      timeout: 5s
      retries: 6
'''


def networks(profile, mode, runner=False):
    """Workers are on the default network, internal unless the run's network is open. Only the model
    proxy (and the allowlist filter) joins egress, and only the edge proxy joins edge. The CI jobs' own
    network, ci, is there only with the Actions runner, and internal as default is."""
    subnets = profile['subnets']
    unknown = set(subnets) - {'default', 'egress', 'edge'}
    if unknown:
        raise ValueError('unknown subnet names: ' + ', '.join(sorted(unknown)))
    lines = ['', 'networks:']
    for name in ('default', 'egress', 'edge', *(['ci'] if runner else [])):
        body = []
        if name in ('default', 'ci'):
            body.append(f'    internal: {"false" if mode == "open" else "true"}')
            if mode != 'open':
                # An internal network still gives the host an address on its bridge, through which every
                # service the host listens for on all interfaces (sshd, say) is reached: it gets none.
                body += ['    driver_opts:', '      com.docker.network.bridge.inhibit_ipv4: "true"']
        elif name == 'edge' or name in subnets:
            body.append('    driver: bridge')
        if name in subnets:
            body += ['    ipam:', '      config:', f'        - subnet: {subnets[name]}']
        lines += [f'  {name}:' + ('' if body else ' {}'), *body]
    return '\n'.join(lines) + '\n'


def proxy_service(profile, slice_name, raw_routes=False):
    """The model proxy; with the model route (AGENSH_MODEL_ROUTE) it also has the /raw routes."""
    proxy = profile['proxy']
    options = ''
    if proxy['restart']:
        options += f'    restart: {proxy["restart"]}\n'
    if proxy['mem_limit']:
        options += f'    mem_limit: {proxy["mem_limit"]}\n    memswap_limit: {proxy["mem_limit"]}\n'
    if proxy['env_file']:
        options += f'    env_file: ["{proxy["env_file"]}"]\n'
    environment = dict(proxy['environment'])
    if raw_routes:
        environment['UPSTREAM_RAW_ROUTES'] = '1'
    volumes = ''
    if proxy['usage_log']:
        environment.setdefault('UPSTREAM_USAGE_LOG', '/data/usage/usage.jsonl')
        volumes = '      - ${DATA_ROOT:-../../.claude-team-data}/${PROFILE}/usage:/data/usage\n'
    return (PROXY.replace('__PROXY_IMAGE__', proxy['image'])
                 .replace('__PROXY_OPTIONS__', options)
                 .replace('__DISABLED_TOOLS__', DISABLED_TOOLS)
                 .replace('__PROXY_ENV__', mapping(environment, 6))
                 .replace('__PROXY_VOLUMES__', volumes)
                 .replace('__SLICE__', slice_name))


def join_ci(services, runner):
    """The services the CI jobs reach join their network: Gitea, the model proxy and the allowlist filter."""
    return (services.replace('__GITEA_NETWORKS__', '    networks:\n      - default\n      - ci\n' if runner else '')
                    .replace('__CI_NETWORK__', '      - ci\n' if runner else ''))


def build(workers=None, benchmark='programbench', settings=None, environ=None):
    """The stack's Compose text. `environ` holds the generator's inputs (an env file's values, or the
    process environment); `settings` are a runner's harness settings, which become the stack's defaults."""
    environ = dict(os.environ if environ is None else environ)
    profile = load_profile(benchmark)
    if settings is None:
        # A profile already holds resolved settings; the file they came from need not exist any more.
        settings = load_config(environ={key: value for key, value in environ.items() if key != 'HARNESS_CONFIG'})
    harness = settings.harness
    if harness not in HARNESSES:
        raise ValueError('AGENT_HARNESS must be ' + ', '.join(HARNESSES))
    workers_var = profile['workers_variable']
    count = workers if workers is not None else int(environ.get(workers_var) or 0)
    if count < 1:
        raise ValueError(f'At least one worker is required (--workers or {workers_var})')
    mode = network_mode(environ)
    slice_name = profile['slice']
    # Bootstrap identities, board membership and service names use the same worker list.
    agents = [f'worker{w}' for w in range(1, count + 1)]
    agents_csv = ','.join(f'${{ORG_NAME}}-{s}' for s in agents)
    board_id = (environ.get('BOARD_ID') or profile['board']).strip()
    channel = (environ.get('CHANNEL_NAME') or profile['channel']).strip()

    prefix = harness.upper()
    wire_api = 'messages' if harness == 'claude' else 'responses'
    harness_env = f'  {prefix}_PROVIDER_WIRE_API: "${{{prefix}_PROVIDER_WIRE_API:-{wire_api}}}"'
    for name, default in settings.environment().items():
        if name != 'AGENT_HARNESS':
            harness_env += f'\n  {name}: "${{{name}-{default}}}"'
    if harness == 'copilot':
        # The provider (OpenAI Responses by default, or Anthropic Messages) and the options that
        # depend on the installed release; empty values keep core/agent/copilot/config.sh's defaults.
        harness_env += '\n  COPILOT_PROVIDER_TYPE: "${COPILOT_PROVIDER_TYPE:-openai}"'
        for name in ('COPILOT_PROVIDER_WIRE_MODEL', 'COPILOT_EFFORT_FLAG', 'COPILOT_NO_REMOTE_FLAG_ENABLED',
                     'AGENT_DISABLE_WEB_SEARCH', 'AGENT_EXPLICIT_MODEL'):
            harness_env += f'\n  {name}: "${{{name}:-}}"'

    agent_env = dict(profile['agent_environment'])
    if flag(environ, 'AGENSH_MODEL_ROUTE'):
        agent_env['AGENSH_MODEL_BASE'] = MODEL_ROUTE
    if mode == 'allowlist':
        internal = ['localhost', '127.0.0.1', 'gitea', 'mattermost', 'board-service', 'egress-proxy',
                    'secret-service', 'mysql', *(f'mini-router-{a}' for a in agents)]
        for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
            agent_env[name] = ALLOWLIST_PROXY
        for name in ('NO_PROXY', 'no_proxy'):
            agent_env[name] = ','.join(internal)

    router_env = dict(profile['router_environment'])
    # A replacement account is named after its slot's first 25 characters (core/secret-service/identities.py),
    # by which the skills and the reports tell the slots apart: every slot's name must fit in them.
    organization = (environ.get('ORG_NAME') or '').strip()
    if organization and len(f'{organization}-worker{count}') > 25:
        raise ValueError(f'ORG_NAME {organization!r} is too long for {count} workers: '
                         f'{organization}-worker{count} must be at most 25 characters')
    human = (environ.get('AGENSH_HUMAN') or '').strip()
    if human:
        # Bootstrap gives the human owner an account of that name; a worker's would be taken over.
        organization = (environ.get('ORG_NAME') or '').strip()
        if organization and human in {f'{organization}-{short}' for short in agents}:
            raise ValueError(f'AGENSH_HUMAN names a worker account: {human}')
        # Or an administrator's, whose password would be replaced.
        admins = {(environ.get('GITEA_ADMIN_USER') or '').strip() or 'chairman',
                  (environ.get('MATTERMOST_ADMIN_USER') or '').strip() or 'mmadmin'}
        if human in admins:
            raise ValueError(f'AGENSH_HUMAN names an administrator account: {human}')
        router_env['HUMAN_USERNAME'] = literal(human)
    event_context = (environ.get('AGENSH_EVENT_CONTEXT') or '').strip()
    if event_context and event_context != 'summary':
        router_env['EVENT_CONTEXT'] = literal(event_context)

    bootstrap_env = {}
    if flag(environ, 'AGENSH_IMPORT_HISTORY'):
        bootstrap_env['REPO_AUTO_INIT'] = 'false'
    if human:
        bootstrap_env['AGENSH_HUMAN'] = literal(human)
    act_runner_env = {}
    # The runner (and Gitea Actions) only for the CI gate: no other stack runs the team's workflows.
    runner = False
    if flag(environ, 'AGENSH_CI_GATE'):
        # Bootstrap reads both lists separated by semicolons; a check's name may hold a comma.
        checks = items(environ.get('AGENSH_REQUIRED_CHECKS'), ';')
        if not checks:
            raise ValueError('AGENSH_CI_GATE needs AGENSH_REQUIRED_CHECKS (the status checks a merge requires)')
        if not profile['act_runner']:
            raise ValueError(f'{benchmark} has no Actions runner, so AGENSH_CI_GATE cannot be met')
        runner = True
        bootstrap_env['AGENSH_REQUIRED_CHECKS'] = literal(';'.join(checks))
        bootstrap_env['AGENSH_LABELS'] = literal(';'.join(items(environ.get('AGENSH_LABELS'))))
        act_runner_env['ACT_JOB_TIMEOUT'] = '${ACT_JOB_TIMEOUT:-15m}'

    host_gateway = '  extra_hosts:\n    - "host.docker.internal:host-gateway"\n' if profile['host_gateway'] else ''
    header = (HEADER.replace('__HARNESS_ENV__', harness_env)
                    .replace('__WORKER_RESOURCES__', worker_resources(environ, count))
                    .replace('__HOST_GATEWAY__', host_gateway)
                    .replace('__BOARD_ID__', board_id)
                    .replace('__TASK_CHANNEL__', channel)
                    .replace('__WORKERS__', str(count))
                    .replace('__ARCHIVE_IGNORED__', profile['archive_ignored'])
                    .replace('__AGENT_ENV__', mapping(agent_env, 2))
                    .replace('__ROUTER_ENV__', mapping(router_env, 2))
                    .replace('__HARNESS__', harness)
                    .replace('__SLICE__', slice_name))

    public_port = ''
    variable = profile['public_port_variable']
    if variable and (environ.get(variable) or '').strip():
        public_port = f'      - "${{{variable}}}:80"\n'
    members = ',\n'.join(f'          "${{ORG_NAME}}-{s}"' for s in agents)
    infra = (INFRA.replace('__AGENTS_CSV__', agents_csv)
                  .replace('__MCP_BOARD__', mcp_tool_prefix(harness, 'board'))
                  .replace('__BOARD_MEMBERS__', members)
                  .replace('__BOARD_ID__', board_id)
                  .replace('__PUBLIC_PORT__', public_port)
                  .replace('__BOOTSTRAP_ENV__', mapping(bootstrap_env, 6))
                  .replace('__SECRET_SERVICE_ENV__', mapping(profile['secret_service_environment'], 6))
                  .replace('__ACTIONS_ENABLED__', 'true' if runner else 'false')
                  .replace('__SLICE__', slice_name))
    services = infra + proxy_service(profile, slice_name, flag(environ, 'AGENSH_MODEL_ROUTE'))
    if mode == 'allowlist':
        services += EGRESS_FILTER.replace('__SLICE__', slice_name)
    if runner:
        services += (ACT_RUNNER.replace('__ACT_RUNNER_ENV__', mapping(act_runner_env, 6))
                               .replace('__SLICE__', slice_name))
    services = join_ci(services, runner)

    mounts = [f'{profile["brief"]}:/opt/agensh/prompts/benchmark_brief.md:ro',
              *profile['agent_mounts'],
              *(f'../{source}:/opt/agensh/{target}:ro' for source, target in WORKER_FILES),
              *(f'../agent/{harness}/{name}:/opt/agensh/{harness}/{name}:ro' for name in HARNESS_FILES[harness]),
              *items(environ.get('AGENSH_EXTRA_MOUNTS'))]
    entrypoint = ''
    if profile['agent_entrypoint']:
        entrypoint = '    entrypoint: [' + ', '.join(f'"{part}"' for part in profile['agent_entrypoint']) + ']\n'
    agent_block = (AGENT_BLOCK.replace('__AGENT_ENTRYPOINT__', entrypoint)
                              .replace('__AGENT_MOUNTS__', ''.join(f'      - {mount}\n' for mount in mounts)))
    out = [header, services]
    out += [agent_block.replace('__SHORT__', short) for short in agents]
    out += [ROUTER_BLOCK.replace('__SHORT__', short) for short in agents]
    out.append(networks(profile, mode, runner))
    text = ''.join(out)
    if not slice_name:
        text = re.sub(r'^ *cgroup_parent: \n', '', text, flags=re.M).replace(' --cgroup-parent=}', '}')
    # Every container joins the default network, one port of its Linux bridge each, and a bridge has 1,023.
    containers = len(re.findall(r'^  [a-z][a-z0-9-]*:$', text.split('\nservices:\n')[1].split('\nnetworks:\n')[0],
                                flags=re.M))
    if containers > BRIDGE_PORTS:
        most = count - (containers - BRIDGE_PORTS + 1) // 2
        raise ValueError(f'{count} workers need {containers} containers on the stack\'s network, and a Linux bridge '
                         f'holds {BRIDGE_PORTS}: at most {most} workers fit in one stack')
    return text


def main():
    parser = argparse.ArgumentParser(description='Render an Agensh team Compose stack.')
    parser.add_argument('--benchmark', required=True, help='a directory of tasks/ with a compose_profile.py')
    parser.add_argument('--workers', type=int)
    parser.add_argument('--env-file', type=Path,
                        help="the profile whose values are the generator's inputs (default: the environment)")
    parser.add_argument('--output', type=Path, help='write here, atomically (default: standard output)')
    args = parser.parse_args()
    if args.workers is not None and args.workers < 1:
        parser.error('--workers must be positive')
    if args.env_file and not args.env_file.is_file():
        parser.error(f'no env file at {args.env_file}')
    # Only the env file's values: a variable left in the shell does not change the stack.
    environ = read_env_file(args.env_file) if args.env_file else None
    try:
        text = build(args.workers, benchmark=args.benchmark, environ=environ)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if args.output is None:
        sys.stdout.write(text + '\n')
        return
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Readers (make ps during a run) never see a partial file.
    descriptor, temporary = tempfile.mkstemp(prefix=args.output.name + '.', dir=args.output.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            stream.write(text + '\n')
        os.chmod(temporary, 0o644)
        os.replace(temporary, args.output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


if __name__ == '__main__':
    main()
