"""One Agensh team on one task: the stack, the clock, the skills, the submission and the teardown.

TeamAttempt is what an attempt does whatever the task; DeepSWE's Attempt (runner.py) says what is the
task's own: how its tasks are named, what its worker image needs, how the team repository is seeded and how
main becomes a submission. One worker is a team
of one: there is no other way to run a single agent.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

from .images import Commands
from .services import API, ServiceRequestError, error_context
from .settings import PROMPTS, attempt_skills, harness_settings, worker_memory_mb
from .state import runner_identity
from .usage import SESSION_ARCHIVES, session_calls, skill_sessions, unrecorded_usage, usage_summary
from .util import (ROOT, clean_environment, compose_environment, git_environment, load_module, now, render,
                   sha256, write_json)

# The model settings a team's containers get, which a skill's agents get too; no credential is among them.
MODEL_ENVIRONMENT = ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "COPILOT_PROVIDER_TYPE",
                     "COPILOT_PROVIDER_WIRE_MODEL", "COPILOT_EFFORT_FLAG", "COPILOT_NO_REMOTE_FLAG_ENABLED",
                     "AGENT_DISABLE_WEB_SEARCH", "AGENT_EXPLICIT_MODEL", "JOBS")
# Shared with every runner: the run's clock, for the bridges and the identity service.
run_control = load_module("agensh_run_control", ROOT / "core/common/run_control.py")
# The wake-up ramp, as the run configuration has it (by default 30 seconds apart in the first hour, then 3).
wake_schedule = load_module("agensh_wake_schedule", ROOT / "core/common/wake_schedule.py")
compose_generator = load_module("agensh_compose", ROOT / "core/tools/gen_compose_prod.py")
# Run in the board service's container, where the caller is the operator: each board writes its notes into the
# stack's data (board-lifecycle/<board>.jsonl), as ProgramBench's runner has it do (dump_board_lifecycle).
BOARD_LIFECYCLE = """import json, sys, urllib.request
base = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8660'
written = {}
for board in json.load(urllib.request.urlopen(base + '/healthz', timeout=10))['boards']:
    request = urllib.request.Request(base + '/board/' + board + '/lifecycle?viewer=harness', method='POST')
    written[board] = json.load(urllib.request.urlopen(request, timeout=60))['path']
print(json.dumps(written))
"""


def port_free(port: int) -> bool:
    with socket.socket() as probe:
        # A stack that has just stopped leaves closed connections on its port for about a minute; without this
        # the bind fails on them, though nothing listens. A port with a listener is still refused.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


@contextmanager
def host_lock(name: str, busy: str):
    """One job of a kind at a time on this host, whoever runs it: the lock file stays, usable by every user."""
    path = Path("/tmp") / (name + ".lock")
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        try:
            os.fchmod(descriptor, 0o666)
        except PermissionError:
            pass
    except PermissionError:
        # Another user's file from before locks were shared: a read-only descriptor locks as well.
        descriptor = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(busy) from None
        yield
    finally:
        os.close(descriptor)


@contextmanager
def stop_on_signals(stop: threading.Event):
    """SIGTERM and SIGINT ask running attempts to stop and keep their state."""
    handlers = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, lambda *_: stop.set())
    try:
        yield
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


@contextmanager
def egress_network(commands: Commands, run_dir: Path, plan_sha256: str):
    """The one network through which a job's model proxies leave the host; worker networks stay private."""
    name = "agensh-deepswe-egress-" + secrets.token_hex(8)
    commands.docker_run("network", "create", "--label", "org.agensh.plan=" + plan_sha256, name,
                        stdout=subprocess.DEVNULL)
    try:
        yield name
    finally:
        try:
            commands.docker_run("network", "rm", name, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError:
            # Failed attempts may retain stopped containers and their network.
            write_json(run_dir / "preserved-network.json", dict(name=name))


def task_environment(task: dict) -> dict:
    """The task's own container variables, without HOME: a worker's HOME stays inside AGENT_HOME."""
    return {str(key): str(value) for key, value in (task.get("environment") or {}).items() if str(key) != "HOME"}


class StartGroup:
    """Release all methods of one task/repeat on the same inference clock."""

    def __init__(self, members: int):
        self.members = members
        self.ready = set()
        self.condition = threading.Condition()
        self.started_at = None
        self.started_mono = None
        self.failed = False

    def abort(self):
        with self.condition:
            if self.started_at is None:
                self.failed = True
                self.condition.notify_all()

    def wait(self, member: str, stop: threading.Event, timeout: float = 900):
        with self.condition:
            if self.failed or stop.is_set():
                raise InterruptedError("A paired method failed or was cancelled before startup")
            if member in self.ready:
                raise ValueError("A paired method reached the start barrier twice")
            self.ready.add(member)
            if len(self.ready) == self.members:
                self.started_at, self.started_mono = now(), time.monotonic()
                self.condition.notify_all()
            deadline = time.monotonic() + timeout
            while self.started_at is None:
                if self.failed or stop.is_set() or time.monotonic() >= deadline:
                    self.failed = True
                    self.condition.notify_all()
                    raise InterruptedError("A paired method failed, timed out, or was cancelled before startup")
                self.condition.wait(min(0.25, max(0, deadline - time.monotonic())))
            return self.started_at, self.started_mono


class TeamAttempt:
    # The team stack's profile (tasks/<BENCHMARK>/compose_profile.py); the name of its Gitea
    # organization and Mattermost team, which is also the prefix of its accounts; its channel's title.
    BENCHMARK = ""
    ORG = ""
    CHANNEL_TITLE = ""
    # Mattermost's channel type: "P" (private) or "O" (open to the team); workers are members either way.
    CHANNEL_TYPE = "P"
    DEFAULT_SKILL_CONFIG = ""
    # How long a worker may take to open its ACP socket: retries, 2 seconds apart.
    WORKER_HEALTH_RETRIES = 60

    def __init__(self, plan: dict, prepared: dict, attempt: dict, commands=None, stop=None,
                 egress_network=None, start_group=None, network_subnets=None):
        self.plan, self.prepared, self.attempt = plan, prepared, attempt
        self.config = plan["config"]
        self.task = self.plan_task()
        self.images = prepared["tasks"][self.task_key]
        self.commands = commands or Commands(self.config["docker"])
        self.profile = compose_generator.load_profile(self.BENCHMARK)
        self.directory = Path(self.config["run_dir"]) / attempt["directory"]
        self.data = self.directory / "data"
        self.prompts = self.directory / "prompts"
        self.status = dict(status="preparing", started_at=now(), task=self.task_key,
                           workers=attempt["workers"], repeat=attempt["repeat"],
                           plan_sha256=plan["plan_sha256"], prepared_sha256=prepared["prepared_sha256"],
                           # Tells an attempt that is still running from one whose runner was killed.
                           runner=runner_identity())
        self.env = {}
        self.compose_variables = {}
        self.model_environment = {}
        self.compose = []
        self.services = {}
        self.started = False
        self.channel = None
        # The skill runtime of the attempt (python3 -m skills run), from the clock's start to its end.
        self.skills = None
        self.skills_log = None
        self.skills_restarted = False
        self.started_ms = 0
        self.deadline = None
        self.stop = stop or threading.Event()
        self.lock = threading.Lock()
        self.egress_network = egress_network
        self.start_group = start_group
        self.network_subnets = dict(network_subnets or {})
        self.settings = harness_settings(self.config)
        self.git_env = git_environment()

    # ---- what the task's attempt defines (runner.py's Attempt)
    @property
    def task_key(self) -> str:
        """The task's key in the plan's attempts and in the prepared images."""
        raise NotImplementedError

    def plan_task(self) -> dict:
        raise NotImplementedError

    @property
    def base_commit(self) -> str:
        raise NotImplementedError

    def task_variables(self) -> dict:
        """The benchmark's own Compose variables (see its compose profile)."""
        return {}

    def runtime_record(self) -> dict:
        """What the benchmark adds to runtime.json."""
        return {}

    def skill_options(self) -> dict:
        """RunConfig.options for the benchmark's skill pack."""
        return {}

    def seed_team(self):
        """Put the task's base on the team repository's main."""
        raise NotImplementedError

    def render_brief(self, team_id: str, channel_id: str) -> str:
        """The task brief the kickoff and issue #1 carry, once the Mattermost IDs exist."""
        raise NotImplementedError

    def export(self, git: list, head: str) -> dict:
        """Pin `head` of the fetched team repository as the submission; return its record."""
        raise NotImplementedError

    def fetch_extra(self, git: list, url: str, env: dict):
        """Fetch what else the benchmark keeps of the team repository, for diagnosis."""

    def snapshot(self, service: str, submitted: str) -> dict:
        """Archive what one worker's workspace holds beyond the submission; not graded."""
        raise NotImplementedError

    # ---- the stack
    def update(self, **values):
        with self.lock:
            self.status.update(values)
            write_json(self.directory / "status.json", self.status)

    def cc(self, *args, **kwargs):
        return self.commands.run(self.compose + list(args), env=self.env, **kwargs)

    def cc_capture(self, *args):
        return self.commands.capture(self.compose + list(args), env=self.env)

    def worker_names(self):
        return [f"worker{i}" for i in range(1, self.attempt["workers"] + 1)]

    def worker_services(self):
        return ["agent-" + name for name in self.worker_names()]

    def worker_environment(self) -> dict:
        return task_environment(self.task)

    def container(self, service):
        value = self.cc_capture("ps", "--all", "-q", service)
        if not value or "\n" in value:
            raise RuntimeError("Expected one container for " + service)
        return value

    def write_compose_variables(self, **values):
        """Compose variables go to compose.env: `sudo -n docker` keeps no environment. The file holds
        service credentials, never the upstream model credential."""
        self.compose_variables |= values
        self.env |= values
        profile = self.directory / "compose.env"
        profile.write_text("".join(f"{key}={value}\n" for key, value in self.compose_variables.items()))
        profile.chmod(0o600)
        return profile

    def setup_compose(self):
        self.data.mkdir()
        # The runner writes the run's clock here (run_control.py); services only read it.
        (self.data / "control").mkdir()
        # What a worker's session begins with, as the plan recorded it (worker/: the role, the kickoff and what
        # the run's skills tell the workers), where the workers read it; the skills publish there later
        # (skills/README.md). The skill runtime does not write it again.
        shutil.copytree(self.directory / "worker", self.data / "skills/shared")
        private = {name: secrets.token_hex(24) for name in
                   ("GITEA_ADMIN_PASSWORD", "MATTERMOST_ADMIN_PASSWORD", "MYSQL_PASSWORD",
                    "MYSQL_ROOT_PASSWORD", "SECRET_SERVICE_INTERNAL_AUTH")}
        config, a = self.config, self.attempt
        flags = self.images.get("copilot_flags", dict(effort="--reasoning-effort", no_remote=False))
        common = dict(PROFILE="data", DATA_ROOT=str(self.directory), ORG_NAME=self.ORG, REPOS="main",
                      AGENT_IMAGE=self.images["worker"]["id"], MODEL_ENV_FILE=config["model_env_file"],
                      AGENSH_WORKERS=str(a["workers"]), AGENSH_PROMPT_DIR=str(self.prompts),
                      ANTHROPIC_MODEL=config["model"], COPILOT_PROVIDER_TYPE=config["provider"],
                      COPILOT_PROVIDER_WIRE_MODEL=config["wire_model"],
                      COPILOT_EFFORT_FLAG=flags["effort"],
                      COPILOT_NO_REMOTE_FLAG_ENABLED="true" if flags["no_remote"] else "false",
                      AGENT_DISABLE_WEB_SEARCH="true", AGENT_EXPLICIT_MODEL="true",
                      ANTHROPIC_API_KEY="local-proxy-no-auth", ANTHROPIC_BASE_URL="http://egress-proxy:4180",
                      # Copilot caps Messages output at 32000; the egress proxy raises it.
                      MESSAGES_MAX_TOKENS=str(config["max_output_tokens"]),
                      EDGE_HTTP_PORT=str(a["http_port"]), EDGE_MM_PORT=str(a["mm_port"]),
                      GITEA_ADMIN_USER="chairman", MATTERMOST_ADMIN_USER="mmadmin", EDGE_DOMAIN="localhost",
                      MATTERMOST_SITE_URL=f"http://localhost:{a['mm_port']}",
                      PROXY_IMAGE=self.prepared["infra"]["proxy"]["id"],
                      JOBS=str(self.task["cpus"])) | self.task_variables() | self.settings.environment() | private
        if self.settings.harness == "claude":
            # Claude Code names the model as Anthropic does; the egress proxy sends the gateway's
            # name and the configured effort on every Messages request.
            common |= dict(UPSTREAM_ANTHROPIC_MODEL=config["wire_model"] or config["model"],
                           UPSTREAM_ANTHROPIC_EFFORT=config["reasoning_effort"])
        elif self.settings.harness == "codex":
            # The proxy holds Codex's tool outputs in Responses requests to the shared byte limit.
            common |= dict(UPSTREAM_AGENT_HARNESS="codex",
                           UPSTREAM_TOOL_OUTPUT_BYTES=str(self.settings.tool_output_bytes))
        for key, name in (("MINI_ROUTER_IMAGE", "router"), ("BOARD_IMAGE", "board"),
                          ("BOOTSTRAP_IMAGE", "bootstrap"), ("SECRET_SERVICE_IMAGE", "secret_service")):
            common[key] = self.prepared["shared"][name]["id"]
        # Compose runs on the attempt's variables alone, whatever the launching shell holds.
        self.env = compose_environment() | common
        self.compose_variables = dict(common)
        # A skill's agents get the workers' model settings.
        self.model_environment = self.settings.environment() | {
            name: common[name] for name in MODEL_ENVIRONMENT if common.get(name)}
        profile = self.write_compose_variables()
        base = self.directory / "compose-base.yml"
        # The stack is rendered from this attempt's settings alone, not from the launching shell.
        base.write_text(compose_generator.build(workers=a["workers"], benchmark=self.BENCHMARK,
                                                settings=self.settings, environ={}))
        self.compose = self.commands.docker + ["compose", "--project-name", a["project"],
                        "--project-directory", str(ROOT / "core/docker"), "--env-file", str(profile),
                        "--file", str(base)]
        overrides = {"services": {}}
        if self.egress_network:
            overrides["networks"] = {"egress": {"external": True, "name": self.egress_network}}
        for name, subnet in self.network_subnets.items():
            # "skills" is for the network the skill runtime makes for its agents, outside this stack.
            if name != "skills":
                overrides.setdefault("networks", {})[name] = {"ipam": {"config": [{"subnet": subnet}]}}
        for name, image_key in (("gitea", "gitea"), ("gitea-admin-init", "gitea"),
                                 ("nginx-edge", "nginx"), ("mysql", "mysql"), ("mattermost", "mattermost")):
            overrides["services"][name] = {"image": self.prepared["infra"][image_key]["id"]}
        # Workers get the task's limits (its memory within the run's cap); each router waits for its agent's socket.
        # The task's values as written: Compose would put its own variables in for a `$` in them.
        environment = {key: value.replace("$", "$$") for key, value in self.worker_environment().items()}
        memory = worker_memory_mb(config, self.task)
        for name in self.worker_names():
            overrides["services"][f"agent-{name}"] = dict(
                cpus=self.task["cpus"], mem_limit=f"{memory}m",
                memswap_limit=f"{memory}m", environment=environment,
                depends_on={"egress-proxy": {"condition": "service_healthy"}},
                # The check runs as root in the worker's directory: the shell's own test, no interpreter
                # that would import from there.
                healthcheck=dict(test=["CMD-SHELL", "test -S /var/run/acp/agent.sock"],
                                 interval="2s", timeout="3s", retries=self.WORKER_HEALTH_RETRIES))
            overrides["services"][f"mini-router-{name}"] = dict(
                depends_on={f"agent-{name}": {"condition": "service_healthy"}})
        overlay = self.directory / "compose-overrides.json"
        write_json(overlay, overrides)
        self.compose += ["--file", str(overlay)]
        rendered = json.loads(self.cc_capture("config", "--format", "json"))
        self.services = rendered["services"]
        # Catch inherited overrides, host networking, the Docker socket or the task's own tests and
        # solution before any container starts.
        for name in self.worker_services():
            worker = self.services[name]
            if set(worker["networks"]) != {"default"} or worker.get("privileged"):
                raise ValueError("Worker networking is not isolated: " + name)
            for mount in worker.get("volumes", []):
                source = mount.get("source", "")
                if source and (Path(source).is_relative_to(Path(self.task["path"])) or source == "/var/run/docker.sock"):
                    raise ValueError("Forbidden host mount in worker: " + source)
        write_json(self.directory / "runtime.json", dict(
            task=self.task_key, workers=a["workers"], model=config["model"], provider=config["provider"],
            wire_model=config["wire_model"], reasoning_effort=config["reasoning_effort"],
            max_prompt_tokens=config["max_prompt_tokens"], max_output_tokens=config["max_output_tokens"],
            budget=a["budget"], cpus_per_worker=self.task["cpus"], memory_mb_per_worker=memory,
            egress_network=self.egress_network, network_subnets=self.network_subnets,
            scheduling="task-paired" if self.start_group else "by-condition",
            harness=dict(vars(self.settings)), copilot_flags=flags,
            continuation="Agensh event-driven turns until the deadline; a retiring worker is replaced by a new "
                         "session, unless it was a replacement that retired within 10 minutes of its kickoff; "
                         "everything else around the workers' loop is the run's skills",
            # What the harness does around the team's loop (skills/README.md).
            skills=config.get("skills"), skill_config=config.get("skill_config"),
            skill_disable=config.get("skill_disable") or [],
            wake_up=dict(schedule=wake_schedule.as_json(self.wake_schedule()),
                         described=wake_schedule.describe(self.wake_schedule()),
                         kickoff="direct message once the worker and its router are up; the ramp is inside the budget"),
            image_ids={name: service["image"] for name, service in self.services.items()}) | self.runtime_record())

    # ---- the run's skills
    def skills_config(self) -> dict:
        """The skill runtime's configuration for this attempt (skills/infra/host.py RunConfig)."""
        a, task = self.attempt, self.task
        config_file = self.config.get("skill_config") or self.DEFAULT_SKILL_CONFIG
        # The selection and parameters the planned briefs were rendered with, which the runtime starts with.
        disabled = self.config.get("skill_disable") or []
        enabled, params, _ = attempt_skills(
            self.config.get("skills"), self.config.get("skill_params"),
            skill_config=config_file, prompt_dirs=[PROMPTS], disabled=disabled)
        agent = dict(image=self.images["worker"]["id"], environment=self.model_environment,
                     cpus=task["cpus"], memory=f"{worker_memory_mb(self.config, task)}m")
        # A scheduler may give the agents' network a subnet; Docker chooses one otherwise.
        if self.network_subnets.get("skills"):
            agent["subnet"] = self.network_subnets["skills"]
        return dict(
            task=self.BENCHMARK, project=a["project"], data=str(self.data), start_ms=self.started_ms,
            seconds=a["budget"], org=self.ORG, repository="main", board=self.profile["board"],
            channel=self.channel, workers=[f"{self.ORG}-{name}" for name in self.worker_names()],
            docker=list(self.commands.docker),
            config_file=config_file, enabled=enabled, params=params, disabled=disabled,
            # Where the skills find the task's texts, after the skill config's own directories: the
            # checkout's, which a run verifies against its plan before it starts.
            prompts=[f"tasks/{self.BENCHMARK}/prompts"],
            # The containers of the run's skills join the stack's slice.
            cgroup_parent=self.profile["slice"],
            options=self.skill_options(), agent=agent)

    def _skills_env(self) -> dict:
        env = clean_environment()
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(ROOT) if not existing else f"{ROOT}:{existing}"
        return env

    def _spawn_skills(self):
        return subprocess.Popen(
            [sys.executable, "-m", "skills", "run", "--config", str(self.data / "skills/run.json")],
            cwd=str(ROOT), stdout=self.skills_log, stderr=subprocess.STDOUT, env=self._skills_env())

    def start_skills(self):
        """The skill runtime runs from the clock's start to its end, as this user."""
        write_json(self.data / "skills/run.json", self.skills_config())
        self.skills_log = (self.directory / "skills.log").open("a")
        self.skills = self._spawn_skills()

    def watch_skills(self):
        """A skill runtime that died takes the deadline reminders, watchdogs and testers with it: record
        it, and start it again once (it resumes from its saved schedule)."""
        if self.skills is None or self.skills.poll() is None:
            return
        if self.skills.returncode == 0 and self.deadline is not None and self.deadline - time.monotonic() <= 60:
            # The runtime stops by itself when the run's duration is reached.
            return
        exits = list(self.status.get("skills_exits", [])) + [dict(code=self.skills.returncode, at=now())]
        self.update(skills_exits=exits)
        print(f"[{self.BENCHMARK}] WARNING {self.attempt['directory']}: the skill runtime exited "
              f"({self.skills.returncode}); see skills.log", flush=True)
        if self.skills_restarted:
            self.skills = None
            return
        self.skills_restarted = True
        self.skills = self._spawn_skills()

    def finish_skills(self, wait: float = 180):
        """Stop the skill runtime, which ends its runs and removes their containers and the network of
        their agents, remove what a runtime that died left behind, and record what the skills did."""
        if self.skills_log is None:
            return
        code = None
        if self.skills is not None:
            if self.skills.poll() is None:
                self.skills.terminate()
                try:
                    self.skills.wait(timeout=wait)
                except subprocess.TimeoutExpired:
                    self.skills.kill()
                    self.skills.wait()
            code = self.skills.returncode
        self.skills_log.close()
        self.skills_log = None
        cleaned = subprocess.run(
            [sys.executable, "-m", "skills", "clean", "--config", str(self.data / "skills/run.json")],
            cwd=str(ROOT), capture_output=True, text=True, env=self._skills_env())
        try:
            left = json.loads(cleaned.stdout)
        except ValueError:
            left = dict(error=(cleaned.stderr or cleaned.stdout).strip()[-300:])
        runs = {}
        for meta_file in sorted((self.data / "skills/runs").glob("*/run.json")):
            try:
                record = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            hook = record.get("hook") or record.get("group") or meta_file.parent.name
            counts = runs.setdefault(hook, {})
            status = record.get("status") or "unknown"
            counts[status] = counts.get(status, 0) + 1
        self.update(skills=dict(exit=code, runs=runs, left_behind=left))

    # ---- services
    def prepare_mm_directories(self):
        for name in ("data", "logs", "config", "plugins"):
            (self.data / "mattermost" / name).mkdir(parents=True, exist_ok=True)
        self.commands.docker_run("run", "--rm", "--network", "none", "--user", "0:0", "--volume",
                                  f"{self.data}/mattermost:/mm", "--entrypoint", "sh",
                                  self.prepared["infra"]["proxy"]["id"], "-c", "chown -R 2000:2000 /mm")

    def repository_url(self) -> str:
        return f"http://127.0.0.1:{self.attempt['http_port']}/{self.ORG}/main.git"

    def git_prefix(self, repository: Path) -> list:
        return ["git", "-c", "safe.directory=" + str(repository), "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-C", str(repository)]

    @contextmanager
    def git_auth(self):
        """The environment for the runner's Git over HTTP as the team's administrator: credentials
        come from an askpass helper, never from a URL, an argument or the operator's configuration."""
        helper = self.directory / "git-askpass.sh"
        helper.write_text("#!/bin/sh\ncase \"$1\" in\n"
                          "*Username*) printf '%s\\n' \"$AGENSH_GIT_USER\" ;;\n"
                          "*) printf '%s\\n' \"$AGENSH_GIT_PASSWORD\" ;;\nesac\n")
        helper.chmod(0o700)
        try:
            yield self.git_env | dict(GIT_ASKPASS=str(helper), AGENSH_GIT_USER="chairman",
                                      AGENSH_GIT_PASSWORD=self.env["GITEA_ADMIN_PASSWORD"])
        finally:
            helper.unlink(missing_ok=True)

    def setup_mattermost(self):
        api = API(f"http://127.0.0.1:{self.attempt['mm_port']}/api/v4")
        user, headers = api.request("POST", "/users/login",
                                    dict(login_id="mmadmin", password=self.env["MATTERMOST_ADMIN_PASSWORD"]))
        token = headers.get("Token")
        if not token:
            raise RuntimeError("Mattermost login returned no token")
        api.headers["Authorization"] = "Bearer " + token
        # Bootstrap created the team and the workers' accounts, or the stack did not come up.
        team = api.json("GET", "/teams/name/" + self.ORG)
        users = [api.json("GET", f"/users/username/{self.ORG}-{name}") for name in self.worker_names()]
        for member in [user] + users:
            api.json("POST", f"/teams/{team['id']}/members", dict(team_id=team["id"], user_id=member["id"]))
        # Every team has its task channel, whatever its size.
        name = self.profile["channel"]
        try:
            channel = api.json("GET", f"/teams/{team['id']}/channels/name/{name}")
        except ServiceRequestError as error:
            if error.context["http_status"] != 404:
                raise
            channel = api.json("POST", "/channels", dict(team_id=team["id"], name=name,
                                                        display_name=self.CHANNEL_TITLE, type=self.CHANNEL_TYPE))
        for worker in users:
            api.json("POST", f"/channels/{channel['id']}/members", dict(user_id=worker["id"]))
            api.json("GET", f"/channels/{channel['id']}/members/{worker['id']}")
        self.mm, self.mm_team, self.channel = api, team["id"], channel["id"]
        self.dm_channels = [api.json("POST", "/channels/direct", [user["id"], worker["id"]])["id"] for worker in users]
        self.task_brief = self.render_brief(team["id"], channel["id"])
        self.kickoff = render((self.directory / "worker/prompts/kickoff.txt").read_text(), dict(TASK_BRIEF=self.task_brief))
        self.update(mattermost_team_id=team["id"], task_channel_id=self.channel,
                    task_brief_sha256=sha256(self.task_brief.encode()), kickoff_sha256=sha256(self.kickoff.encode()))

    def post(self, channel, message):
        self.mm.json("POST", "/posts", dict(channel_id=channel, message=message))

    def gitea(self):
        basic = base64.b64encode(("chairman:" + self.env["GITEA_ADMIN_PASSWORD"]).encode()).decode()
        return API(f"http://127.0.0.1:{self.attempt['http_port']}/api/v1", {"Authorization": "Basic " + basic})

    # ---- the clock and the workers
    def start_team(self):
        # Each new worker session's first message is the kickoff with this brief, as recorded here for the
        # identity service (issue #1, which holds it too, can be edited by any worker).
        (self.data / "control/task_brief.md").write_text(self.task_brief.rstrip("\n") + "\n")
        issue = self.gitea().json("POST", f"/repos/{self.ORG}/main/issues",
                                  dict(title=self.task_key, body=self.task_brief))
        number = issue.get("number") if isinstance(issue, dict) else None
        self.update(task_issue_number=number)
        if number != 1:
            raise RuntimeError("The task must be Gitea issue #1 in a fresh repository")
        # The clock starts before the workers do, so the wake-up ramp is in the budget.
        self.start_clock()
        # Sessions are no longer refreshed in the last 15 minutes; the bridge gives each one the IDs.
        run_control.write_control(self.data / "control/run.json", self.started_ms, self.attempt["budget"],
                                  dict(team_id=self.mm_team, channel_id=self.channel))
        # Routers show event times from the run's start.
        self.write_compose_variables(**self.clock_variables())
        # The run's skills start with the clock, before any worker starts.
        self.start_skills()
        self.wake_workers()

    def clock_variables(self) -> dict:
        return dict(AGENSH_RUN_START_MS=str(self.started_ms))

    def start_clock(self):
        self.update(status="ready", ready_at=now())
        if self.start_group:
            started_at, started_mono = self.start_group.wait(str(self.directory), self.stop)
        else:
            if self.stop.is_set():
                raise InterruptedError("Inference cancelled before startup")
            started_at, started_mono = now(), time.monotonic()
        self.deadline = started_mono + self.attempt["budget"]
        self.started_ms = int((time.time() - (time.monotonic() - started_mono)) * 1000)
        self.update(status="running", inference_started_at=started_at, budget_seconds=self.attempt["budget"])

    def wake_schedule(self):
        """The run's wake ramp (wake_schedule in the run configuration; a plan made without it has the default)."""
        return wake_schedule.parse(self.config.get("wake_schedule"))

    def wake_workers(self):
        """Start each worker and its router on the ramp, then send it the kickoff by direct message: the next
        worker's start is the stagger of the minute of the ramp in which this one's began, or later.
        Later workers start with earlier workers' claims already on the board."""
        woken, schedule, ramp_start = [], self.wake_schedule(), time.monotonic()
        for index, name in enumerate(self.worker_names(), 1):
            if self.stop.is_set():
                raise InterruptedError("Inference cancelled during the wake-up ramp")
            if time.monotonic() >= self.deadline:
                break
            started = time.monotonic()
            self.cc("up", "--detach", "--no-build", "--no-deps", "--wait", "--wait-timeout", "900",
                    f"agent-{name}", f"mini-router-{name}")
            self.post(self.dm_channels[index - 1], self.kickoff)
            woken.append(now())
            self.update(workers_woken_at=woken)
            stagger = wake_schedule.stagger_at(schedule, started - ramp_start)
            while (delay := started + stagger - time.monotonic()) > 0 and index < self.attempt["workers"]:
                if self.stop.is_set():
                    raise InterruptedError("Inference cancelled during the wake-up ramp")
                time.sleep(min(1, delay))

    def wait_team(self):
        checked = time.monotonic()
        while (remaining := self.deadline - time.monotonic()) > 0:
            if self.stop.is_set():
                raise InterruptedError("Inference cancelled")
            if time.monotonic() - checked >= 15:
                checked = time.monotonic()
                self.watch_skills()
            time.sleep(min(1, remaining))

    # ---- the submission
    # Reading main at the deadline is tried this many times, these seconds apart: one failed request (a 502 of a
    # busy Gitea) must not lose an attempt that used its whole budget.
    EXPORT_RETRY_SECONDS = (5, 15, 30)

    def pin_main(self):
        """Fetch the team's main and export it against the base: the submission's record."""
        head = self.gitea().json("GET", f"/repos/{self.ORG}/main/branches/main")["commit"]["id"]
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40,64}", head):
            raise RuntimeError("Invalid submission commit")
        git = self.git_prefix(self.directory / "submission-repo")
        with self.git_auth() as env:
            self.commands.run(git + ["fetch", "-q", self.repository_url(), "main"], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self.fetch_extra(git, self.repository_url(), env)
        return self.export(git, head)

    def capture_submission(self, partial: bool = False):
        """Pin the team's main as the submission. `partial` is for an attempt that is failing: what the
        team had merged is kept for diagnosis, and the attempt never counts as exported."""
        cutoff = self.status.get("cutoff_requested_at") or now()
        self.update(status="exporting", cutoff_requested_at=cutoff, inference_finished_at=cutoff)
        try:
            for delay in (*self.EXPORT_RETRY_SECONDS, None):
                try:
                    record = self.pin_main()
                    break
                except Exception as error:
                    if delay is None:
                        raise
                    self.update(export_retries=self.status.get("export_retries", 0) + 1,
                                export_retry_error_type=type(error).__name__)
                    time.sleep(delay)
            if partial:
                self.update(submission=record, partial_submission=True)
            else:
                self.update(status="exported", submission=record)
        finally:
            # After the submission is pinned, keep what each worker had not merged.
            self.archive_worktrees((self.status.get("submission") or {}).get("head_commit", self.base_commit))

    def archive_worktrees(self, submitted: str):
        snapshots = {}
        for service in self.worker_services():
            try:
                snapshots[service] = self.snapshot(service, submitted)
            except Exception as error:
                snapshots[service] = dict(error_type=type(error).__name__, error_context=error_context(error))
        self.update(worktrees=snapshots)

    # ---- teardown
    def cleanup(self):
        if not self.started:
            return
        try:
            self.collect()
        finally:
            # The stack goes whatever collecting its records found, its anonymous volumes with it.
            self.cc("down", "--timeout", "30", "--volumes", "--remove-orphans")
            self.torn_down = True

    def collect(self):
        """Stop the workers, keep the stack's logs, check the archives and account the model calls."""
        self.cc("stop", "--timeout", "10", *[f"mini-router-{name}" for name in self.worker_names()])
        self.cc("stop", "--timeout", "600", *self.worker_services())
        self.save_board()
        with (self.directory / "compose.log").open("w") as stream:
            self.cc("logs", "--no-color", stdout=stream, stderr=subprocess.STDOUT)
        # Check archives as root in a no-network helper, without changing host ownership.
        self.commands.docker_run("run", "--rm", "--network", "none", "--user", "0:0", "--volume",
                                  str(self.data) + ":/data:ro", "--volume", str(ROOT / "core/agent/archive.py") + ":/archive.py:ro",
                                  "--entrypoint", "python3", self.prepared["infra"]["proxy"]["id"],
                                  "/archive.py", "check", "/data", stdout=subprocess.DEVNULL)
        # Copy native session logs before deleting the containers.
        model = self.config["wire_model"] or self.config["model"]
        prices = self.config.get("prices")
        usages, recorded, missing = [], set(), []
        for service in self.worker_services():
            if not self.cc_capture("ps", "--all", "-q", service):
                missing.append(service)
                continue
            path = self.directory / (service + "-sessions.tar")
            with path.open("wb") as stream:
                # A worker's sessions are in each generation's archive.
                self.commands.docker_run(
                    "run", "--rm", "--network", "none", "--user", "0:0", "--volume",
                    f"{self.data}/trajectories/{self.ORG}-{service.removeprefix('agent-')}:/archives:ro",
                    "--entrypoint", "python3", self.prepared["infra"]["proxy"]["id"], "-c", SESSION_ARCHIVES,
                    "/archives", stdout=stream)
            calls = session_calls(path)
            recorded.update(calls)
            usages.append(usage_summary(calls, model, prices))
        # The agents of skills are priced apart from the workers; their calls also pass the egress proxy.
        if (self.data / "skills/runs").is_dir():
            sessions = self.directory / "skills-sessions.tar"
            skill_sessions(self.data / "skills", sessions)
            calls = session_calls(sessions)
            recorded.update(calls)
            if calls:
                usages.append(dict(usage_summary(calls, model, prices), source="skills"))
        # A call no session recorded is a skill agent's when it came from their network.
        try:
            agents_network = [json.loads((self.data / "skills/network.json").read_text())["subnet"]]
        except (OSError, ValueError, KeyError):
            agents_network = []
        usages += unrecorded_usage(recorded, self.directory / "compose.log", model, skills=agents_network,
                                   prices=prices)
        self.update(usage=usages, archives_verified=True, missing_worker_containers=missing)

    def save_board(self):
        """Keep the board's notes with the attempt's data once no worker writes any more, while the board service
        still runs. An attempt whose board cannot write them goes on without them; status.json says why."""
        try:
            written = json.loads(self.cc_capture("exec", "-T", "board-service", "python3", "-c", BOARD_LIFECYCLE))
        except Exception as error:
            self.update(board_lifecycle=dict(error_type=type(error).__name__, error_context=error_context(error)))
            return
        self.update(board_lifecycle={board: "data/board-lifecycle/" + Path(path).name for board, path in written.items()})

    def run(self):
        if self.stop.is_set():
            raise InterruptedError("Inference cancelled before startup")
        if (self.directory / "status.json").exists():
            raise ValueError("Refusing to rerun an existing attempt: " + str(self.directory))
        self.update()
        error = None
        try:
            self.update(stage="ports")
            for port in (self.attempt["http_port"], self.attempt["mm_port"]):
                if not port_free(port):
                    raise RuntimeError(f"Attempt port {port} is already in use")
            self.update(stage="compose")
            self.setup_compose()
            if self.commands.docker_capture("ps", "--all", "--quiet", "--filter",
                                           "label=com.docker.compose.project=" + self.attempt["project"]):
                raise ValueError("Compose project already exists")
            self.started = True
            self.update(stage="infrastructure")
            self.prepare_mm_directories()
            infra = [name for name in self.services
                     if not name.startswith(("agent-worker", "mini-router-worker"))]
            self.cc("up", "--detach", "--no-build", "--wait", "--wait-timeout", "900", *infra)
            self.update(stage="seed_repository")
            self.seed_team()
            self.update(stage="mattermost")
            self.setup_mattermost()
            self.update(stage="worker_start")
            self.start_team()
            self.update(stage="inference")
            self.wait_team()
            self.update(stage="submission")
            # main is read at the deadline, before the skills stop.
            self.capture_submission()
            try:
                self.finish_skills()
            except Exception as skills_error:
                # The submission is in; stopping the skills no longer decides the attempt.
                self.update(skills_finish_error_type=type(skills_error).__name__,
                            skills_finish_error_context=error_context(skills_error))
        except BaseException as exc:
            error = exc
            if self.start_group:
                self.start_group.abort()
            if self.status.get("status") in ("running", "exporting"):
                # What the team had merged when the attempt failed is kept, marked as partial: it is
                # not graded as the attempt's result. An export that failed at the deadline is tried
                # once more this way.
                try:
                    self.capture_submission(partial=True)
                except Exception:
                    pass
            try:
                self.finish_skills(wait=30)
            except Exception:
                pass
            self.update(status="failed", error_type=type(exc).__name__, error_context=error_context(exc),
                        failed_stage=self.status.get("stage"), failed_at=now())
        finally:
            try:
                self.cleanup()
            except BaseException as cleanup_error:
                try:
                    self.cc("stop", "--timeout", "30")
                except Exception:
                    pass
                # A submission pinned at the deadline stays the attempt's result when only the
                # teardown failed; the runner still reports the failure.
                self.update(cleanup_error_type=type(cleanup_error).__name__,
                            cleanup_error_context=error_context(cleanup_error),
                            containers_preserved=not getattr(self, "torn_down", False), failed_at=now(),
                            **({} if error is None and self.status.get("status") == "exported"
                               else dict(status="failed")))
                if error is None:
                    error = cleanup_error
        if error is not None:
            raise error
        self.update(status="exported", finished_at=now())
