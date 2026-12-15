"""Docker-backed host for running skills against a live Agensh Compose stack.

    events      each worker's bridge appends its session, turn and tool events to
                <data>/acp/<worker>/events.jsonl and touches <data>/acp/<worker>/activity;
                board/chat/repo events are polled every few seconds only when watched
    services    board, accounts, Mattermost, and Gitea are reached via one relay inside
                secret-service (skills.infra.relay); no ports are published to the host
    containers  an environment is a container of the task's worker image; an agent's
                environment runs the harness bridge behind /opt/data/acp.sock
    network     'none' or 'model' (<project>_skills private network with egress-proxy only)
    files       artifacts live under <directory>/artifacts; published ones go to
                <directory>/shared, mounted read-only in every worker at /opt/skills
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid

from . import relay as relay_module
from .acp import AcpClient
from .run_state import write_json_atomic
from .token_usage import query_proxy_usage, token_query_timeout
from .host import (
    AGENT_UID,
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


SHARED = '/opt/skills'
ARTIFACT_BYTES = 1 << 30
# The longest a copy out of an environment may take.
TAKE_SECONDS = 1800
OUTPUT_HEAD, OUTPUT_TAIL = 20_000, 60_000
RELAY_SOURCE = Path(relay_module.__file__).read_text(encoding='utf-8')
BOARD_OPERATOR = 'harness'
MODEL_PROXY = 'egress-proxy'
LABEL = 'agensh.skill.project'
# The events the host makes of the stack's services, when a hook watches them: each has its feed, read with a
# cursor. A feed whose cursor was lost is read to its end in at most this many looks (the board's are 200 entries).
WATCH_FEEDS = ('board.entry', 'chat.message', 'repo.push')
HISTORY_LOOKS = 5000

STANDALONE = (
    'mkdir -p /opt/data/home /skills/in /skills/out '
    '&& chown {uid}:{uid} /opt/data /opt/data/home /skills/out '
    '&& exec bash /opt/agensh/entrypoint.sh standalone'
)
HARNESS_FILES = dict(
    copilot=('config.sh',),
    pi=('acp.py', 'config.py'),
    codex=('acp.py', 'config.py'),
    claude=('acp.py', 'config.py', 'skill_guard.py'),
)
# What interrupt() runs as root in a worker's container: the request for the bridge, written into the
# worker's own socket directory under an unused name and renamed into place, so that no link is followed.
INTERRUPT_SOURCE = (
    'import json, os, sys, uuid\n'
    'directory = os.open("/var/run/acp", os.O_RDONLY | os.O_DIRECTORY)\n'
    'temporary = ".interrupt.json." + uuid.uuid4().hex[:8] + ".tmp"\n'
    'descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=directory)\n'
    'with os.fdopen(descriptor, "w") as output:\n'
    '    json.dump(dict(turn_id=sys.argv[1]), output)\n'
    'os.replace(temporary, "interrupt.json", src_dir_fd=directory, dst_dir_fd=directory)\n'
)
BRIDGE_FILES = (
    'acp_bridge.py',
    'acp_watchdog.py',
    'acp_events.py',
    'acp_stdio.py',
    'acp_adapter.py',
    'archive.py',
    'worker_session.py',
    'harness_config.py',
    'check_harness.py',
    'entrypoint.sh',
)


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


def bounded_run(command: list[str], data: bytes | None, timeout: float) -> tuple[int, str]:
    """Run a command and return its status and its output (stdout and stderr) as clip_output shows it, its
    start and its end, keeping no more of the output in memory than that takes: a build that prints gigabytes
    is not held whole. A command that runs past `timeout` is killed (status 124)."""
    head_bytes, tail_bytes = OUTPUT_HEAD * 4, OUTPUT_TAIL * 4
    process = subprocess.Popen(command, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    head, tail = bytearray(), bytearray()
    skipped = 0

    def pump() -> None:
        nonlocal skipped
        for block in iter(lambda: process.stdout.read(1 << 16), b''):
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

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    if data is not None:
        threading.Thread(target=feed, daemon=True).start()
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        code = 124
    reader.join(timeout=10)
    process.stdout.close()
    if not skipped:
        return code, clip_output((head + tail).decode('utf-8', 'replace'))
    # More came than was kept: the start and the end are shown, and the count is of all that lay between them.
    start = head.decode('utf-8', 'replace')[:OUTPUT_HEAD]
    end = tail.decode('utf-8', 'replace')[-OUTPUT_TAIL:]
    hidden = len(head) + skipped + len(tail) - len(start.encode('utf-8')) - len(end.encode('utf-8'))
    return code, f'{start}\n… ({max(hidden, skipped):,} bytes not shown) …\n{end}'


class DockerTimeout(HostFailure):
    """A docker command did not finish in its time; `output` is what it had written."""

    def __init__(self, message: str, output: bytes = b''):
        super().__init__(message)
        self.output = output


class Docker:
    def __init__(self, command: list[str] | tuple[str, ...]):
        self.command = list(command)

    def run(self, *args, input=None, timeout=120, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE):
        try:
            process = subprocess.run(
                [*self.command, *args],
                input=input,
                stdout=stdout,
                stderr=stderr,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            raise DockerTimeout(f'docker {args[0]} did not finish within {timeout:g} s', error.stdout or b'') from None
        if check and process.returncode:
            detail = (process.stderr or b'').decode('utf-8', 'replace').strip()[-400:]
            raise HostFailure(f'docker {args[0]} failed (exit {process.returncode}): {detail}')
        return process

    def text(self, *args, **kwargs) -> str:
        return self.run(*args, **kwargs).stdout.decode('utf-8', 'replace').strip()


class Relay:
    """One long-lived helper inside the stack that makes HTTP requests to the team's services."""

    def __init__(self, command, env=None):
        self.command = command
        self.env = env
        self.process = None
        self.lock = threading.Lock()
        self.number = 0

    def start(self):
        self.process = subprocess.Popen(
            self.command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=self.env,
        )
        line = self.process.stdout.readline()
        if not line or not json.loads(line).get('ready'):
            self.stop()
            raise SkillError("the relay to the team's services did not start")

    def stop(self):
        process, self.process = self.process, None
        if process is not None:
            try:
                process.stdin.close()
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait()
            process.stdout.close()

    def request(self, service, method, path, body=None, timeout=30):
        """Returns (status, body). One retry with a new relay if the old one is gone."""
        with self.lock:
            for attempt in (1, 2):
                try:
                    if self.process is None or self.process.poll() is not None:
                        self.stop()
                        self.start()
                    self.number += 1
                    self.process.stdin.write(json.dumps(dict(
                        id=self.number, service=service, method=method, path=path, body=body, timeout=timeout,
                    )) + '\n')
                    self.process.stdin.flush()
                    line = self.process.stdout.readline()
                    if not line:
                        raise OSError('the relay ended')
                    reply = json.loads(line)
                    return reply['status'], reply.get('body')
                except (OSError, ValueError, SkillError) as error:
                    self.stop()
                    if attempt == 2:
                        raise SkillError(f"cannot reach the team's {service}: {error}") from None
        raise AssertionError('unreachable')


def extract(stream, directory: Path) -> None:
    """Unpack a tar of an agent's files safely: no paths outside directory, no external links."""
    with tarfile.open(fileobj=stream) as archive:
        for member in archive:
            try:
                archive.extract(member, directory, filter='data')
            except tarfile.FilterError:
                continue
    for path in [directory, *directory.rglob('*')]:
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o100 else 0o644)


class DockerEnv(Env):
    def __init__(self, host: 'DockerHost', spec: EnvSpec, label: str, record: Path | None):
        self.host, self.spec, self.name, self.record = host, spec, spec.name, record
        self.container = f'{host.config.project}-skill-{label}-{uuid.uuid4().hex[:8]}'
        self.closed = False
        self.lock = threading.Lock()
        docker, config = host.docker, host.config
        if spec.network not in ('none', 'model'):
            raise SkillError(f'environment {spec.name}: network must be none or model, not {spec.network!r}')
        if not spec.image:
            raise SkillError(f'environment {spec.name} has no image: set agent.image in run.json')
        args = [
            'run', '-d', '--init', '--name', self.container,
            '--label', f'{LABEL}={config.project}',
            '--label', 'com.docker.compose.project=' + config.project,
            '-w', spec.workdir,
            '--network', host.model_network() if spec.network == 'model' else 'none',
        ]
        if config.cgroup_parent:
            args += ['--cgroup-parent', config.cgroup_parent]
        if spec.cpus:
            args += ['--cpus', str(spec.cpus)]
        if spec.memory:
            args += ['--memory', str(spec.memory), '--memory-swap', str(spec.memory)]
        if spec.pids:
            args += ['--pids-limit', str(spec.pids)]
        for key, value in spec.environment.items():
            args += ['-e', f'{key}={value}']
        for source, target, mode in spec.mounts:
            args += ['-v', f'{source}:{target}:{mode}']
        if spec.agent:
            entry = spec.entrypoint or ['bash', '-c', STANDALONE.format(uid=AGENT_UID)]
            args += ['--entrypoint', entry[0], spec.image, *entry[1:]]
        else:
            args += ['--entrypoint', 'sh', spec.image, '-c', 'while :; do sleep 3600; done']
        docker.run(*args, timeout=300)
        host.track(self)
        try:
            if spec.agent:
                self.wait_for_bridge()
            else:
                self.run(f'mkdir -p /tmp/home {spec.workdir} && chown {spec.user} /tmp/home {spec.workdir}', user='root')
            if spec.setup is not None:
                spec.setup(self)
        except BaseException:
            self.close()
            raise

    def wait_for_bridge(self, seconds: float = 180) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.host.docker.run(
                'exec', self.container, 'test', '-S', '/opt/data/acp.sock', check=False, timeout=30,
            ).returncode == 0:
                return
            state = self.host.docker.text('inspect', '-f', '{{.State.Status}}', self.container, check=False)
            if state not in ('running', 'created'):
                logs = self.host.docker.run('logs', '--tail', '30', self.container, check=False)
                raise HostFailure(
                    "the agent's container ended at startup: "
                    + (logs.stdout + logs.stderr).decode('utf-8', 'replace')[-600:]
                )
            time.sleep(0.5)
        raise HostFailure(f"the agent's harness in environment {self.name} was not ready within {seconds} s")

    def user(self, user: str) -> str:
        return '0:0' if user == 'root' else self.spec.user

    def home(self) -> str:
        return self.spec.environment.get('HOME', '/tmp/home')

    def run(self, command: str, timeout: float = 600, user: str = 'agent', input: str | None = None) -> dict:
        if self.closed:
            raise SkillError(f'environment {self.name} is closed')
        command = str(command)
        timeout = float(timeout)
        data = None if input is None else str(input).encode('utf-8')
        started = time.monotonic()
        code, output = bounded_run(
            [*self.host.docker.command, 'exec', '-i', '-u', self.user(user), '-w', self.spec.workdir,
             '-e', 'HOME=' + self.home(), self.container, 'timeout', '-k', '10', str(max(1, int(timeout))),
             'sh', '-c', command],
            data, timeout + 60)
        seconds = round(time.monotonic() - started, 1)
        return dict(
            code=code,
            out=output,
            timed_out=code in (124, 137) and seconds >= timeout - 1,
            seconds=seconds,
        )

    def put(self, source: Artifact | str | bytes, path: str) -> None:
        path = str(path)
        if isinstance(source, Artifact):
            self.put_directory(source.path, path)
        elif isinstance(source, bytes):
            self.pipe(source, 'mkdir -p "$(dirname "$1")" && cat > "$1" && chmod a+r "$1"', path)
        else:
            self.pipe(str(source).encode('utf-8'),
                      'mkdir -p "$(dirname "$1")" && cat > "$1" && chmod a+r "$1"', path)

    def put_directory(self, directory: Path | str, path: str) -> None:
        with tempfile.TemporaryFile() as stream:
            with tarfile.open(fileobj=stream, mode='w') as archive:
                archive.add(directory, arcname='.')
            stream.seek(0)
            process = subprocess.run(
                [*self.host.docker.command, 'exec', '-i', '-u', '0:0', self.container, 'sh', '-c',
                 'mkdir -p "$1" && tar -C "$1" --no-same-owner -xf - && chmod -R a+rX "$1"', 'sh', path],
                stdin=stream, capture_output=True, timeout=600,
            )
        if process.returncode:
            raise HostFailure(
                f'copying files into {self.name}:{path} failed: '
                + process.stderr.decode('utf-8', 'replace')[-300:]
            )

    def pipe(self, data: bytes, script: str, *args: str) -> None:
        self.host.docker.run(
            'exec', '-i', '-u', '0:0', self.container, 'sh', '-c', script, 'sh', *args,
            input=data, timeout=600,
        )

    def take(self, path: str) -> Artifact:
        path = str(path)
        artifact = self.host.new_artifact(Path(path).name or self.name)
        # tar's status 1 is "a file changed as we read it": something an agent left running still
        # writes there. What was read is taken; only a real failure (2) loses the artifact.
        script = (
            'if [ -d "$1" ]; then tar -C "$1" -cf - . || [ $? -eq 1 ]; '
            'elif [ -f "$1" ]; then tar -C "$(dirname "$1")" -cf - "$(basename "$1")" || [ $? -eq 1 ]; '
            'else exit 44; fi'
        )
        with tempfile.TemporaryFile() as stream:
            process = subprocess.Popen(
                [*self.host.docker.command, 'exec', '-u', '0:0', self.container, 'sh', '-c', script, 'sh', path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            # tar's warnings are read as they come (the tail kept), or a full pipe would stop the archive.
            errors = bytearray()

            def warnings() -> None:
                for block in iter(lambda: process.stderr.read(1 << 14), b''):
                    errors.extend(block)
                    del errors[:-4096]

            reader = threading.Thread(target=warnings, daemon=True)
            reader.start()
            # A copy that stalls (a container that stopped answering) is given up on.
            timer = threading.Timer(TAKE_SECONDS, process.kill)
            timer.start()
            try:
                size = 0
                for block in iter(lambda: process.stdout.read(1 << 20), b''):
                    size += len(block)
                    if size > ARTIFACT_BYTES:
                        process.kill()
                        raise SkillError(f'{self.name}:{path} holds more than {ARTIFACT_BYTES >> 20} MiB')
                    stream.write(block)
                process.wait()
            finally:
                timer.cancel()
            reader.join(timeout=10)
            problem = errors.decode('utf-8', 'replace')[-300:]
            process.stdout.close()
            process.stderr.close()
            if process.returncode == -9 and size <= ARTIFACT_BYTES:
                raise SkillError(f'reading {self.name}:{path} took more than {TAKE_SECONDS // 60} minutes')
            if process.wait() == 44:
                raise SkillError(f'{path} does not exist in environment {self.name}')
            if process.returncode:
                raise SkillError(f'reading {self.name}:{path} failed: {problem}')
            stream.seek(0)
            extract(stream, artifact.path)
        return artifact

    def read(self, path: str, limit: int = 1_000_000) -> str:
        process = self.host.docker.run(
            'exec', '-u', '0:0', self.container, 'head', '-c', str(int(limit)), str(path),
            check=False, timeout=120,
        )
        if process.returncode:
            raise SkillError(f'{path} is not a readable file in environment {self.name}')
        return process.stdout.decode('utf-8', 'replace')

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
        docker = self.host.docker
        try:
            if self.spec.agent:
                docker.run('stop', '-t', '60', self.container, check=False, timeout=120)
                if self.record is not None:
                    self.save_trajectory()
        finally:
            docker.run('rm', '-f', '-v', self.container, check=False, timeout=120)
            self.host.untrack(self)

    def save_trajectory(self) -> None:
        target = Path(self.record) / 'trajectory.tar'
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('wb') as stream:
            process = subprocess.run(
                [*self.host.docker.command, 'cp', f'{self.container}:/opt/data/shutdown', '-'],
                stdout=stream, stderr=subprocess.DEVNULL, timeout=600,
            )
        if process.returncode:
            target.unlink(missing_ok=True)


class AcpConversation(Conversation):
    def __init__(self, host: 'DockerHost', env: DockerEnv, owned: bool, record: Path):
        self.host, self.env, self.owned = host, env, owned
        self.record = Path(record)
        self.record.mkdir(parents=True, exist_ok=True)
        self.rounds = 0
        self.client = AcpClient(
            # -s: this Python is the container's root, and loads nothing from a home the agent can write.
            [*host.docker.command, 'exec', '-i', env.container, 'python3', '-s', '/opt/agensh/acp_stdio.py'],
            env.spec.workdir,
            transcript=self.record / 'acp.jsonl',
            stderr=self.record / 'acp.stderr.log',
        )
        self.closed = False

    def ask(self, prompt: str, timeout: float) -> Reply:
        self.rounds += 1
        round_dir = self.record / f'round-{self.rounds}'
        round_dir.mkdir(parents=True, exist_ok=True)
        (round_dir / 'prompt.md').write_text(prompt, encoding='utf-8')
        reply = self.client.prompt(prompt, timeout)
        (round_dir / 'reply.md').write_text(reply.text or '', encoding='utf-8')
        return reply

    def collect(self) -> Artifact | None:
        listing = self.env.run(f'find {OUTPUT} -mindepth 1 -print -quit', user='root', timeout=120)
        if listing['code'] or not listing['out'].strip():
            return None
        return self.env.take(OUTPUT)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.client.close()
        finally:
            if self.owned:
                self.env.close()



# What the runtime reads from a worker's socket directory, which is the worker's: never a link, a FIFO or a
# device, never more than this at a time, and never a wait.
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

class DockerHost(Host):
    def __init__(self, config: RunConfig):
        self.config = config
        self.seconds = config.seconds
        self.org = config.org
        self.repository = config.repository
        self.board_id = config.board
        self.options = dict(config.options or {})
        self.docker = Docker(config.docker)
        self.directory = Path(config.directory)
        for name in ('artifacts', 'shared'):
            (self.directory / name).mkdir(parents=True, exist_ok=True)
        # Workers read what is published here as another user, whatever this process's umask is.
        (self.directory / 'shared').chmod(0o755)

        agent = dict(config.agent or {})
        self.image = agent.get('image')
        self.agent_environment = dict(agent.get('environment') or {})
        self.agent_cpus = agent.get('cpus', 4)
        self.agent_memory = agent.get('memory', '8g')

        self.relay = Relay(
            lambda: [*self.docker.command, 'exec', '-i', self.service('secret-service'),
                     'python3', '-u', '-c', RELAY_SOURCE]
        )
        self.watched: set[str] = set()
        self.lock = threading.Lock()
        self.network_lock = threading.Lock()
        self.network_used = False
        self.containers: dict[str, str] = {}
        self.envs: set[DockerEnv] = set()
        self.artifact_number = len(list((self.directory / 'artifacts').iterdir()))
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

    # ---- environment building blocks for @config.env recipes
    def bridge_mounts(self, harness: str) -> list[tuple[str, str, str]]:
        """Mount the checkout's bridge, config, and harness adapter over the image's copy."""
        mounts: list[tuple[Path, str, str]] = [
            (ROOT / 'core/agent' / name, '/opt/agensh/' + name, 'ro') for name in BRIDGE_FILES
        ]
        mounts.append((ROOT / 'core/agent/config/harness.json', '/opt/agensh/config/harness.json', 'ro'))
        mounts.append((ROOT / 'core/common/run_control.py', '/opt/agensh/run_control.py', 'ro'))
        mounts += [
            (ROOT / 'core/agent' / harness / name, f'/opt/agensh/{harness}/{name}', 'ro')
            for name in HARNESS_FILES.get(harness, ())
        ]
        return [(str(source), target, mode) for source, target, mode in mounts if source.exists()]

    def shell_env(self, name: str, **changes) -> EnvSpec:
        """Build an EnvSpec for an offline container of the task's worker image."""
        defaults = dict(image=self.image, cpus=4, memory='8g', pids=4096, network='none', workdir='/workspace')
        defaults.update(changes)
        return EnvSpec(name=name, **defaults)

    def agentic_env(self, name: str, workdir: str = '/workspace', **changes) -> EnvSpec:
        """Build an EnvSpec for an autonomous agent container on the isolated model proxy network."""
        harness = self.agent_environment.get('AGENT_HARNESS', 'copilot')
        environment = dict(
            self.agent_environment,
            AGENT_HOME='/opt/data',
            HOME='/opt/data/home',
            ACP_CHILD_UID=str(AGENT_UID),
            ACP_CHILD_GID=str(AGENT_UID),
            AGENT_WORKSPACE=workdir,
        )
        environment.update(changes.pop('environment', {}))
        mounts = self.bridge_mounts(harness) + list(changes.pop('mounts', []))
        entrypoint = changes.pop('entrypoint', ['bash', '-c', STANDALONE.format(uid=AGENT_UID)])
        defaults = dict(
            image=self.image,
            agent=True,
            network='model',
            workdir=workdir,
            mounts=mounts,
            environment=environment,
            entrypoint=entrypoint,
            cpus=self.agent_cpus,
            memory=self.agent_memory,
            pids=None,
        )
        defaults.update(changes)
        return EnvSpec(name=name, **defaults)

    # ---- clock & events
    def now(self) -> float:
        return time.time() - self.config.start_ms / 1000.0

    def slots(self) -> list[str]:
        return list(self.config.workers)

    def acp(self, slot: str) -> Path:
        return self.config.data / 'acp' / slot

    def reported(self, slot: str) -> int:
        """How many bytes of events the worker has written so far."""
        try:
            return os.lstat(self.acp(slot) / 'events.jsonl').st_size
        except OSError:
            return 0

    def poll_events(self) -> list[dict]:
        events = []
        for slot in self.config.workers:
            events += self.slot_events(slot)

        if events:
            self.offsets = dict(self.positions)
            try:
                write_cursors(self.offsets_file, self.offsets)
            except OSError:
                pass  # the events are handled all the same; a restart then treats some as new again
        return sorted(events + self.watch_events(), key=lambda record: record.get('at_ms', 0))

    def slot_events(self, slot: str) -> list[dict]:
        """The worker's new events, at most EVENTS_READ_LIMIT bytes of them a poll. Its file is its own: what
        is not an event (a line that is not JSON, a time that is not a number) is passed over, and a file that
        is not a regular one gives nothing."""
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
        cursor = int(self.cursors.get('board', 0))
        status, body = self.relay.request('board', 'GET', f'/system/board/{self.board_id}/entries?after={cursor}')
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

    def chat_user(self, user: str) -> str:
        if user not in self.usernames:
            status, body = self.relay.request('mattermost', 'GET', f'/users/{user}')
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'the chat did not say who {user} is (HTTP {status})')
            self.usernames[user] = body.get('username') or user
        return self.usernames[user]

    def chat_messages(self) -> list[dict]:
        if not self.config.channel:
            return []
        if self.own_chat_user is None:
            status, body = self.relay.request('mattermost', 'GET', '/users/me')
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'the chat did not say who the harness is there (HTTP {status})')
            self.own_chat_user = body['id']
        state = self.cursors.get('chat') or dict(since=0, seen=[])
        query = f'since={state["since"] - 1}' if state['since'] else 'page=0&per_page=200'
        status, body = self.relay.request('mattermost', 'GET', f'/channels/{self.config.channel}/posts?{query}')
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
        line = self.git('log', '-1', '--format=%cn%x00%an%x00%s', commit).stdout.decode('utf-8', 'replace')
        committer, author, subject = (line.rstrip('\n').split('\x00') + ['', '', ''])[:3]
        return [dict(
            event='repo.push',
            agent=self.worker_of(committer) or self.worker_of(author),
            commit=commit,
            before=before,
            author=committer or author,
            subject=subject,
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
        status, body = self.relay.request('board', 'GET', f'/system/queue/{agent}')
        if status != 200 or not isinstance(body, dict):
            raise SkillError(f"the board did not report {agent}'s queue (HTTP {status})")
        self.depths[agent] = (time.monotonic(), int(body['pending']))
        return self.depths[agent][1]

    def is_retired(self, agent: str) -> bool:
        cached = self.retired_cache.get(agent)
        if cached is not None and time.monotonic() - cached[0] < 1:
            return cached[1]
        status, body = self.relay.request('accounts', 'GET', f'/identities/{agent}')
        if status == 200 and isinstance(body, dict):
            retired = bool(body.get('retired'))
            self.retired_cache[agent] = (time.monotonic(), retired)
            return retired
        return False

    # ---- services
    def service(self, name: str) -> str:
        cached = self.containers.get(name)
        if cached and self.docker.run(
            'inspect', '-f', '{{.State.Running}}', cached, check=False, timeout=30,
        ).stdout.strip() == b'true':
            return cached
        ids = self.docker.text(
            'ps', '-q',
            '--filter', 'label=com.docker.compose.project=' + self.config.project,
            '--filter', 'label=com.docker.compose.service=' + name,
        ).split()
        if len(ids) != 1:
            raise SkillError(f'expected one running {name} in {self.config.project}, found {len(ids)}')
        self.containers[name] = ids[0]
        return ids[0]

    def post_chat(self, text: str) -> bool:
        if not self.config.channel:
            return False
        status, body = self.relay.request(
            'mattermost', 'POST', '/posts', dict(channel_id=self.config.channel, message=text),
        )
        if status not in (200, 201):
            raise SkillError(f'posting in the group chat failed (HTTP {status}): {str(body)[:200]}')
        return True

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
        status, body = self.relay.request('board', 'POST', f'/board/{self.board_id}/note', note)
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
            # Left out rather than null when the account is not known: the router and the board
            # read a missing key as "for whoever holds the slot".
            if account:
                raw['worker_account'] = account
            if prompt:
                raw['prompt'] = True
            status, body = self.relay.request('board', 'POST', '/system/events', dict(
                event_id=event_id, agents=[slot], kind=kind, summary=text, raw=raw,
            ))
            if status != 200:
                raise SkillError(f'the message for {slot} was not queued (HTTP {status}): {str(body)[:200]}')

    def newest_note(self, agent: str) -> int:
        status, body = self.relay.request('board', 'GET', f'/system/board/{self.board_id}/newest?thread={agent}')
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
        container = self.service('agent-' + agent.removeprefix(self.org + '-'))
        # As root in the worker's container, where the directory is the worker's: Python imports nothing
        # from the worker's reach (-I, and not its working directory), and the script follows no link.
        self.docker.run('exec', '-u', '0:0', '-w', '/', container, 'python3', '-I', '-c', INTERRUPT_SOURCE, turn,
                        timeout=60)
        return True

    def terminate_worker(self, agent: str, account: str, note: str) -> bool:
        def mark(**extra) -> bool:
            status, body = self.relay.request('accounts', 'POST', f'/identities/{agent}/terminate',
                                              dict(username=account, reason=note[:500], **extra))
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'terminating {agent} failed (HTTP {status})')
            return bool(body.get('terminating'))

        if not mark():
            return False
        # The session ends as a retirement does: the board records the RETIRE and asks the worker's bridge to
        # end the generation, and the identity service then closes the slot rather than replacing the account.
        # When the board does not, the mark is taken back: the worker goes on, and its own retirement later
        # brings a replacement as usual.
        status, body = self.relay.request('board', 'POST', f'/board/{self.board_id}/note',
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

    def reopen_workers(self) -> list[str]:
        reopened = []
        for slot in self.config.workers:
            status, body = self.relay.request('accounts', 'POST', f'/identities/{slot}/reopen')
            if status == 404:
                continue
            if status != 200 or not isinstance(body, dict):
                raise SkillError(f'reopening {slot} failed (HTTP {status})')
            if body.get('reopened'):
                self.retired_cache.pop(slot, None)
                reopened.append(slot)
        return reopened

    # ---- repository
    def git(self, *args, stdout=subprocess.PIPE, timeout: float = 600):
        path = f'/data/git/repositories/{self.org.lower()}/{self.repository.lower()}.git'
        return self.docker.run(
            'exec', '-u', 'git', self.service('gitea'), 'git', '--git-dir=' + path, *args,
            stdout=stdout, timeout=timeout,
        )

    def head(self) -> str:
        return self.git('rev-parse', '--verify', 'refs/heads/main').stdout.decode().strip()

    def gitea(self, method: str, path: str, body=None, *, timeout: float = 30.0) -> tuple[int, object]:
        normalized = path if path.startswith('/') else f'/{path}'
        return self.relay.request('gitea', method.upper(), normalized, body=body, timeout=timeout)

    def mattermost(self, method: str, path: str, body=None, *, timeout: float = 30.0) -> tuple[int, object]:
        normalized = path if path.startswith('/') else f'/{path}'
        return self.relay.request('mattermost', method.upper(), normalized, body=body, timeout=timeout)

    def usage(self) -> dict | None:
        service = (self.config.agent or {}).get('proxy') or MODEL_PROXY
        return query_proxy_usage(
            self.docker.command,
            self.config.project,
            service=service,
            timeout=token_query_timeout(),
        )

    def read_board_entries(self, *, after: int = 0, limit: int | None = None) -> list[dict]:
        """With `after`, the next entries after that id, oldest first (at most `limit`, 500 by default).
        Without it, the board's current view, all of it or its newest `limit` (CLAIMs carry `_expires_at`,
        entries `ts`). An answer the board did not give raises, so that no caller takes it for an empty
        board."""
        if after > 0:
            limit = max(1, int(limit or 500))
            status, body = self.relay.request(
                'board', 'GET', f'/system/board/{self.board_id}/entries?after={int(after)}&limit={min(500, limit)}',
            )
        else:
            status, body = self.relay.request(
                'board', 'GET', f'/board/{self.board_id}/read_all?viewer={BOARD_OPERATOR}',
            )
        if status != 200 or not isinstance(body, dict):
            raise SkillError(f'the board did not list its entries (HTTP {status})')
        entries = list(body.get('entries') or [])
        return entries if after > 0 or limit is None else entries[-max(1, int(limit)):]

    def request_stop(self, mode: str = 'finalize', reason: str = '') -> dict:
        if mode not in ('finalize', 'pause'):
            raise SkillError(f'stop mode must be finalize or pause, got {mode!r}')
        record = dict(
            mode=mode,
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
        target = self.directory / 'shared' / namespace / name
        staged = target.with_name(target.name + f'.{uuid.uuid4().hex[:8]}.tmp')
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.parent.chmod(0o755)
        shutil.copytree(artifact.path, staged, symlinks=True)
        for path in [staged, *staged.rglob('*')]:
            if not path.is_symlink():
                path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o100 else 0o644)
        if target.exists():
            shutil.rmtree(target)
        os.replace(staged, target)
        return f'{SHARED}/{namespace}/{name}'

    # ---- environments & agents
    def track(self, env: DockerEnv) -> None:
        with self.lock:
            self.envs.add(env)

    def untrack(self, env: DockerEnv) -> None:
        with self.lock:
            self.envs.discard(env)

    def open_env(self, spec: EnvSpec, label: str | None = None, record: Path | None = None) -> DockerEnv:
        return DockerEnv(self, spec, label or spec.name, record)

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
        assert isinstance(env, DockerEnv)
        if not env.spec.agent:
            if owned:
                env.close()
            raise SkillError(f'environment {env.name} cannot run an agent')
        try:
            env.run(f'mkdir -p {INPUT} {OUTPUT} && chown {AGENT_UID}:{AGENT_UID} {OUTPUT}', user='root')
            for path, artifact in (inputs or {}).items():
                env.put_directory(artifact.path, path)
            if seed is not None:
                env.put_directory(seed.path, OUTPUT)
                env.run(f'chown -R {AGENT_UID}:{AGENT_UID} {OUTPUT}', user='root')
            return AcpConversation(self, env, owned, record or (self.directory / 'runs' / label))
        except BaseException:
            if owned:
                env.close()
            raise

    def model_network(self) -> str:
        name = network_name(self.config.project)
        agent = self.config.agent or {}
        proxy = agent.get('proxy') or MODEL_PROXY
        with self.network_lock:
            try:
                container = self.service(proxy)
            except SkillError as error:
                raise HostFailure(f"an agent needs the stack's model proxy: {error}") from None
            if self.docker.run('network', 'inspect', name, check=False, timeout=60).returncode:
                # No address of the host's on it: an internal network's bridge address reaches the host's services.
                args = ['network', 'create', '--internal', '--opt', 'com.docker.network.bridge.inhibit_ipv4=true',
                        '--label', f'{LABEL}={self.config.project}']
                if agent.get('subnet'):
                    args += ['--subnet', str(agent['subnet'])]
                made = self.docker.run(*args, name, check=False, timeout=120)
                if made.returncode and self.docker.run('network', 'inspect', name, check=False, timeout=60).returncode:
                    raise HostFailure(
                        "the agents' network could not be made: "
                        + made.stderr.decode('utf-8', 'replace').strip()[-300:]
                    )
                subnet = self.docker.text('network', 'inspect', '-f', '{{range .IPAM.Config}}{{.Subnet}}{{end}}', name)
                (self.directory / 'network.json').write_text(json.dumps(dict(name=name, subnet=subnet)) + '\n')
            self.network_used = True
            joined = json.loads(self.docker.text('inspect', '-f', '{{json .NetworkSettings.Networks}}', container))
            if name not in joined:
                self.docker.run('network', 'connect', '--alias', proxy, name, container, timeout=120)
        return name

    def shutdown(self) -> None:
        with self.lock:
            envs = list(self.envs)
        for env in envs:
            try:
                env.close()
            except Exception:
                pass
        if self.network_used:
            try:
                with self.network_lock:
                    remove_network(self.docker, self.config)
            except (SkillError, OSError, ValueError):
                pass
        self.relay.stop()


def network_name(project: str) -> str:
    return f'{project}_skills'


def remove_network(docker: Docker, config: RunConfig) -> str:
    name = network_name(config.project)
    found = docker.run('network', 'inspect', '-f', '{{json .Containers}}', name, check=False, timeout=60)
    if found.returncode:
        return 'absent'
    members = json.loads(found.stdout or b'null') or {}
    proxies = set(docker.text(
        'ps', '-aq', '--no-trunc',
        '--filter', 'label=com.docker.compose.project=' + config.project,
        '--filter', 'label=com.docker.compose.service=' + ((config.agent or {}).get('proxy') or MODEL_PROXY),
    ).split())
    if set(members) - proxies:
        return 'kept'
    for container in members:
        docker.run('network', 'disconnect', '-f', name, container, check=False, timeout=120)
    return 'removed' if docker.run('network', 'rm', name, check=False, timeout=120).returncode == 0 else 'kept'


def clean(config: RunConfig) -> dict:
    docker = Docker(config.docker)
    left = docker.text('ps', '-aq', '--filter', f'label={LABEL}={config.project}').split()
    if left:
        docker.run('rm', '-f', '-v', *left, check=False, timeout=600)
    return dict(containers=len(left), network=remove_network(docker, config))
