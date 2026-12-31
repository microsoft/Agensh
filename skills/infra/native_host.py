"""The host of a team that runs on this system (the launcher starts the skills beside it: agensh/supervisor.py).

    events        each worker's bridge appends its session, turn and tool events to <acp>/<worker>/events.jsonl
                  and touches <acp>/<worker>/activity; board/chat/repo events are polled every few seconds,
                  and only when a hook watches them
    services      the board, the identity service and Mattermost answer on this host, Gitea where the user
                  keeps it: the run's services file says where, and with which credentials
    environments  a directory of its own under <directory>/envs, where a skill's commands run; an agent's
                  environment runs one session of the run's harness there, with no account in the team
    files         artifacts live under <directory>/artifacts; published ones go to <directory>/shared, which
                  every worker can read
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
from pathlib import Path
import selectors
import shutil
import signal
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable
import uuid

from .acp import AcpClient
from .context import overlay_tree
from .run_state import write_json_atomic
from .host import (
    INPUT,
    OUTPUT,
    ROOT,
    Artifact,
    Conversation,
    Env,
    EnvSpec,
    Host,
    HostFailure,
    Reply,
    RunConfig,
    SkillError,
)


ARTIFACT_BYTES = 1 << 30
OUTPUT_HEAD, OUTPUT_TAIL = 20_000, 60_000
# Once a command is over, its output is read until nothing has come for OUTPUT_QUIET seconds, and for
# OUTPUT_LEFT seconds at most (a program it left behind may go on writing).
OUTPUT_QUIET, OUTPUT_LEFT = 0.2, 5.0
BOARD_OPERATOR = 'harness'
# What runs a skill's commands: `[[ ]]` and `pipefail` are bash's, and `sh` is another shell on many systems.
SHELL = shutil.which('bash') or 'sh'
# The events the host makes of the team's services, when a hook watches them: each has its feed, read with a
# cursor. A feed whose cursor was lost is read to its end in at most this many looks (the board's are 200 entries).
WATCH_FEEDS = ('board.entry', 'chat.message', 'repo.push')
HISTORY_LOOKS = 5000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
# How long the launcher may take to take a request for workers.
REOPEN_SECONDS = 120


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an answer and is not followed: the services' credentials are for the services alone."""

    def redirect_request(self, *_arguments):
        return None


# A request to this host goes direct, whatever proxy the user's environment names.
LOCAL = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
ELSEWHERE = urllib.request.build_opener(NoRedirect)


def harness_config():
    """The harness settings module of the workers (core/agent/harness_config.py)."""
    spec = importlib.util.spec_from_file_location('agensh_harness_config', ROOT / 'core/agent/harness_config.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_cursors(path: Path) -> dict | None:
    """What a cursor file holds: nothing when there is none yet, None when it cannot be read."""
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_cursors(path: Path, value: dict) -> None:
    """Replace a cursor file in one step, so a reader or a restart never sees part of it."""
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def clip_output(text: str) -> str:
    if len(text) <= OUTPUT_HEAD + OUTPUT_TAIL:
        return text
    return (
        text[:OUTPUT_HEAD]
        + f'\n… ({len(text) - OUTPUT_HEAD - OUTPUT_TAIL:,} characters not shown) …\n'
        + text[-OUTPUT_TAIL:]
    )


def bounded_run(command: list[str], data: bytes | None, timeout: float, *, cwd: Path | str | None = None,
                env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run a command and return its status and its output (stdout and stderr) as clip_output shows it, its
    start and its end, keeping no more of the output in memory than that takes: a build that prints gigabytes
    is not held whole. A command that runs past `timeout` is killed with what it started (status 124). A
    program the command left behind in a session of its own (a daemon) is not waited for, though it holds
    the output open: what it writes after the command is over is not the command's."""
    head_bytes, tail_bytes = OUTPUT_HEAD * 4, OUTPUT_TAIL * 4
    process = subprocess.Popen(command, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=cwd, env=env,
                               start_new_session=True)
    head, tail = bytearray(), bytearray()
    skipped = 0

    def take(block: bytes) -> None:
        nonlocal skipped
        room = head_bytes - len(head)
        if room > 0:
            head.extend(block[:room])
            block = block[room:]
        tail.extend(block)
        if len(tail) > tail_bytes:
            skipped += len(tail) - tail_bytes
            del tail[:len(tail) - tail_bytes]

    def feed() -> None:
        try:
            process.stdin.write(data)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    def end() -> None:
        """Whatever the command left running in its group goes with it."""
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()

    if data is not None:
        threading.Thread(target=feed, daemon=True).start()
    # Read with the time limit in view: to wait for the output's end is to wait for every program that holds it
    # open, also one the limit does not reach.
    output = process.stdout.fileno()
    os.set_blocking(output, False)
    deadline = time.monotonic() + timeout
    code, over = None, 0.0
    with selectors.DefaultSelector() as ready:
        ready.register(output, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if code is None:
                code = process.poll()
                if code is None and now >= deadline:
                    code = 124
                if code is not None:
                    end()
                    over = time.monotonic() + OUTPUT_LEFT
            elif now >= over:
                break
            if not ready.select(min(0.1, max(deadline - now, 0.0)) if code is None else OUTPUT_QUIET):
                if code is not None:
                    break
                continue
            try:
                block = os.read(output, 1 << 16)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not block:
                break
            take(block)
    if code is None:
        # The output ended before the command did (it closed it, or gave it away).
        try:
            code = process.wait(timeout=max(deadline - time.monotonic(), 0.0))
        except subprocess.TimeoutExpired:
            code = 124
        end()
    process.stdout.close()
    if not skipped:
        return code, clip_output((head + tail).decode('utf-8', 'replace'))
    start = head.decode('utf-8', 'replace')[:OUTPUT_HEAD]
    end = tail.decode('utf-8', 'replace')[-OUTPUT_TAIL:]
    hidden = len(head) + skipped + len(tail) - len(start.encode('utf-8')) - len(end.encode('utf-8'))
    return code, f'{start}\n… ({max(hidden, skipped):,} bytes not shown) …\n{end}'


class Services:
    """Requests to the team's services: the board and the identity service (with the run's internal secret),
    Mattermost (as its administrator) and Gitea (as the team's administrator)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.session: str | None = None
        self.values: dict | None = None

    def settings(self) -> dict:
        if self.values is None:
            try:
                self.values = json.loads(self.path.read_text(encoding='utf-8'))
            except (OSError, ValueError) as error:
                raise SkillError(f"the run's services file {self.path} cannot be read: {error}") from None
        return self.values

    def http(self, method: str, url: str, body=None, headers: dict | None = None, timeout: float = 30):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data, dict({'Content-Type': 'application/json'}, **(headers or {})),
                                         method=method)
        local = urllib.parse.urlsplit(url).hostname in ('127.0.0.1', 'localhost', '::1')
        try:
            with (LOCAL if local else ELSEWHERE).open(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError('response exceeds 16 MiB')
                return response.status, (json.loads(raw) if raw else None), response.headers
        except urllib.error.HTTPError as error:
            return error.code, error.read(500).decode('utf-8', 'replace')[:500], error.headers

    def mattermost_login(self, base: str) -> None:
        settings = self.settings()
        status, _, headers = self.http('POST', base + '/users/login', dict(
            login_id=settings['mattermost_admin_user'], password=settings['mattermost_admin_password']))
        if status != 200 or not headers.get('Token'):
            raise RuntimeError(f'the Mattermost administrator could not log in (HTTP {status})')
        self.session = headers['Token']

    def request(self, service: str, method: str, path: str, body=None, timeout: float = 30) -> tuple[int, object]:
        """Returns (status, body); status 0 with the reason when the service could not be reached."""
        settings = self.settings()
        try:
            if service in ('board', 'accounts'):
                base = settings[service + '_url'].rstrip('/')
                status, value, _ = self.http(method, base + path, body, {'X-Internal-Auth': settings['internal_auth']},
                                             timeout)
            elif service == 'gitea':
                base = settings['gitea_url'].rstrip('/') + '/api/v1'
                status, value, _ = self.http(method, base + path, body,
                                             {'Authorization': 'token ' + settings['gitea_token']}, timeout)
            elif service == 'mattermost':
                base = settings['mattermost_url'].rstrip('/') + '/api/v4'
                with self.lock:
                    if self.session is None:
                        self.mattermost_login(base)
                status, value, _ = self.http(method, base + path, body, {'Authorization': 'Bearer ' + self.session},
                                             timeout)
                if status == 401:
                    with self.lock:
                        self.mattermost_login(base)
                    status, value, _ = self.http(method, base + path, body,
                                                 {'Authorization': 'Bearer ' + self.session}, timeout)
            else:
                raise ValueError('unknown service ' + service)
        except Exception as error:  # reported to the caller, which decides what to do
            return 0, f'{type(error).__name__}: {error}'
        return status, value


class NativeEnv(Env):
    """A directory of its own under the skills' directory: a skill's commands run there, as this user."""

    def __init__(self, host: 'NativeHost', spec: EnvSpec, label: str, record: Path | None):
        self.host, self.spec, self.name, self.record = host, spec, spec.name, record
        clean = ''.join(c if c.isalnum() or c in '._-' else '_' for c in str(label))[:40] or 'env'
        self.root = host.directory / 'envs' / f'{clean}-{uuid.uuid4().hex[:8]}'
        self.closed = False
        self.workspace: Path | None = None      # a checkout that began as a copy of the workers' template
        self.lock = threading.Lock()
        for name in (INPUT, OUTPUT):
            (self.root / name).mkdir(parents=True)
        host.track(self)
        try:
            if spec.setup is not None:
                spec.setup(self)
        except BaseException:
            self.close()
            raise

    def path(self, relative: str) -> Path:
        """A path inside the environment; one that leaves it is refused."""
        target = (self.root / str(relative).lstrip('/')).resolve()
        if target != self.root.resolve() and not target.is_relative_to(self.root.resolve()):
            raise SkillError(f'{relative!r} is outside environment {self.name}')
        return target

    def environment(self) -> dict[str, str]:
        # As in a worker's session, by which what is installed there in development mode finds the checkout.
        own = {'AGENT_WORKSPACE': str(self.workspace)} if self.workspace else {}
        return dict(self.host.base_environment(), **own, **{str(k): str(v) for k, v in self.spec.environment.items()})

    def run(self, command: str, timeout: float = 600, input: str | None = None) -> dict:
        if self.closed:
            raise SkillError(f'environment {self.name} is closed')
        timeout = float(timeout)
        data = None if input is None else str(input).encode('utf-8')
        started = time.monotonic()
        code, output = bounded_run([SHELL, '-c', str(command)], data, timeout, cwd=self.root, env=self.environment())
        seconds = round(time.monotonic() - started, 1)
        return dict(code=code, out=output, timed_out=code == 124 and seconds >= timeout - 1, seconds=seconds)

    def put(self, source: Artifact | str | bytes, path: str) -> None:
        if self.closed:
            raise SkillError(f'environment {self.name} is closed')
        target = self.path(path)
        if isinstance(source, Artifact):
            # What the directory already holds stays, unless the artifact has a file of that name.
            overlay_tree(source.path, target)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source if isinstance(source, bytes) else str(source).encode('utf-8'))

    def take(self, path: str) -> Artifact:
        source = self.path(path)
        if not source.exists():
            raise SkillError(f'{path} does not exist in environment {self.name}')
        size = sum(item.lstat().st_size for item in ([source] if source.is_file() else source.rglob('*'))
                   if item.is_file() and not item.is_symlink())
        if size > ARTIFACT_BYTES:
            raise SkillError(f'{self.name}:{path} holds more than {ARTIFACT_BYTES >> 20} MiB')
        artifact = self.host.new_artifact(Path(path).name or self.name)
        if source.is_dir():
            shutil.copytree(source, artifact.path, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(source, artifact.path / source.name)
        return artifact

    def read(self, path: str, limit: int = 1_000_000) -> str:
        source = self.path(path)
        if not source.is_file():
            raise SkillError(f'{path} is not a readable file in environment {self.name}')
        with source.open('rb') as stream:
            return stream.read(int(limit)).decode('utf-8', 'replace')

    def checkout(self, commit: str, path: str = 'repository') -> Path:
        """Put a clone of the team's repository at `path`, with its history, at `commit`. In a run whose workers'
        checkouts began as copies of another one, it also holds what that one does and does not commit: the
        dependencies installed there, and what was built."""
        settings, target = self.host.services.settings(), self.path(path)
        gitea = settings['gitea_url'].rstrip('/')
        # The token is given in the environment, for requests to that Gitea alone: it is in no argument and not in
        # the clone, whose files a skill's commands and agents read.
        given = {'core.hooksPath': os.devnull, 'http.followRedirects': 'false', 'credential.helper': '', 'core.askPass': '',
                 'submodule.recurse': 'false',
                 f'http.{gitea}/.extraHeader': 'Authorization: token ' + settings['gitea_token']}
        env = dict(self.environment(), GIT_TERMINAL_PROMPT='0', GIT_LFS_SKIP_SMUDGE='1', GIT_CONFIG_COUNT=str(len(given)))
        for index, (key, value) in enumerate(given.items()):
            env[f'GIT_CONFIG_KEY_{index}'], env[f'GIT_CONFIG_VALUE_{index}'] = key, value
        template = self.host.config.workspace_from
        clone = target.with_name(target.name + '.clone') if template else target
        commands = [['git', 'clone', '--quiet', '--no-checkout', f'{gitea}/{self.host.org}/{self.host.repository}.git', str(clone)],
                    ['git', '-C', str(target), 'checkout', '--quiet', '--force', '--detach', commit]]
        if template:
            # The copy with the clone's repository in the place of its own, whose configuration is the user's. Its index
            # stays: a file that is the same at `commit` is not written again, and what was built from it stays built.
            commands[1:1] = [['cp', '-a', '--no-preserve=ownership', '--reflink=auto', '--', str(template), str(target)],
                             ['sh', '-c', 'for index in "$1/.git/index" "$1"/.git/sharedindex.*; do if [ -e "$index" ]; then '
                                          'cp -p "$index" "$2/.git/" || exit; fi; done; rm -rf "$1/.git" && mv "$2/.git" "$1/.git" '
                                          '&& rmdir "$2"', 'checkout', str(target), str(clone)]]
            commands += [['git', '-C', str(target), 'clean', '-ffdq']]
            self.workspace = target
        for command in commands:
            code, output = bounded_run(command, None, 900, env=env)
            if code:
                raise SkillError(f'the repository could not be checked out at {commit[:12]}: {output.strip()[-300:]}')
        return target

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
        try:
            shutil.rmtree(self.root, ignore_errors=True)
            if self.root.exists():
                # A command left directories there without the right to write in them.
                bounded_run(['chmod', '-R', 'u+rwX', '--', str(self.root)], None, 120)
                shutil.rmtree(self.root, ignore_errors=True)
        finally:
            self.host.untrack(self)


class AcpConversation(Conversation):
    """One session of the run's harness in an environment: it has no account in the team and none of its MCP
    servers, and answers from its prompt, its inputs and what it finds on this system."""

    def __init__(self, host: 'NativeHost', env: NativeEnv, owned: bool, record: Path, inputs: dict[str, Artifact]):
        self.host, self.env, self.owned = host, env, owned
        self.record = Path(record)
        self.record.mkdir(parents=True, exist_ok=True)
        self.rounds = 0
        self.paths = dict({key: str(env.path(f'{INPUT}/{key}')) for key in inputs}, out=str(env.path(OUTPUT)))
        self.client = AcpClient(
            host.agent_command(),
            str(env.root),
            transcript=self.record / 'acp.jsonl',
            stderr=self.record / 'acp.stderr.log',
            env=host.agent_environment(env),
        )
        self.closed = False
        with host.lock:
            host.conversations.add(self)

    def ask(self, prompt: str, timeout: float | Callable[[], float]) -> Reply:
        self.rounds += 1
        round_dir = self.record / f'round-{self.rounds}'
        round_dir.mkdir(parents=True, exist_ok=True)
        (round_dir / 'prompt.md').write_text(prompt, encoding='utf-8')
        reply = self.client.prompt(prompt, timeout)
        (round_dir / 'reply.md').write_text(reply.text or '', encoding='utf-8')
        return reply

    def collect(self) -> Artifact | None:
        out = self.env.path(OUTPUT)
        if not out.is_dir() or not any(out.iterdir()):
            return None
        return self.env.take(OUTPUT)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self.host.lock:
            self.host.conversations.discard(self)
        try:
            self.client.close()
        finally:
            if self.owned:
                self.env.close()


# What the runtime reads from a worker's socket directory, where the worker's own processes can write: never a
# link, a FIFO or a device, never more than this at a time, and never a wait.
WORKER_FILE_LIMIT = 1 << 16
EVENTS_READ_LIMIT = 4 << 20


def worker_file(path: Path) -> int | None:
    """A descriptor of the regular file at `path`, opened without following a link and without blocking,
    else None."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            return descriptor
    except OSError:
        pass
    os.close(descriptor)
    return None


def read_worker_file(path: Path, limit: int = WORKER_FILE_LIMIT) -> bytes | None:
    """A small file of a worker's directory, else None (missing, not a regular file, or larger than `limit`)."""
    descriptor = worker_file(path)
    if descriptor is None:
        return None
    try:
        data = os.read(descriptor, limit + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return data if len(data) <= limit else None


class NativeHost(Host):
    def __init__(self, config: RunConfig, config_file: Path | str | None = None):
        self.config = config
        # The launcher writes it anew when a worker is added to the team.
        self.config_file = Path(config_file) if config_file else None
        self.org = config.org
        self.repository = config.repository
        self.board_id = config.board
        self.harness = config.harness
        self.directory = Path(config.directory)
        for name in ('artifacts', 'shared', 'envs'):
            (self.directory / name).mkdir(parents=True, exist_ok=True)
        if config.services is None:
            raise SkillError("the run configuration names no services file (services): the skills cannot reach "
                             "the team's board, accounts, chat and repository")
        self.services = Services(config.services)
        self.acp_root = Path(config.acp) if config.acp else Path(config.data) / 'acp'
        self.watched: set[str] = set()
        self.lock = threading.Lock()
        self.envs: set[NativeEnv] = set()
        # The skills' own agents that are open: the run's end closes them (shutdown).
        self.conversations: set = set()
        self.artifact_number = max((int(path.name.partition('-')[0]) for path in (self.directory / 'artifacts').iterdir()
                                    if path.name.partition('-')[0].isdigit()), default=0)
        self.offsets_file = self.directory / 'events.offsets.json'
        self.offsets = read_cursors(self.offsets_file)
        if self.offsets is None:
            # Unreadable: what the workers have reported so far counts as handled, so that no hook
            # answers a second time to events of hours ago.
            self.offsets = {slot: self.reported(slot) for slot in config.workers}
        self.replay_until = dict(self.offsets)
        self.positions: dict[str, int] = {}
        self.depths: dict[str, tuple[float, int]] = {}
        self.retired_cache: dict[str, tuple[float, bool]] = {}
        self.cursors_file = self.directory / 'watch.json'
        self.cursors = read_cursors(self.cursors_file)
        # Unreadable: the board, chat and pushes so far count as seen, so that no hook answers a second time to
        # hours of history. Each of these feeds is first read to its end (pass_over), and no hook gets that.
        self.unseen_history = set(WATCH_FEEDS) if self.cursors is None else set()
        self.cursors = self.cursors or {}
        self.next_watch = 0.0
        self.usernames: dict[str, str] = {}
        self.own_chat_user: str | None = None
        # Where the launcher says that the team has finished (agensh/supervisor.py, let_go), and the last time it did.
        self.finished_file = Path(config.data) / 'control/finished.json'
        self.finished = 0

    # ---- clock & events
    def now(self) -> float:
        return time.time() - self.config.start_ms / 1000.0

    def slots(self) -> list[str]:
        return list(self.config.workers)

    def acp(self, slot: str) -> Path:
        return self.acp_root / slot

    def reported(self, slot: str) -> int:
        """How many bytes of events the worker has written so far."""
        try:
            return os.lstat(self.acp(slot) / 'events.jsonl').st_size
        except OSError:
            return 0

    def refresh_workers(self) -> None:
        try:
            self.config.workers = list(json.loads(self.config_file.read_text(encoding='utf-8'))['workers'])
        except (OSError, ValueError, KeyError, TypeError):
            pass  # the workers known so far

    def poll_events(self) -> list[dict]:
        if self.config_file is not None:
            self.refresh_workers()
        events = []
        for slot in self.config.workers:
            events += self.slot_events(slot)

        if events:
            # After a restart the events are read from their beginning again: what was handled before stays so.
            self.offsets.update((slot, max(position, self.offsets.get(slot, 0))) for slot, position in self.positions.items())
            try:
                write_cursors(self.offsets_file, self.offsets)
            except OSError:
                pass  # the events are handled all the same; a restart then treats some as new again
        return sorted(events + self.finished_events() + self.watch_events(), key=lambda record: record.get('at_ms', 0))

    def finished_events(self) -> list[dict]:
        record = read_cursors(self.finished_file) or {}
        if record.get('number', 0) <= self.finished:
            return []
        self.finished = record['number']
        return [dict(event='team.finished', number=self.finished, final=record.get('final', False),
                     at_ms=int(time.time() * 1000), at=round(self.now(), 3))]

    def answer_finished(self, number: int, hook: str, more: bool) -> None:
        with self.lock:
            record = read_cursors(self.finished_file) or {}
            if record.get('number') == number:      # else the team has gone on since, and has finished again
                write_json_atomic(self.finished_file, dict(record, answers=dict(record.get('answers') or {}, **{hook: more})))

    def reopen_workers(self) -> list[str]:
        return self.ask_launcher('no worker was brought back', reopen=True)

    def add_worker(self, kickoff: str, limit: int, once: str) -> str:
        return self.ask_launcher('no worker was brought in', recruit=dict(limit=limit, kickoff=kickoff, once=once))[0]

    def ask_launcher(self, refusal: str, **wanted) -> list[str]:
        """Asked of the launcher as `agensh add` asks it (agensh/changes.py), which answers in the request."""
        request = Path(self.config.data) / 'control/changes' / f'{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}.json'
        write_json_atomic(request, wanted)
        deadline = time.monotonic() + REOPEN_SECONDS
        while time.monotonic() < deadline:
            answer = read_cursors(request) or {}
            if 'taken' in answer or 'refused' in answer:
                request.unlink(missing_ok=True)
                if 'refused' in answer:
                    raise SkillError(f'{refusal}: {answer["refused"]}')
                return list(answer['taken'])
            time.sleep(0.2)
        request.unlink(missing_ok=True)
        raise SkillError(f'{refusal}: the launcher did not answer')

    def slot_events(self, slot: str) -> list[dict]:
        """The worker's new events, at most EVENTS_READ_LIMIT bytes of them a poll. What is not an event (a
        line that is not JSON, a time that is not a number) is passed over, and a file that is not a regular
        one gives nothing."""
        descriptor = worker_file(self.acp(slot) / 'events.jsonl')
        if descriptor is None:
            return []
        try:
            size = os.fstat(descriptor).st_size
            position = self.positions.get(slot, 0)
            if size < position:
                position = 0
            if size == position:
                return []
            data = os.pread(descriptor, min(size - position, EVENTS_READ_LIMIT), position)
        except OSError:
            return []
        finally:
            os.close(descriptor)
        end = data.rfind(b'\n') + 1
        if not end and len(data) >= EVENTS_READ_LIMIT:
            # One line longer than a poll reads is no event: it is skipped.
            self.positions[slot] = position + len(data)
            return []
        events = []
        for line in data[:end].split(b'\n')[:-1]:
            position += len(line) + 1
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or 'event' not in record:
                continue
            at_ms = record.get('at_ms', 0)
            if isinstance(at_ms, bool) or not isinstance(at_ms, (int, float)):
                continue
            try:
                at = round((at_ms - self.config.start_ms) / 1000.0, 3)
            except OverflowError:
                continue
            if not math.isfinite(at):
                continue
            record['agent'] = slot
            record['at'] = at
            if position <= self.replay_until.get(slot, 0):
                record['replay'] = True
            events.append(record)
        self.positions[slot] = position
        return events

    def watch_events(self) -> list[dict]:
        if not self.watched or time.monotonic() < self.next_watch:
            return []
        self.next_watch = time.monotonic() + self.config.watch
        events, before, now_ms = [], json.dumps(self.cursors, sort_keys=True), int(time.time() * 1000)
        looks = dict(zip(WATCH_FEEDS, (self.board_entries, self.chat_messages, self.pushes)))
        for name in WATCH_FEEDS:
            if name not in self.watched:
                continue
            try:
                if name in self.unseen_history:
                    self.pass_over(looks[name])
                    self.unseen_history.discard(name)
                else:
                    events += looks[name]()
            except SkillError as error:
                events.append(dict(event='host.error', source=name, error=str(error)))
            except Exception as error:
                # An answer in an unexpected shape is that feed's error; the events already read stand.
                events.append(dict(event='host.error', source=name, error=f'{type(error).__name__}: {error}'))
        for event in events:
            event.setdefault('at_ms', now_ms)
            event['at'] = round((event['at_ms'] - self.config.start_ms) / 1000.0, 3)
        if json.dumps(self.cursors, sort_keys=True) != before:
            try:
                write_cursors(self.cursors_file, self.cursors)
            except OSError:
                pass  # the events are handled all the same; a restart then treats some as new again
        return events

    def pass_over(self, look) -> None:
        """Read a feed to its end and make no event of what it holds: its history, when the cursors were lost.
        The board gives its entries a page at a look, so the feed is looked at until a look moves no cursor. A
        look that fails leaves the feed unseen, for the next poll."""
        for _ in range(HISTORY_LOOKS):
            before = json.dumps(self.cursors, sort_keys=True)
            look()
            if json.dumps(self.cursors, sort_keys=True) == before:
                return

    def worker_of(self, name: str | None) -> str | None:
        for slot in self.config.workers:
            if name == slot or str(name or '').startswith(slot[:25] + '-s'):
                return slot
        return None

    def board_entries(self) -> list[dict]:
        if 'board' not in self.cursors:
            # The board of a task that ran before holds that run's entries: this run's hooks answer to its own.
            self.cursors['board'] = self.newest_entry()
        cursor = int(self.cursors['board'])
        status, body = self.services.request('board', 'GET', f'/system/board/{self.board_id}/entries?after={cursor}')
        if status != 200 or not isinstance(body, dict):
            raise SkillError(f'the board did not list its new entries (HTTP {status})')
        events = []
        for entry in body.get('entries') or []:
            cursor = max(cursor, int(entry['id']))
            if entry['thread'] == BOARD_OPERATOR:
                continue
            events.append(dict(
                event='board.entry',
                agent=self.worker_of(entry['thread']),
                at_ms=int(entry['at_ms']),
                id=int(entry['id']),
                label=f'G{entry["id"]}',
                type=entry['type'],
                text=entry['content'],
                detail=entry.get('detail'),
                author=entry['thread'],
            ))
        self.cursors['board'] = cursor
        return events

    def newest_entry(self) -> int:
        """The number of the board's newest entry that was written before this run began."""
        cursor = 0
        for _ in range(HISTORY_LOOKS):
            status, body = self.services.request(
                'board', 'GET', f'/system/board/{self.board_id}/entries?after={cursor}&limit=500')
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'the board did not list its entries (HTTP {status})')
            earlier = [int(entry['id']) for entry in body.get('entries') or []
                       if int(entry['at_ms']) < self.config.start_ms]
            if not earlier:
                break
            cursor = max(earlier)
        return cursor

    def chat_user(self, user: str) -> str:
        if user not in self.usernames:
            status, body = self.services.request('mattermost', 'GET', f'/users/{user}')
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'the chat did not say who {user} is (HTTP {status})')
            self.usernames[user] = body.get('username') or user
        return self.usernames[user]

    def chat_messages(self) -> list[dict]:
        if not self.config.channel:
            return []
        if self.own_chat_user is None:
            status, body = self.services.request('mattermost', 'GET', '/users/me')
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'the chat did not say who the harness is there (HTTP {status})')
            self.own_chat_user = body['id']
        state = self.cursors.get('chat') or dict(since=0, seen=[])
        query = f'since={state["since"] - 1}' if state['since'] else 'page=0&per_page=200'
        status, body = self.services.request('mattermost', 'GET', f'/channels/{self.config.channel}/posts?{query}')
        if status != 200 or not isinstance(body, dict):
            raise SkillError(f'the chat did not list its new messages (HTTP {status})')
        since, seen, events = state['since'], set(state['seen']), []
        posts = sorted((body.get('posts') or {}).values(), key=lambda post: (post.get('create_at') or 0, post['id']))
        for post in posts:
            created = int(post.get('create_at') or 0)
            if created < state['since'] or (created == state['since'] and post['id'] in state['seen']):
                continue
            if created > since:
                since, seen = created, set()
            seen.add(post['id'])
            if post.get('delete_at') or post.get('type') or post.get('user_id') == self.own_chat_user:
                continue
            author = self.chat_user(post['user_id'])
            events.append(dict(
                event='chat.message',
                agent=self.worker_of(author),
                at_ms=created,
                id=post['id'],
                text=post.get('message') or '',
                author=author,
                reply_to=post.get('root_id') or None,
            ))
        self.cursors['chat'] = dict(since=since, seen=sorted(seen))
        return events

    def pushes(self) -> list[dict]:
        commit, before = self.head(), self.cursors.get('main')
        self.cursors['main'] = commit
        if before is None or before == commit:
            return []
        status, body = self.gitea('GET', f'/repos/{self.org}/{self.repository}/git/commits/{commit}')
        details = body.get('commit') if status == 200 and isinstance(body, dict) else None
        details = details if isinstance(details, dict) else {}
        committer = str((details.get('committer') or {}).get('name') or '')
        author = str((details.get('author') or {}).get('name') or '')
        return [dict(
            event='repo.push',
            agent=self.worker_of(committer) or self.worker_of(author),
            commit=commit,
            before=before,
            author=committer or author,
            subject=str(details.get('message') or '').split('\n', 1)[0],
        )]

    def activity(self, agent: str) -> float | None:
        try:
            return (self.acp(agent) / 'activity').stat().st_mtime - self.config.start_ms / 1000.0
        except OSError:
            return None

    def queue_depth(self, agent: str) -> int:
        cached = self.depths.get(agent)
        if cached is not None and time.monotonic() - cached[0] < 1:
            return cached[1]
        status, body = self.services.request('board', 'GET', f'/system/queue/{agent}')
        if status != 200 or not isinstance(body, dict):
            raise SkillError(f"the board did not report {agent}'s queue (HTTP {status})")
        self.depths[agent] = (time.monotonic(), int(body['pending']))
        return self.depths[agent][1]

    def is_retired(self, agent: str) -> bool:
        cached = self.retired_cache.get(agent)
        if cached is not None and time.monotonic() - cached[0] < 1:
            return cached[1]
        status, body = self.services.request('accounts', 'GET', f'/identities/{agent}')
        if status == 200 and isinstance(body, dict):
            retired = bool(body.get('retired'))
            self.retired_cache[agent] = (time.monotonic(), retired)
            return retired
        return False

    # ---- services
    def post_chat(self, text: str) -> bool:
        if not self.config.channel:
            return False
        post = dict(channel_id=self.config.channel, message=text)
        if os.environ.get('DIRECT_MESSAGES') == 'interrupt':
            # It is not the user's, whose account it comes from: no worker's turn ends for it (core/mini-router).
            post['props'] = dict(agensh_run=True)
        status, body = self.services.request('mattermost', 'POST', '/posts', post)
        if status not in (200, 201):
            raise SkillError(f'posting in the group chat failed (HTTP {status}): {str(body)[:200]}')
        return True

    def tell(self, text: str) -> None:
        from agensh.cli import tell
        from agensh.run import Run
        from agensh.util import Failure
        try:
            tell(Run(Path(self.config.data).name), text.strip('\r\n'))
        except Failure as error:
            raise SkillError(str(error)) from None

    def post_board(
        self,
        text: str,
        headline: str,
        *,
        pinned: bool = False,
        title: str | None = None,
        kind: str = 'FACT',
        skill: str | None = None,
    ) -> str | None:
        if pinned:
            note = dict(
                thread_id=BOARD_OPERATOR, type='FACT',
                content='Run phase: ' + (title or 'notice'),
                delegation_id='run-phase', detail=text,
            )
        else:
            note = dict(
                thread_id=BOARD_OPERATOR, type=kind, content=headline,
                delegation_id='skill:' + (skill or ''),
                detail=text if text.strip() != headline else None,
            )
        status, body = self.services.request('board', 'POST', f'/board/{self.board_id}/note', note)
        if status != 200 or not isinstance(body, dict) or body.get('status') != 'admitted':
            raise SkillError(f'the board did not take the note (HTTP {status}): {str(body)[:200]}')
        return body.get('label')

    def send_dm(
        self,
        recipients: list[tuple[str, str]],
        text: str,
        event_id: str,
        *,
        kind: str = 'skill',
        prompt: bool = False,
        skill: str | None = None,
    ) -> None:
        for slot, account in recipients:
            raw: dict = dict(skill=skill)
            # Without the key, the router and the board take the message as for whoever holds the slot.
            if account:
                raw['worker_account'] = account
            if prompt:
                raw['prompt'] = True
            status, body = self.services.request('board', 'POST', '/system/events', dict(
                event_id=event_id, agents=[slot], kind=kind, summary=text, raw=raw,
            ))
            if status != 200:
                raise SkillError(f'the message for {slot} was not queued (HTTP {status}): {str(body)[:200]}')

    def newest_note(self, agent: str) -> int:
        status, body = self.services.request('board', 'GET', f'/system/board/{self.board_id}/newest?thread={agent}')
        if status != 200:
            raise SkillError(f"the board did not report {agent}'s notes (HTTP {status})")
        return int(body['gist_id'])

    def interrupt(self, agent: str) -> bool:
        try:
            turn = json.loads(read_worker_file(self.acp(agent) / 'current-turn.json') or b'null')['turn_id']
        except (ValueError, KeyError, TypeError):
            return False
        if not isinstance(turn, str):
            return False
        directory = self.acp(agent)
        temporary = directory / f'.interrupt.json.{uuid.uuid4().hex[:8]}.tmp'
        try:
            temporary.write_text(json.dumps(dict(turn_id=turn)), encoding='utf-8')
            os.replace(temporary, directory / 'interrupt.json')
        except OSError as error:
            temporary.unlink(missing_ok=True)
            raise SkillError(f'{agent} could not be asked to end its turn: {error}') from None
        return True

    def terminate_worker(self, agent: str, account: str, note: str) -> bool:
        def mark(**extra) -> bool:
            status, body = self.services.request('accounts', 'POST', f'/identities/{agent}/terminate',
                                                 dict(username=account, reason=note[:500], **extra))
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'terminating {agent} failed (HTTP {status})')
            return bool(body.get('terminating'))

        if not mark():
            return False
        # The session ends as a retirement does: the board records the RETIRE and asks the worker's bridge to
        # end the generation, and the identity service then closes the slot rather than replacing the account.
        # When the board does not, the mark is taken back: the worker goes on, and its own retirement later
        # is its own.
        status, body = self.services.request('board', 'POST', f'/board/{self.board_id}/note',
                                             dict(thread_id=agent, type='RETIRE', content=note))
        if status != 200 or not isinstance(body, dict) or body.get('status') != 'admitted':
            failure = f"the board did not end {agent}'s session (HTTP {status}): {str(body)[:200]}"
            try:
                mark(cancel=True)
            except SkillError as error:
                failure += f"; and its account's mark could not be taken back ({error})"
            raise SkillError(failure)
        self.retired_cache.pop(agent, None)
        return True

    # ---- repository
    def head(self) -> str:
        status, body = self.gitea('GET', f'/repos/{self.org}/{self.repository}/branches/main')
        commit = (body.get('commit') or {}).get('id') if status == 200 and isinstance(body, dict) else None
        if not isinstance(commit, str) or not commit:
            raise SkillError(f"the repository did not say where main is (HTTP {status})")
        return commit

    def gitea(self, method: str, path: str, body=None, *, timeout: float = 30.0) -> tuple[int, object]:
        normalized = path if path.startswith('/') else f'/{path}'
        return self.services.request('gitea', method.upper(), normalized, body=body, timeout=timeout)

    def mattermost(self, method: str, path: str, body=None, *, timeout: float = 30.0) -> tuple[int, object]:
        normalized = path if path.startswith('/') else f'/{path}'
        return self.services.request('mattermost', method.upper(), normalized, body=body, timeout=timeout)

    def usage(self) -> dict | None:
        """The model proxy's usage ledger (tokens per worker, and its limit), in a run whose model calls pass one
        (a benchmark's: `usage_url` in the services file). None without one, or when it does not answer."""
        url = self.services.settings().get('usage_url')
        if not url:
            return None
        try:
            status, body, _ = self.services.http('GET', url, timeout=10)
        except Exception:
            return None
        return body if status == 200 and isinstance(body, dict) else None

    def read_board_entries(self, *, after: int | None = None, limit: int | None = None) -> list[dict]:
        """With `after`, the next entries after that id (0: from the first), oldest first, each with its
        `id` (at most `limit`, 500 by default). Without it, the board's current view, all of it or its
        newest `limit` (CLAIMs carry `_expires_at`, entries `ts` and a label, no `id`). An answer the board
        did not give raises, so that no caller takes it for an empty board."""
        if after is not None:
            limit = max(1, int(limit or 500))
            status, body = self.services.request(
                'board', 'GET', f'/system/board/{self.board_id}/entries?after={int(after)}&limit={min(500, limit)}',
            )
        else:
            status, body = self.services.request(
                'board', 'GET', f'/board/{self.board_id}/read_all?viewer={BOARD_OPERATOR}',
            )
        if status != 200 or not isinstance(body, dict):
            raise SkillError(f'the board did not list its entries (HTTP {status})')
        entries = list(body.get('entries') or [])
        return entries if after is not None or limit is None else entries[-max(1, int(limit)):]

    def request_stop(self, mode: str = 'finalize', reason: str = '', finished: bool = False) -> dict:
        if mode not in ('finalize', 'pause'):
            raise SkillError(f'stop mode must be finalize or pause, got {mode!r}')
        record = dict(
            mode=mode,
            by='skill',         # not its user: agensh/supervisor.py, stop_outcome
            finished=finished,
            reason=str(reason),
            at_ms=int(time.time() * 1000),
            elapsed_s=round(self.now(), 2),
        )
        stop_file = self.config.data / 'control' / 'stop.json'
        write_json_atomic(stop_file, record)
        return record

    # ---- artifacts & publishing
    def new_artifact(self, label: str = 'artifact') -> Artifact:
        with self.lock:
            self.artifact_number += 1
            number = self.artifact_number
        clean = ''.join(c if c.isalnum() or c in '._-' else '_' for c in str(label))[:40] or 'artifact'
        path = self.directory / 'artifacts' / f'{number:05d}-{clean}'
        path.mkdir(parents=True)
        return Artifact(path, clean)

    def publish(self, artifact: Artifact, namespace: str, name: str) -> str:
        """Put an artifact where every worker can read it; returns that directory."""
        target = self.directory / 'shared' / namespace / name
        staged = target.with_name(target.name + f'.{uuid.uuid4().hex[:8]}.tmp')
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(artifact.path, staged, symlinks=True)
        # A worker may be reading what is there, and another hook may publish the same.
        aside = staged.with_suffix('.old')
        with self.lock:
            if target.exists():
                os.replace(target, aside)
            os.replace(staged, target)
        shutil.rmtree(aside, ignore_errors=True)
        return str(target)

    # ---- environments & agents
    def track(self, env: NativeEnv) -> None:
        with self.lock:
            self.envs.add(env)

    def untrack(self, env: NativeEnv) -> None:
        with self.lock:
            self.envs.discard(env)

    def base_environment(self) -> dict[str, str]:
        """What a skill's commands and agents start from: this process's environment, without what belongs to
        a harness session the team was launched from or to a worker."""
        env = harness_config().clean_environment()
        for name in ('AGENT_CONFIG_DIR', 'AGENSH_WORKER', 'AGENSH_WORKER_TAG', 'ACP_HARNESS_SETUP', 'AGENT_HARNESS_TOOLS'):
            env.pop(name, None)
        return env

    def agent_command(self) -> list[str]:
        """The ACP agent a skill's own agent is: the adapter of the run's harness (ACP_HARNESS_COMMAND names
        another, as a JSON list)."""
        named = json.loads(os.environ.get('ACP_HARNESS_COMMAND') or 'null')
        if named:
            return [str(part) for part in named]
        if not self.harness:
            raise HostFailure('the run configuration names no harness: a skill cannot start an agent')
        return [*harness_config().OWN_PYTHON, str(ROOT / 'core/agent' / self.harness / 'acp.py')]

    def agent_environment(self, env: NativeEnv) -> dict[str, str]:
        values = env.environment()
        if self.harness:
            values['AGENT_HARNESS'] = self.harness
        return values

    def open_env(self, spec: EnvSpec, label: str | None = None, record: Path | None = None) -> NativeEnv:
        return NativeEnv(self, spec, label or spec.name, record)

    def start_agent(
        self,
        env_or_spec: Env | EnvSpec,
        *,
        inputs: dict[str, Artifact] | None = None,
        seed: Artifact | None = None,
        label: str = 'agent',
        record: Path | None = None,
    ) -> AcpConversation:
        owned = isinstance(env_or_spec, EnvSpec)
        env = self.open_env(env_or_spec, label=label, record=record) if owned else env_or_spec
        assert isinstance(env, NativeEnv)
        if not env.spec.agent:
            if owned:
                env.close()
            raise SkillError(f'environment {env.name} cannot run an agent')
        try:
            for key, artifact in (inputs or {}).items():
                env.put(artifact, f'{INPUT}/{key}')
            if seed is not None:
                env.put(seed, OUTPUT)
            return AcpConversation(self, env, owned, record or (self.directory / 'runs' / label), dict(inputs or {}))
        except BaseException:
            if owned:
                env.close()
            raise

    def shutdown(self) -> None:
        # The skills' own agents are ended first: the hook that waits for one has its answer then, and the run's end
        # does not wait for it.
        with self.lock:
            conversations = list(self.conversations)
        for conversation in conversations:
            try:
                conversation.client.shut()
            except Exception:
                pass
        with self.lock:
            envs = list(self.envs)
        for env in envs:
            try:
                env.close()
            except Exception:
                pass
