"""What every part of the launcher uses: files written whole, requests to the team's services, processes
started and stopped with all they started."""

from __future__ import annotations

import datetime
import hashlib
from http.client import HTTPException
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request


class Failure(Exception):
    """Something the launcher could not do. Its message is for the user: what failed, and what to do about it."""


LOOPBACK = ('127.0.0.1', 'localhost', '::1')
# The hosts that are this one: the loopback names, and the address the skill's own Gitea was given when it
# listens on another of this host's (gitea.py names it here).
LOCAL_HOSTS = set(LOOPBACK)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an answer and is not followed: a request that makes something would arrive as a question
    (GET), and the token in it would go to an address nobody gave it to."""

    def redirect_request(self, *_arguments):
        return None


# A request to this host goes direct, whatever proxy the user's environment names.
LOCAL = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
ELSEWHERE = urllib.request.build_opener(NoRedirect)
# The oldest Git a team works with: its workers' identity and credentials are given to Git in a configuration
# file of their own (GIT_CONFIG_GLOBAL, Git 2.32), the launcher's token in its environment (GIT_CONFIG_COUNT, 2.31).
GIT_NEEDED = (2, 32)
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
# Every process of a run carries the run's name in its environment under this variable: what a supervisor
# that was killed left running is found by it.
RUN_TAG = 'AGENSH_RUN_ID'
# How the skill starts a Python program of its own: without the user's PYTHONPATH, which may name packages of
# another Python. The variable stays in the environment, for the workers' harness and the commands it runs. Its
# files are UTF-8, whatever the user's locale is.
OWN_PYTHON = (sys.executable, '-E', '-X', 'utf8')


def load_module(name: str, path: Path):
    """A module of the workers' side (core/), which is no package."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def now_ms() -> int:
    return int(time.time() * 1000)


def stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def log(message: str, stream=None) -> None:
    stream = stream or sys.stderr
    try:
        stream.write(f'{stamp()} [agensh] {message}\n')
        stream.flush()
    except OSError:
        pass        # a log on a full disk ends nothing


# ---- files

def write_text(path: Path | str, text: str, mode: int = 0o600) -> None:
    """Write a file whole: under an unused name, then renamed into place, so that no reader sees half of it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            output.write(text)
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def write_json(path: Path | str, value: Any, mode: int = 0o600) -> None:
    write_text(path, json.dumps(value, indent=2) + '\n', mode)


def read_json(path: Path | str, default: Any = None) -> Any:
    """What a JSON file holds; `default` when there is none or it cannot be read."""
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def private_dir(path: Path | str) -> Path:
    """A directory only this user can enter (it holds credentials). One that is there already must be this
    user's own: in a directory everybody writes in (/tmp), another user may have made it first."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    found = path.lstat()
    if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.geteuid():
        raise Failure(f'{path} is not a directory of this user\'s own: remove it, or name another place')
    path.chmod(0o700)
    return path


def read_worker_json(path: Path | str, limit: int = 1 << 16) -> Any:
    """What a small JSON file in a worker's directory holds, else None. A worker's own processes can write
    there: the file is read without following a link and without waiting (a FIFO), and only when it is a
    regular file of at most `limit` bytes."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = os.read(descriptor, limit + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if len(data) > limit:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


def read_worker_lines(path: Path | str, last: int | None = None) -> list[Any]:
    """What the lines of a JSON-lines file in a worker's directory hold, read as `read_worker_json` reads: all of
    them, or those that are whole in its `last` bytes. None where there is no such file; a line that is no JSON is
    left out."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []
    with os.fdopen(descriptor, 'rb') as stream:
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode):
            return []
        begins = max(0, found.st_size - last) if last is not None else 0
        stream.seek(begins)
        lines = stream.read(found.st_size - begins).split(b'\n')
    values = []
    for line in lines[1:] if begins else lines:
        try:
            values.append(json.loads(line))
        except ValueError:
            pass
    return values


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def tail(path: Path | str, limit: int = 4000) -> str:
    """The end of a log, for a message that says why something did not start."""
    try:
        with open(path, 'rb') as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - limit))
            return stream.read().decode('utf-8', 'replace').strip()
    except OSError:
        return ''


# ---- names

def new_password() -> str:
    """A password for an account, also on a server that asks for every kind of character in one."""
    return secrets.token_hex(16) + '-Aa1'


# ---- the network

def is_local(url: str) -> bool:
    return urllib.parse.urlsplit(url).hostname in LOCAL_HOSTS


def free_port(host: str = '127.0.0.1') -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http(method: str, url: str, body: Any = None, headers: dict | None = None, timeout: float = 30):
    """One request: (status, the answer, its headers). The answer is the parsed JSON when it is JSON, else its
    text; status 0, with the reason as the answer, when the service could not be reached."""
    data = None
    sent = dict(headers or {})
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        sent.setdefault('Content-Type', 'application/json')
    request = urllib.request.Request(url, data, sent, method=method)
    try:
        with (LOCAL if is_local(url) else ELSEWHERE).open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            status, answered = response.status, response.headers
    except urllib.error.HTTPError as error:
        status, answered = error.code, error.headers
        try:
            raw = error.read(MAX_RESPONSE_BYTES)
        except (OSError, HTTPException):
            raw = b''       # the connection was lost behind the status, which says enough
    except (OSError, ValueError, HTTPException) as error:
        return 0, f'{type(error).__name__}: {error}', {}
    if len(raw) > MAX_RESPONSE_BYTES:
        return 0, 'the answer is larger than 64 MiB', {}
    text = raw.decode('utf-8', 'replace')
    try:
        return status, (json.loads(text) if text.strip() else None), answered
    except ValueError:
        return status, text, answered


def redirected_to(url: str, path: str, status: int, answered: Any) -> str | None:
    """The address that the server at `url` sent a request for `path` on to, as `url` would be written; None
    when its answer was no redirect."""
    if status not in (301, 302, 303, 307, 308) or not answered.get('Location'):
        return None
    return urllib.parse.urljoin(url + path, answered['Location']).removesuffix(path).rstrip('/')


def wait_until(check: Callable[[], Any], timeout: float, interval: float = 0.25, what: str = 'the service',
               alive: Callable[[], bool] | None = None, detail: Callable[[], str] | None = None) -> Any:
    """What `check` gives once it gives something; a Failure when it does not within `timeout`, or when
    `alive` says that what is waited for has stopped (`detail` then says why)."""
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if alive is not None and not alive():
            raise Failure(f'{what} stopped while starting' + (f':\n{detail()}' if detail else ''))
        if time.monotonic() >= deadline:
            raise Failure(f'{what} was not ready after {timeout:g}s' + (f':\n{detail()}' if detail else ''))
        time.sleep(interval)


# ---- environments

# What points Git at a repository other than the one a command is run in (a hook's environment has them, and
# so has a shell that exports GIT_DIR). None of it reaches the launcher's own Git commands or a team: they
# would act on that repository. core/agent/harness_config.py has the same list for the workers.
GIT_REPOSITORY_VARIABLES = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
                            'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR', 'GIT_NAMESPACE', 'GIT_PREFIX',
                            'GIT_QUARANTINE_PATH')


def git_here(env: dict[str, str] | None = None) -> dict[str, str]:
    """`env` (this process's own, when none is given) for a Git command that acts on the repository it is
    run in: without what would point it at another."""
    return {key: value for key, value in (os.environ if env is None else env).items()
            if key not in GIT_REPOSITORY_VARIABLES}


def no_proxy_for_this_host(env: dict[str, str]) -> dict[str, str]:
    """`env` with this host among the hosts no proxy is used for: the team's services are here, and a proxy
    of the user's would not find them. A name the user has not set gets what the other says: programs read one of
    them only."""
    said = {name: env.get(name) or env.get(other) or '' for name, other in (('NO_PROXY', 'no_proxy'), ('no_proxy', 'NO_PROXY'))}
    for name in said:
        hosts = [host for host in said[name].split(',') if host.strip()]
        for host in (*LOOPBACK, *sorted(LOCAL_HOSTS - set(LOOPBACK))):
            if host not in hosts:
                hosts.append(host)
        env[name] = ','.join(hosts)
    return env


def git_version(env: dict[str, str] | None = None) -> tuple[int, ...] | None:
    """The version of the `git` on PATH, as numbers; None when there is none, or it does not say."""
    try:
        said = subprocess.run(['git', '--version'], env=env, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?', said)
    return tuple(int(part) for part in found.groups() if part is not None) if found else None


def git_problem(env: dict[str, str] | None = None) -> str | None:
    """Why a team could not work with this system's Git; None when it can."""
    version = git_version(env)
    if version is None:
        return 'git is needed and not installed'
    if version[:2] < GIT_NEEDED:
        needed, found = '.'.join(map(str, GIT_NEEDED)), '.'.join(map(str, version))
        return (f'Git {needed} or later is needed, and this system has {found}: the workers\' own identity and '
                'credentials are given to Git in a way that older ones do not know')
    return None


# ---- processes

def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Exited and not yet reaped is not alive. (Bytes: the kernel cuts a name after 15 of them, wherever that is.)
    try:
        state = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()[0]
        return state != b'Z'
    except (OSError, IndexError):
        return True


def pid_namespace() -> str | None:
    """The process numbering this process is in (a container, a sandbox has its own); None where the system
    does not say."""
    try:
        return os.readlink('/proc/self/ns/pid')
    except OSError:
        return None


def time_namespace() -> str | None:
    """The clocks this process counts by since the system's start (a container may have its own); None where
    the system does not say."""
    try:
        return os.readlink('/proc/self/ns/time')
    except OSError:
        return None


def boot_id() -> str | None:
    """What names this start of the system; None where the system does not say."""
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip() or None
    except OSError:
        return None


def tagged_processes(variable: str, value: str, below: bool = False) -> list[int]:
    """The live processes that carry `variable=value` in their environment, this one and its parent apart.
    With `below`, also the processes they started, whatever those did to their own environment (a program
    that writes its title over it, or was started with another)."""
    entry = f'{variable}={value}'.encode()
    own = {os.getpid(), os.getppid()}
    found, parents = [], {}
    try:
        entries = list(Path('/proc').iterdir())
    except OSError:
        return found
    for path in entries:
        if not path.name.isdigit() or int(path.name) in own:
            continue
        pid = int(path.name)
        if below:
            try:
                # After the command's name, which may hold blanks and brackets: state, parent.
                fields = (path / 'stat').read_bytes().rsplit(b')', 1)[1].split()
                if fields[0] != b'Z':
                    parents[pid] = int(fields[1])
            except (OSError, IndexError, ValueError):
                pass
        try:
            if entry in (path / 'environ').read_bytes().split(b'\0') and pid_alive(pid):
                found.append(pid)
        except OSError:
            pass
    if below:
        tagged = set(found)
        for pid in parents:
            ancestor, seen = parents.get(pid), set()
            while ancestor and ancestor not in seen and pid not in tagged:
                if ancestor in tagged:
                    tagged.add(pid)
                    found.append(pid)
                    break
                seen.add(ancestor)
                ancestor = parents.get(ancestor)
    return found


def kill_tagged(variable: str, value: str, grace: float = 10.0) -> int:
    """Stop every process tagged `variable=value`, and what those started: asked first, killed after `grace`.
    How many there were."""
    targets = tagged_processes(variable, value, below=True)
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and tagged_processes(variable, value, below=True):
        time.sleep(0.2)
    for _ in range(20):
        left = tagged_processes(variable, value, below=True)
        if not left:
            break
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.1)
    return len(targets)


class Service:
    """A process the launcher starts and stops, with everything it starts: in a session of its own, its output
    in a log."""

    def __init__(self, name: str, command: list[str], env: dict[str, str], log_file: Path, cwd: Path | str | None = None,
                 grace: float = 15.0, user: int | None = None, group: int | None = None):
        self.name, self.command, self.env, self.log_file = name, [str(part) for part in command], dict(env), Path(log_file)
        self.cwd, self.grace, self.user, self.group = cwd, grace, user, group
        self.process: subprocess.Popen | None = None
        self.started_at = 0.0

    def start(self) -> 'Service':
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open('ab') as output:
            output.write(f'{stamp()} [agensh] starting {self.name}\n'.encode())
            output.flush()
            options: dict[str, Any] = {}
            if self.user is not None:
                options.update(user=self.user, group=self.group if self.group is not None else self.user,
                               extra_groups=[])
            self.process = subprocess.Popen(self.command, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                            env=self.env, cwd=self.cwd, start_new_session=True, **options)
        self.started_at = time.monotonic()
        return self

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def exit_code(self) -> int | None:
        return None if self.process is None else self.process.poll()

    def signal(self, number: int) -> None:
        """Signal the process and what it started (its group)."""
        if self.process is None:
            return
        try:
            os.killpg(self.process.pid, number)
        except (ProcessLookupError, PermissionError):
            try:
                self.process.send_signal(number)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    def stop(self, grace: float | None = None) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            try:
                self.process.terminate()
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self.process.wait(timeout=self.grace if grace is None else grace)
            except subprocess.TimeoutExpired:
                pass
        # Whatever it left in its group goes with it.
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def describe(self) -> str:
        return tail(self.log_file)


def run(command: list[str], *, env: dict[str, str] | None = None, cwd: Path | str | None = None, timeout: float = 600,
        input: str | None = None, check: bool = True, what: str | None = None) -> subprocess.CompletedProcess:
    """Run a command to its end and give its result; with `check`, a Failure that shows its output when it fails."""
    try:
        done = subprocess.run([str(part) for part in command], env=env, cwd=cwd, timeout=timeout, input=input,
                              capture_output=True, text=True, errors='replace')
    except FileNotFoundError:
        raise Failure(f'{what or command[0]}: {command[0]} is not installed') from None
    except subprocess.TimeoutExpired:
        raise Failure(f'{what or Path(str(command[0])).name} did not finish in {timeout:g}s') from None
    if check and done.returncode:
        output = (done.stderr.strip() or done.stdout.strip())[-2000:]
        raise Failure(f'{what or Path(str(command[0])).name} failed (exit {done.returncode})'
                      + (f':\n{output}' if output else ''))
    return done
