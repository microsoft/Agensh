"""A run's own processes: the shared context board, the identity service, the run's skills, and for each worker
its bridge (which runs the harness) and its router. All are processes of this user on this host; the board
and the identity service listen on this host only, on ports that were free when the run began.

A worker slot has one account at a time (core/secret-service/identities.py). Its router exits when the account
changes, and is started again for the new one; when the slot is closed (its worker retired with nothing left
to do, a skill terminated it, or the run is past its refresh cutoff) both its processes are stopped, and the
slot stays closed.
"""

from __future__ import annotations

import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import threading
import time

from . import bootstrap
from .bootstrap import Api
from .gitea import Gitea
from .mattermost import ADMIN_USER as CHAT_ADMIN, Mattermost
from .model_route import ModelRoute
from .paths import CORE, ROOT, Install
from .run import BOARD, Run
from .util import (OWN_PYTHON, RUN_TAG, Failure, Service, free_port, http, load_module, log, now_ms, read_json, read_worker_json,
                   tagged_processes, wait_until, write_json)

# What a run leaves in the task's database besides the board's history: the workers' event queues and what
# they have been shown. A new run of the task starts without them.
RUN_TABLES = ('events', 'cursors', 'agent_kv', 'shown', 'pending_leases', 'board_cursor')
# A process that keeps failing is started again after longer and longer; one that has failed this many times
# in a row ends the run.
RESTART_DELAYS = (1, 2, 5, 10, 20, 30)
RESTART_LIMIT = 10
# A process that stayed up this long before failing counts as having worked: its failures start at none again.
SETTLED_SECONDS = 120
# Limit the backlog before the first ACP prompt, not the number of workers that can be at work.
STARTING_WORKERS = 24
# A large team's first connection can include a checkout and the harness setup (itself allowed 120s).
LARGE_TEAM_SETUP_SECONDS = 120
# How long the first chat catch-up may wait before the router gets its kickoff.
CATCHUP_SECONDS = 30
# How Node is started for a worker's router (the skill's own Node, 24: install.py).
ROUTER_NODE_OPTIONS = ('--use-system-ca', '--use-env-proxy')


def open_accounts(run: Run) -> list[tuple[str, str, str]]:
    """The accounts of a run that are not on record as closed: (slot, account, which record names it). `current`
    is a slot's last account as the identity service recorded it, `none` the one the run was given for a slot
    that service has no record of, and `pending` one that was being made to replace another."""
    found = []
    for slot in run.slots:
        current = read_json(run.identities / slot / 'current.json')
        if isinstance(current, dict):
            if current.get('username') and not current.get('retired'):
                found.append((slot, str(current['username']), 'current'))
        elif any((run.tokens / f'agent-{slot}.{kind}').exists() for kind in ('token', 'password')):
            # Its password is written before the account is made, its token after: a start that ended in
            # between left an account.
            found.append((slot, slot, 'none'))
        pending = read_json(run.identities / slot / 'pending.json')
        if isinstance(pending, dict) and pending.get('username'):
            found.append((slot, str(pending['username']), 'pending'))
    return found


def close_accounts(run: Run, gitea: Gitea) -> list[str]:
    """Close in Gitea, and on record, what the identity service left open of a run's accounts: a closed account
    cannot sign in and is no member of the task's organization. Returns the accounts that are still open (Gitea
    is not the task's, does not answer, or refused); results.collect_again closes them later."""
    accounts = open_accounts(run)
    if not accounts:
        return []
    try:
        elsewhere = gitea.other_than(run.task.record().get('gitea'))
    except Failure:
        elsewhere = None
    if elsewhere or not gitea.running():
        return [account for _, account, _ in accounts]
    org, left = run.spec['org'], []
    # The accounts that a later run of the task has taken over (a slot's first one has the slot's name) are its own.
    runs = run.task.record().get('runs') or []
    later = {slot for name in runs[runs.index(run.name) + 1:] if Run(name).exists() for slot in Run(name).slots} \
        if run.name in runs else set()
    for slot, account, record in accounts:
        status = 200
        if account not in later:
            status, _ = gitea.api('PATCH', f'/admin/users/{account}', dict(
                source_id=0, login_name=account, active=False, prohibit_login=True, max_repo_creation=0))
            if status == 200:
                status, _ = gitea.api('DELETE', f'/orgs/{org}/members/{account}')
        if status not in (200, 204, 404):
            # Neither closed nor never made.
            left.append(account)
            continue
        directory = run.identities / slot
        if record == 'pending':
            (directory / 'pending.json').unlink(missing_ok=True)
        else:
            current = read_json(directory / 'current.json')
            current = current if isinstance(current, dict) else dict(worker=slot, username=account)
            directory.mkdir(parents=True, exist_ok=True)
            write_json(directory / 'current.json', dict(
                current, retired=True, unreplaced=current.get('unreplaced') or ('run_end' if record == 'current'
                                                                                else 'not_started')))
    for slot in run.slots:
        # A record of a replacement that names no account yet: nothing of it was made.
        pending = read_json(run.identities / slot / 'pending.json')
        if isinstance(pending, dict) and not pending.get('username'):
            (run.identities / slot / 'pending.json').unlink(missing_ok=True)
    if left:
        log(f'WARNING: {len(left)} account(s) of the run are still open in Gitea: {", ".join(left)}')
    return left


def clear_run_tables(database) -> None:
    """Empty what an earlier run of the task left in its database besides the board's history."""
    if not database.exists():
        return
    connection = sqlite3.connect(database, timeout=30)
    try:
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in RUN_TABLES:
            if table in present:
                connection.execute(f'DELETE FROM {table}')
        connection.commit()
    finally:
        connection.close()


class Slot:
    """One worker of the team: its bridge and its router."""

    def __init__(self, name: str):
        self.name = name
        self.bridge: Service | None = None
        self.router: Service | None = None
        self.woken = False
        self.woken_at = 0.0
        self.closed = False
        self.reason: str | None = None
        # Of one that was added while the team worked: why it could not be started. Of one the user removed: what
        # it had not merged, and where that is (None until it has gone).
        self.error: str | None = None
        self.left: list[str] | None = None
        # A new worker was brought in for it after it had retired (changes.py, reopen).
        self.followed = False
        # Held while its processes are started for the first time, and while they are stopped for good.
        self.lock = threading.Lock()
        self.failures = {'bridge': 0, 'router': 0}
        self.retry_at = {'bridge': 0.0, 'router': 0.0}


class Team:
    def __init__(self, run: Run, environment: dict[str, str], install: Install, gitea: Gitea, chat: Mattermost):
        self.run, self.install, self.gitea, self.chat = run, install, gitea, chat
        spec = run.spec
        # What every process of the run starts from: the caller's environment without its harness session, the
        # run's settings, and the run's name, by which a process left behind is found.
        self.environment = dict(environment, **{str(key): str(value) for key, value in
                                                (spec.get('environment') or {}).items()})
        self.environment[RUN_TAG] = run.name
        self.environment['AGENT_HARNESS'] = spec['harness']
        self.secret = secrets.token_hex(24)
        # The board takes a request only with this (or with the secret above): every user of this host can
        # connect to it.
        self.board_token = secrets.token_hex(24)
        self.board_port = free_port()
        self.identity_port = free_port()
        self.board: Service | None = None
        self.identity: Service | None = None
        self.skills: Service | None = None
        self.route: ModelRoute | None = None        # the way to a model provider of the user's own, where there is one
        self.slots = {name: Slot(name) for name in run.slots}
        # The workers that the run's services know: one that is added is among them once it has its accounts.
        self.members = run.slots
        self.chat_ids: dict = {}
        self.closers: list[threading.Thread] = []
        self._chat_api: Api | None = None

    # ---- addresses
    @property
    def board_url(self) -> str:
        return f'http://127.0.0.1:{self.board_port}'

    @property
    def identity_url(self) -> str:
        return f'http://127.0.0.1:{self.identity_port}'

    def identity_of(self, slot: str) -> dict:
        record = read_json(self.run.identities / slot / 'current.json')
        return record if isinstance(record, dict) else {}

    def size(self) -> int:
        """How many workers the team has: those the user removed are none of it any more, nor those that others were
        brought in for."""
        return sum(slot.reason != 'removed' and not slot.followed for slot in self.slots.values())

    # ---- the shared services
    def board_members(self) -> dict[str, str]:
        return dict(BOARD_MEMBERS_JSON=json.dumps({BOARD: self.members}), SYSTEM_AGENTS=','.join(self.members))

    def start_board(self) -> None:
        run, spec = self.run, self.run.spec
        database = run.task.database
        database.parent.mkdir(parents=True, exist_ok=True)
        clear_run_tables(database)
        env = dict(self.environment,
                   AGENSH_DB_PATH=str(database), BOARD_LISTEN_HOST='127.0.0.1', BOARD_LISTEN_PORT=str(self.board_port),
                   **self.board_members(),
                   SECRET_SERVICE_INTERNAL_AUTH=self.secret, BOARD_TOKEN=self.board_token,
                   BOARD_ACP_ROOT=str(run.acp),
                   BOARD_RUN_START_MS=str(spec['start_ms']), BOARD_LIFECYCLE_DIR=str(run.dir / 'lifecycle'),
                   # What the workers' harness puts before the board's tool names: the board names its tools
                   # in what it renders as the workers call them.
                   MCP_BOARD=load_module('agensh_harness_config', CORE / 'agent/harness_config.py')
                   .mcp_tool_prefix(spec['harness'], 'board'))
        self.board = Service('board', [*OWN_PYTHON, CORE / 'board-service/main.py'], env, run.logs / 'board.log',
                             cwd=CORE / 'board-service').start()
        wait_until(lambda: http('GET', self.board_url + '/healthz', timeout=5)[0] == 200, 60,
                   what='the shared context board', alive=self.board.running, detail=self.board.describe)

    def start_identity(self) -> None:
        run, spec = self.run, self.run.spec
        env = dict(self.environment,
                   SECRET_SERVICE_INTERNAL_AUTH=self.secret, SECRET_SERVICE_TOKENS_DIR=str(run.tokens),
                   SECRET_SERVICE_HOST='127.0.0.1', SECRET_SERVICE_PORT=str(self.identity_port),
                   SECRET_SERVICE_IDENTITY_DIR=str(run.identities), AGENTS=','.join(self.members),
                   GITEA_HOST=self.gitea.url, GITEA_ORG=spec['org'], MATTERMOST_HOST=self.chat.url,
                   MATTERMOST_ADMIN_USER=CHAT_ADMIN, MATTERMOST_ADMIN_PASSWORD=self.chat.admin_password,
                   AGENSH_RUN_CONTROL_FILE=str(run.clock_file),
                   KICKOFF_FILE=str(run.skills / 'shared/prompts/kickoff.txt'),
                   KICKOFF_BRIEF_FILE=str(run.kickoff_brief))
        self.identity = Service('identity', [*OWN_PYTHON, CORE / 'secret-service/main.py'], env,
                                run.logs / 'identity.log').start()
        wait_until(lambda: http('GET', self.identity_url + '/healthz', timeout=5)[0] == 200, 120,
                   what='the identity service', alive=self.identity.running, detail=self.identity.describe)
        missing = [slot for slot in run.slots if not self.identity_of(slot).get('username')]
        if missing:
            raise Failure(f'the identity service has no account for {", ".join(missing)}:\n{self.identity.describe()}')

    def write_services(self) -> None:
        """Where the run's services answer and with which credentials, for the run's skills (for this user only)."""
        admin = self.gitea.admin()
        write_json(self.run.services_file, dict(
            board_url=self.board_url, accounts_url=self.identity_url, internal_auth=self.secret,
            mattermost_url=self.chat.url, mattermost_admin_user=CHAT_ADMIN,
            mattermost_admin_password=self.chat.admin_password,
            gitea_url=self.gitea.url, gitea_token=admin['token'],
            **({'usage_url': self.run.spec['usage_url']} if self.run.spec.get('usage_url') else {})))

    def start_skills(self) -> None:
        """The run's skills, beside the team (skills/infra/cli.py `run`)."""
        run = self.run
        self.skills = Service('skills', [*OWN_PYTHON, '-m', 'skills', 'run', '--config', run.skills / 'run.json'],
                              self.environment, run.logs / 'skills.log', cwd=ROOT, grace=60).start()

    def ask_service(self, url: str, body: dict) -> None:
        """A request of the launcher's own to the board or the identity service. One that is being started again
        is asked again."""
        for wait in (1, 2, 5, 10, 20, None):
            status, value, _ = http('POST', url, body, {'X-Internal-Auth': self.secret}, 120)
            if status == 200:
                return
            if wait is None:
                raise Failure(f'{url} answered {status or "nothing"}: {str(value)[:200]}')
            time.sleep(wait)

    def enroll(self, slot: Slot) -> None:
        """Give a worker that is added while the team works what the others were given at the start: its accounts,
        its checkout, and its place with the board, the identity service and the skills. None of these is started
        again for it, which would cut off what the others are doing."""
        run, spec, admin = self.run, self.run.spec, self.gitea.admin()
        for wait in (2, 5, None):
            try:
                bootstrap.add_worker(self.gitea.url, admin['token'], spec['org'], spec['repository'], slot.name, run.tokens,
                                     self.chat_api(), self.chat_ids)
                break
            except Failure:
                self._chat_api = None
                if wait is None:
                    raise
                time.sleep(wait)
        if spec.get('workspace_from'):
            bootstrap.copy_checkouts(Path(spec['workspace_from']), [run.work / slot.name])
        self.members = [*self.members, slot.name]
        # One that stops later is started with the worker among its own.
        self.board.env.update(self.board_members())
        self.identity.env['AGENTS'] = ','.join(self.members)
        self.ask_service(self.board_url + '/system/members', dict(agent=slot.name))
        self.ask_service(f'{self.identity_url}/identities/{slot.name}/admit', {})
        settings = run.skills / 'run.json'
        write_json(settings, dict(read_json(settings), workers=self.members), 0o644)

    # ---- the workers
    def bridge_environment(self, slot: str) -> dict[str, str]:
        run, spec = self.run, self.run.spec
        shared = run.skills / 'shared'
        env = dict(self.environment,
                   AGENT_NAME=slot, AGENT_SLOT_DIR=str(run.agents / slot), AGENT_WORKSPACE=str(run.work / slot),
                   ACP_SOCKET_PATH=str(run.acp / slot / 'agent.sock'),
                   ACP_TRAJECTORY_DIR=str(run.trajectories / slot),
                   ACP_IDENTITY_FILE=str(run.identities / slot / 'current.json'),
                   AGENSH_RUN_CONTROL_FILE=str(run.clock_file),
                   ROLE_PROMPT_FILE=str(shared / 'prompts/agents.md'), SKILL_BRIEFS_FILE=str(shared / 'briefs.md'),
                   TASK_BRIEF_FILE=str(run.request_file),
                   GITEA_HOST=self.gitea.url, GITEA_ORG=spec['org'], REPOS=spec['repository'],
                   MATTERMOST_HOST=self.chat.url, BOARD_SERVICE_URL=self.board_url, BOARD_IDS=BOARD,
                   BOARD_TOKEN=self.board_token,
                   # The worker's temporary directory, at a short path (a socket made there must fit one).
                   AGENT_TMP_DIR=str(run.tmp / str(run.slots.index(slot) + 1)),
                   TEAM_WORKERS=str(self.size()), TASK_CHANNEL_NAME=spec['channel'],
                   AGENT_NODE=str(self.install.node), GITEA_MCP_BIN=str(self.install.gitea_mcp),
                   MATTERMOST_MCP_BIN=str(self.install.mattermost_mcp),
                   ACP_WORKER_TAG=f'{run.name}:{slot}')
        # A benchmark's standing brief, when the run's pack has one (the supervisor writes it with the role).
        brief = shared / 'prompts/benchmark_brief.txt'
        if brief.is_file():
            env['BENCHMARK_BRIEF_FILE'] = str(brief)
        if spec.get('workspace_from'):
            # The checkout began as a copy that holds what is installed and built there (`agensh start
            # --workspace-from`): what Git ignores in it stays from one session of the slot to the next.
            env['AGENT_WORKSPACE_KEEP_IGNORED'] = 'true'
        model, shared_model = (spec.get('agent_models') or {}).get(slot.removeprefix(f'{spec["org"]}-')), env.get('LLM_MODEL')
        if model:
            env['LLM_MODEL'] = model
        # (Made for the team's model: a worker with another one reaches the provider as the user's sessions do.)
        if self.route is not None and env.get('LLM_MODEL') == shared_model:
            env['AGENT_MODEL_ROUTE'] = self.route.worker(slot)
        if not spec.get('direct_calls'):
            env['AGENT_ASK_PICTURES'] = '1'         # (core/agent/pi/team.mjs)
        # What the run gives each worker of its own (`agensh start --worker-env`), with the worker's name and
        # its checkout in it.
        own = spec.get('worker_environment') or {}
        for key, value in own.items():
            env[str(key)] = str(value).replace('{worker}', slot).replace('{workspace}', str(run.work / slot))
        # Their names: a Codex worker's commands have them whatever the user's own policy leaves out.
        env['AGENT_WORKER_ENV'] = ','.join(own)
        return env

    def router_environment(self, slot: str) -> dict[str, str]:
        run = self.run
        # (The user's options for Node may be for another release: one that this Node does not know keeps it from starting.)
        env = {name: value for name, value in self.environment.items() if name != 'NODE_OPTIONS'}
        workers = len(run.slots)
        if workers > STARTING_WORKERS:
            env.setdefault('ACP_INIT_TIMEOUT_MS', str(LARGE_TEAM_SETUP_SECONDS * 1000))
        return dict(env,
                    AGENT_NAME=slot, GITEA_HOST=self.gitea.url, AGENSH_DB_PATH=str(run.task.database),
                    SECRET_SERVICE_URL=self.identity_url, SECRET_SERVICE_INTERNAL_AUTH=self.secret,
                    ACP_SOCKET_PATH=str(run.acp / slot / 'agent.sock'), AGENT_WORKSPACE=str(run.work / slot),
                    GROUP_MESSAGE_DIR=str(run.agents / slot / 'state/group-messages'), MINI_ROUTER_PORT='off',
                    KICKOFF_SENDER=CHAT_ADMIN, MATTERMOST_HOST=self.chat.url,
                    # A large team's routers do not all read at once what they missed: a quarter of a second for
                    # each worker, up to the usual 30.
                    MATTERMOST_CATCHUP_STAGGER_MS=str(min(CATCHUP_SECONDS * 1000, 250 * workers)),
                    # The chat is this run's: a worker that is woken late reads what was written to it from the start on.
                    MATTERMOST_CATCHUP_LOOKBACK_MS=str(max(0, now_ms() - run.spec['created_ms']) + 60_000),
                    BOARD_SERVICE_URL=self.board_url, BOARD_IDS=BOARD, BOARD_TOKEN=self.board_token,
                    TASK_BRIEF_FILE=str(run.request_file), TASK_ISSUE='1' if run.spec.get('task_issue') else '',
                    # The run's start: event times in a prompt are relative to it.
                    AGENSH_RUN_START_MS=str(run.spec['start_ms']))

    def start_bridge(self, slot: Slot) -> None:
        run = self.run
        for directory in (run.agents / slot.name, run.acp / slot.name, run.trajectories / slot.name, run.work):
            directory.mkdir(parents=True, exist_ok=True)
        # Ending a generation archives its state and resets its checkout, which takes a while: the bridge is
        # given that time when it is stopped.
        slot.bridge = Service(f'bridge {slot.name}', [*OWN_PYTHON, CORE / 'agent/worker_setup.py'],
                              self.bridge_environment(slot.name), run.logs / f'{slot.name}.bridge.log',
                              grace=300).start()

    def start_router(self, slot: Slot) -> None:
        # With the system's certificate authorities and the proxy the environment names, as the launcher,
        # Git and the Gitea tools have them: a Gitea of the user's own may need either (Node takes neither
        # by itself). The team's services on this host are among the hosts no proxy is used for.
        slot.router = Service(f'router {slot.name}', [self.install.node, *ROUTER_NODE_OPTIONS, self.install.router],
                              self.router_environment(slot.name), self.run.logs / f'{slot.name}.router.log',
                              grace=15).start()

    def settle_messages(self, slot: Slot) -> None:
        """Have the senders told of the messages to it that the last agent of a closed slot did not read: a router
        does that when it finds its slot closed, and ends."""
        self.start_router(slot)
        try:
            slot.router.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            slot.router.stop()

    def socket_ready(self, slot: Slot) -> bool:
        return (self.run.acp / slot.name / 'agent.sock').exists()

    # ---- the chat, as its administrator
    def chat_api(self) -> Api:
        if self._chat_api is None:
            token = self.chat.login(CHAT_ADMIN, self.chat.admin_password)
            if token is None:
                raise Failure('the chat administrator cannot log in')
            self._chat_api = Api(self.chat.url + '/api/v4', 'Bearer ' + token, 'Mattermost')
        return self._chat_api

    def kickoff(self) -> str:
        """The message every worker's session begins with: the run's kickoff text with the request in it."""
        run = self.run
        template = (run.skills / 'shared/prompts/kickoff.txt').read_text(encoding='utf-8')
        brief = run.kickoff_brief.read_text(encoding='utf-8')
        return template.replace('${TASK_BRIEF}', brief.rstrip('\n')).rstrip('\n')

    def send_kickoff(self, slot: Slot, stopping: threading.Event) -> None:
        """Send the slot's account the kickoff as a direct message from the chat's administrator; its router
        gives it to the worker as its first prompt."""
        identity = self.identity_of(slot.name)
        if not identity.get('mattermost_id'):
            raise Failure(f'{slot.name} has no chat account to send the kickoff to')
        last = None
        for attempt in range(3):
            if stopping.is_set():
                raise Failure(f'the run is ending: {slot.name} is not woken')
            try:
                api = self.chat_api()
                channel = api.call('POST', '/channels/direct', [self.chat_ids['administrator_id'],
                                                                identity['mattermost_id']])
                api.call('POST', '/posts', dict(channel_id=channel['id'], message=self.kickoff(),
                                                # Not the user's own message, whose account this is (core/mini-router).
                                                props=dict(agensh_run=True)))
                return
            except Failure as error:
                last = error
                self._chat_api = None
                stopping.wait(3)
        raise Failure(f'the kickoff could not be sent to {slot.name}: {last}')

    def wake(self, slot: Slot, stopping: threading.Event) -> None:
        """Start a worker: its bridge and its router, then its kickoff. `stopping` is set when the run is
        ending: the wake is given up at its next step, so that nothing of it is started under the run's end. So it
        is when the user removes the worker meanwhile."""
        def ending() -> bool:
            return slot.closed or stopping.is_set()

        with slot.lock:
            if ending():
                raise Failure(f'{slot.name} is not woken: it is closed, or the run is ending')
            self.start_bridge(slot)
            wait_until(lambda: self.socket_ready(slot), 120, what=f"{slot.name}'s bridge",
                       alive=lambda: slot.bridge.running() and not ending(), detail=slot.bridge.describe)
            if ending():
                raise Failure(f'{slot.name} is not woken: it is closed, or the run is ending')
            self.start_router(slot)
            self.send_kickoff(slot, stopping)
            slot.woken_at = time.monotonic()
            slot.woken = True
        log(f'{slot.name} woken')

    def jobs(self, slot: Slot) -> list[int]:
        """The processes of a command the worker left running (a job in the background). The harness and its
        MCP servers are one session of processes, which the bridge starts (Pi has each server in one of its own);
        a command that outlives its turn is in a session of its own."""
        bridge = slot.bridge.pid if slot.bridge is not None else None
        sessions = {}
        for pid in tagged_processes('AGENSH_WORKER_TAG', f'{self.run.name}:{slot.name}', below=True):
            try:
                # After the command's name, which may hold blanks and brackets: state, parent, group, session.
                fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
                sessions[pid] = (int(fields[1]), int(fields[3]))
            except (OSError, IndexError, ValueError):
                pass
        harness = {session for parent, session in sessions.values() if parent == bridge}
        for pid, (_, session) in sessions.items():
            try:
                if pid == session and str(CORE / 'agent/mcp').encode() in Path(f'/proc/{pid}/cmdline').read_bytes():
                    harness.add(session)
            except OSError:
                pass
        return [pid for pid, (_, session) in sessions.items() if session not in harness]

    # ---- keeping them running
    def _restart(self, slot: Slot, kind: str, service: Service, start) -> None:
        """Start a slot's process again after it stopped, later each time it fails again soon."""
        now = time.monotonic()
        if slot.retry_at[kind] == 0.0:
            if now - service.started_at > SETTLED_SECONDS:
                slot.failures[kind] = 0
            slot.failures[kind] += 1
            if slot.failures[kind] > RESTART_LIMIT:
                raise Failure(f'{service.name} stopped {slot.failures[kind]} times in a row '
                              f'(exit {service.exit_code()}):\n{service.describe()}')
            delay = RESTART_DELAYS[min(slot.failures[kind], len(RESTART_DELAYS)) - 1]
            slot.retry_at[kind] = now + delay
            log(f'{service.name} stopped (exit {service.exit_code()}); starting it again in {delay}s')
        if now >= slot.retry_at[kind]:
            slot.retry_at[kind] = 0.0
            start(slot)

    def tend(self, slot: Slot) -> None:
        """Look after one woken worker: close its slot when its account is retired without a replacement, start
        its router again for a new account, and start again what stopped without being asked to."""
        if not slot.woken or slot.closed:
            return
        identity = self.identity_of(slot.name)
        if identity.get('retired'):
            self.close(slot, identity.get('unreplaced') or 'retired')
            return
        blocked = read_worker_json(self.run.acp / slot.name / 'blocked.json')
        if isinstance(blocked, dict):
            # Its bridge serves no further session: what the last one left could not be archived and cleared.
            log(f'{slot.name} cannot go on: {str(blocked.get("reason"))[:300]}')
            self.close(slot, 'blocked')
            self.close_account(slot, 'blocked')
            # It has not retired on the board, where its claim would stand for the rest of the run.
            status, answer, _ = http('POST', f'{self.board_url}/system/board/{BOARD}/release', dict(agent=slot.name),
                                     {'X-Internal-Auth': self.secret}, 30)
            if status != 200:
                log(f'what {slot.name} had claimed is still claimed on the board (HTTP {status}): {str(answer)[:200]}')
            return
        if slot.bridge is not None and not slot.bridge.running():
            self._restart(slot, 'bridge', slot.bridge, self.start_bridge)
        if slot.router is not None and not slot.router.running():
            if slot.router.exit_code() == 0:
                # The router ends itself when the slot's account changed: it is started for the new one.
                slot.failures['router'], slot.retry_at['router'] = 0, 0.0
                self.start_router(slot)
            else:
                self._restart(slot, 'router', slot.router, self.start_router)

    def close(self, slot: Slot, reason: str) -> threading.Thread | None:
        """The slot is closed: its processes are stopped, beside whatever else the run is doing (the bridge
        finishes its generation's archive first, which takes a while), by the thread that is returned."""
        if slot.closed:
            return None
        slot.closed, slot.reason = True, reason
        log(f'{slot.name} is closed ({reason})')

        def stop() -> None:
            with slot.lock:
                if slot.router is not None:
                    slot.router.stop()
                if slot.bridge is not None:
                    slot.bridge.stop()

        closer = threading.Thread(target=stop, name=f'close {slot.name}', daemon=True)
        closer.start()
        self.closers.append(closer)
        return closer

    def settle(self, timeout: float) -> None:
        """Wait for the slots that are being closed to have stopped."""
        deadline = time.monotonic() + timeout
        for closer in self.closers:
            closer.join(timeout=max(0.0, deadline - time.monotonic()))

    def close_account(self, slot: Slot, reason: str) -> None:
        """Retire the slot's account at the run's end, whatever its worker was doing, and with it an account
        that was being made to replace it. A request that fails is made again, a few times: what is still
        open after is closed in Gitea itself (close_accounts)."""
        for wait in (2, 5, None):
            status, value, _ = http('POST', f'{self.identity_url}/identities/{slot.name}/close', dict(reason=reason),
                                    {'X-Internal-Auth': self.secret}, 120)
            if status == 200:
                return
            log(f'WARNING: the account of {slot.name} was not retired (HTTP {status}): {str(value)[:200]}')
            if wait is None:
                return
            time.sleep(wait)
