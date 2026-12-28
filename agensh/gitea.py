"""The long-running Gitea: every task's repository, on this system, kept between tasks.

A task has an organization of its own there, private to its workers, with the team's repository (`main`) in
it. The workers of a running task see their task's repository only; the user, as Gitea's administrator, sees
every task's, the finished ones too, for as long as the Gitea is kept.

By default the skill manages this Gitea itself (<home>/gitea, started when a task first needs it and left
running): `agensh gitea start|stop|status`. With `agensh gitea use --url ... --token-file ...` the tasks go to
a Gitea the user already runs instead, with an administrator's token.

    <home>/gitea/app.ini        its configuration, written once
    <home>/gitea/data/          its database and what it stores; and, as gitea.db.before-<release>, the database as it was
                                before the last new release of Gitea first ran on it
    <home>/gitea/repositories/  the repositories
    <home>/gitea/admin.json     the administrator's name, password and token (for this user only)
    <home>/gitea/managed-admin.json  the same, put aside while tasks go to a Gitea of the user's
    <home>/gitea/server.json    the running server's process
    <home>/gitea/release.json   the release of Gitea that last served the data
    <home>/gitea/custom/        what fills in the sign-in form for the user (signin.py)
    <home>/gitea/gitea.log      its output
"""

from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import time
import urllib.parse

from . import paths, signin
from .util import (LOCAL_HOSTS, RUN_TAG, Failure, git_here, http, is_local, log, no_proxy_for_this_host, pid_alive,
                   pid_namespace, port_open, private_dir, read_json, redirected_to, run, stamp, tail, wait_until,
                   write_json, write_text)

ADMIN_USER = 'agensh-admin'
ADMIN_TOKEN_NAME = 'agensh-launcher'
ADMIN_SCOPES = 'write:admin,write:organization,write:repository,write:user,write:issue,write:notification'


def check_address(address: str, what: str) -> str:
    """`address` when it is one a browser takes (http:// or https://, and a host); else a Failure that names
    `what` it is. An address without its scheme would be saved, and every later start of Gitea would fail on
    it without saying why; and it is written into Gitea's configuration as it is (check_host)."""
    try:
        parts = urllib.parse.urlsplit(address.strip())
        fits = parts.scheme in ('http', 'https') and parts.hostname and (parts.port or 1) and not re.search(r'\s', address.strip())
    except ValueError:
        fits = False            # a port that is no number, a bracket without its other
    if not fits:
        raise Failure(f'{what} is {address!r}, which is no address of a web server: it begins with http:// or '
                      'https:// and names a host (`agensh gitea start --root-url http://myserver:3180/`)')
    return address.strip()


def check_host(host: str) -> str:
    """`host` when it is an address or a name to listen on; else a Failure. It is written into Gitea's
    configuration as it is: a line break in it would be a setting of whoever gave it."""
    host = str(host)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r'[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?', host):
            raise Failure(f'--host is {host!r}, which is no address and no name of a host '
                          '(127.0.0.1, 0.0.0.0, ::1, myserver)') from None
    return host


def in_address(host: str) -> str:
    """`host` as it stands in an address: an IPv6 address in brackets."""
    return f'[{host}]' if ':' in host else host


class Gitea:
    def __init__(self, base: Path | None = None):
        self.base = base or paths.home()
        self.directory = self.base / 'gitea'
        self.settings = paths.load_config()['gitea']
        self.ini = self.directory / 'app.ini'
        self.admin_file = self.directory / 'admin.json'
        self.managed_admin_file = self.directory / 'managed-admin.json'
        self.server_file = self.directory / 'server.json'
        self.log_file = self.directory / 'gitea.log'
        self.release_file = self.directory / 'release.json'
        if self.managed and self.host not in ('0.0.0.0', '::'):
            # The skill's own Gitea is on this host, whichever of its addresses it was given: no proxy of
            # the user's stands between it and the launcher or the team.
            LOCAL_HOSTS.add(self.host)

    # ---- where it is
    @property
    def managed(self) -> bool:
        return bool(self.settings.get('managed', True))

    @property
    def host(self) -> str:
        return check_host(self.settings.get('host') or '127.0.0.1')

    @property
    def port(self) -> int:
        return int(self.settings.get('port') or 3180)

    @property
    def identity(self) -> str:
        """What a task records of the Gitea it is in: the skill's own, wherever it listens, or the address
        of the user's."""
        return 'managed' if self.managed else self.url

    def other_than(self, identity: str | None) -> str | None:
        """Why this Gitea, the one tasks go to now, is not the one a task is in that records `identity`
        (tasks were sent to another Gitea since: `agensh gitea use`): a sentence that names both and says how
        to go back. None when this is the task's Gitea, or the task records none."""
        if not identity or identity == self.identity:
            return None
        there = "the skill's own Gitea" if identity == 'managed' else identity
        here = "the skill's own Gitea" if self.managed else self.url
        back = ('`agensh gitea use --managed`' if identity == 'managed' else
                f'`agensh gitea use --url {identity} --token-file <file>`')
        return f'it is in {there}, and tasks now go to {here}: {back} goes back to it'

    @property
    def url(self) -> str:
        """Where the team reaches it: on this host for the managed one, whatever address it also listens on."""
        if not self.managed:
            return str(self.settings['url']).rstrip('/')
        local = '127.0.0.1' if self.host in ('0.0.0.0', '::', '127.0.0.1', 'localhost') else self.host
        return f'http://{in_address(local)}:{self.port}'

    @property
    def public_url(self) -> str:
        """Where the user reaches it: the address it was given, else this host's name when it listens on every
        interface."""
        if not self.managed:
            return self.url
        if self.settings.get('root_url'):
            return check_address(str(self.settings['root_url']),
                                 f'the address in {paths.config_file()} (gitea: root_url)').rstrip('/')
        if self.host in ('0.0.0.0', '::'):
            return f'http://{socket.gethostname()}:{self.port}'
        return f'http://{in_address(self.host)}:{self.port}'

    # ---- its administrator
    def admin(self) -> dict:
        record = read_json(self.admin_file)
        if not isinstance(record, dict) or not record.get('token'):
            raise Failure('Gitea has no administrator on record: start it with `agensh gitea start`'
                          if self.managed else
                          'no administrator token for your Gitea on record: `agensh gitea use --url ... --token-file ...`')
        return record

    def api(self, method: str, path: str, body=None, timeout: float = 30):
        """A request as the administrator: (status, answer). Not to a server that has the skill's own Gitea's address in its
        place: it would have the administrator's token from then on."""
        if self.gone():
            return 0, 'the skill\'s Gitea is not running'
        status, value, _ = http(method, f'{self.url}/api/v1{path}', body,
                                {'Authorization': 'token ' + self.admin()['token']}, timeout)
        return status, value

    # ---- its program
    @property
    def program(self) -> Path:
        """The release that is installed now: a team that an earlier version started starts this one too, if it has to."""
        return paths.Install(self.base).gitea

    def release(self) -> str:
        done = run([self.program, '--version'], env=self.environment(), timeout=60, what='gitea --version')
        found = re.search(r'\d+(\.\d+)+', done.stdout)
        if not found:
            raise Failure(f'{self.program} does not say which release it is: {done.stdout.strip()[:200]}')
        return found.group()

    def outdated(self) -> bool:
        """Whether the server that is running is not of the program that is installed now."""
        try:
            running, installed = os.stat(f'/proc/{self.pid()}/exe'), os.stat(self.program)
        except OSError:
            return False
        return (running.st_dev, running.st_ino) != (installed.st_dev, installed.st_ino)

    def served_by_later(self, release: str) -> str | None:
        """The release that this Gitea's data was last served by, when it is a later one than `release`, which then cannot
        read its database."""
        last = (read_json(self.release_file) or {}).get('release')
        return last if last and [int(part) for part in last.split('.')[:2]] > [int(part) for part in release.split('.')[:2]] else None

    def renew(self, going: bool = False) -> str | None:
        """Start the server that is running anew when another release has been installed since, unless a run is `going` in it.
        Says what was done or why not, for the user; None when it is of the release that is installed."""
        if not self.managed or self.pid() is None or not self.outdated():
            return None
        release = self.release()
        later = self.served_by_later(release)
        if later:
            return f'Gitea stays at its release {later}: {release}, which this version of Agensh has, cannot read its database'
        if (read_json(self.server_file) or {}).get('foreground'):
            return f'Gitea has another release, {release}: it runs in the foreground, so start it anew there'
        if going:
            return (f'Gitea has another release, {release}: the first `agensh start` after the teams that are running have ended '
                    'starts it anew')
        self.stop()
        self.start()
        return f'Gitea was started anew, for its release {release}'

    def before_release(self) -> None:
        """A later release changes the database when it first runs on it, and no earlier one can read it from then on: a copy of
        it, as it was, is kept beside it."""
        release, database = self.release(), self.directory / 'data/gitea.db'
        later = self.served_by_later(release)
        if later:
            raise Failure(f'the tasks\' repositories were last served by Gitea {later}, and this version of Agensh has Gitea '
                          f'{release}, which cannot read that one\'s database: install the later version of Agensh again (the '
                          f'database as it was before it is kept in {database.parent})')
        kept = database.with_name(f'gitea.db.before-{release}')
        # (A copy that is there is from before this release's first start, which did not come to its end and may have changed
        # the database: it stays.)
        if not database.exists() or (read_json(self.release_file) or {}).get('release') == release or kept.exists():
            return
        partial = database.with_name('gitea.db.copying')
        partial.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(database)) as source, contextlib.closing(sqlite3.connect(partial)) as copy:
            source.backup(copy)
        partial.replace(kept)

    # ---- its process
    def healthy(self) -> bool:
        status, _, _ = http('GET', self.url + '/api/healthz', timeout=5)
        return status == 200

    def running(self) -> bool:
        """Whether it answers and, for the skill's own, is the process on record: another user's server may
        have its port. Where processes have other numbers (a sandbox), the answer is all there is to go by."""
        return not self.gone() and self.healthy()

    def gone(self) -> bool:
        """Whether the skill's own Gitea is seen not to run: what answers at its address is something else then."""
        if not self.managed or self.pid() is not None:
            return False
        return (read_json(self.server_file) or {}).get('pid_namespace') in (None, pid_namespace())

    def state(self) -> str:
        """The same in words, for the user."""
        if self.running():
            return 'running'
        return 'not running' + (f'; its port {self.port} is taken by another program' if self.port_taken() else '')

    def port_taken(self) -> bool:
        """Whether the skill's own Gitea is not running and something else has its port."""
        return self.managed and self.pid() is None and port_open('127.0.0.1' if self.host in ('0.0.0.0', '::') else self.host, self.port)

    def record_process(self, pid: int, foreground: bool = False) -> None:
        write_json(self.server_file, dict(pid=pid, pid_namespace=pid_namespace(), started_at=stamp(), url=self.url,
                                          foreground=foreground))

    def pid(self) -> int | None:
        """The managed server's process, if the one on record is still it (a process number is used again
        after a restart of the system)."""
        record = read_json(self.server_file) or {}
        pid = record.get('pid')
        if not isinstance(pid, int) or not pid_alive(pid):
            return None
        try:
            command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        except OSError:
            return None
        # By its configuration: the program can be another release's, which was installed since.
        return pid if os.fsencode(str(self.ini)) in command else None

    def command(self, *arguments: str) -> list[str]:
        return [str(self.program), '--config', str(self.ini), '--work-path', str(self.directory), *arguments]

    def environment(self) -> dict[str, str]:
        # Without what the user has set for a Gitea of their own.
        env = {name: value for name, value in no_proxy_for_this_host(git_here()).items() if not name.startswith('GITEA_')}
        env.update(GITEA_WORK_DIR=str(self.directory), GITEA_CUSTOM=str(self.directory / 'custom'))
        # Its own git configuration, not the user's.
        env['HOME'] = str(self.directory / 'data/home')
        # It outlives the run that started it: nothing of a run or of a worker is in its environment (a run's
        # leftover processes are found by the run's name in theirs).
        for name in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_PARAMETERS', RUN_TAG, 'AGENSH_WORKER', 'AGENSH_WORKER_TAG'):
            env.pop(name, None)
        # Its repositories are bare, and it works inside them: Git refuses that under `safe.bareRepository = explicit`,
        # which Copilot puts into the environment of every command it runs (GIT_CONFIG_COUNT), `agensh start` too.
        env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='safe.bareRepository', GIT_CONFIG_VALUE_0='all')
        return env

    def write_configuration(self) -> None:
        """app.ini, once: the secrets in it are the server's for as long as its data is kept. The address is
        written again whenever it is started, from the skill's configuration."""
        private_dir(self.directory)
        (self.directory / 'data/home').mkdir(parents=True, exist_ok=True)
        kept = {}
        if self.ini.exists():
            for line in self.ini.read_text().splitlines():
                name, _, value = line.partition('=')
                if name.strip() in ('SECRET_KEY', 'INTERNAL_TOKEN', 'JWT_SECRET'):
                    kept[name.strip()] = value.strip()

        def secret(name: str) -> str:
            if kept.get(name):
                return kept[name]
            done = run([self.program, 'generate', 'secret', name], env=self.environment(), timeout=60,
                       what=f'gitea generate secret {name}')
            return done.stdout.strip()

        root_url = self.public_url + '/'
        domain = urllib.parse.urlsplit(root_url).hostname or self.host
        unsafe = 'I_AM_BEING_UNSAFE_RUNNING_AS_ROOT = true\n' if os.geteuid() == 0 else ''
        write_text(self.ini, f'''\
; The long-running Gitea of the agensh skill (agensh/gitea.py writes this file; the address comes from
; <home>/config.json and is written again at every start).
APP_NAME = Agensh
RUN_MODE = prod
WORK_PATH = {self.directory}
{unsafe}
[server]
HTTP_ADDR = {self.host}
HTTP_PORT = {self.port}
ROOT_URL = {root_url}
DOMAIN = {domain}
LOCAL_ROOT_URL = http://{'127.0.0.1' if self.host in ('0.0.0.0', '::') else in_address(self.host)}:{self.port}/
APP_DATA_PATH = {self.directory / 'data'}
DISABLE_SSH = true
START_SSH_SERVER = false
OFFLINE_MODE = true
LFS_START_SERVER = false

[database]
DB_TYPE = sqlite3
PATH = {self.directory / 'data/gitea.db'}
MAX_OPEN_CONNS = 100
SQLITE_TIMEOUT = 10000
SQLITE_JOURNAL_MODE = WAL

[repository]
ROOT = {self.directory / 'repositories'}
DEFAULT_BRANCH = main
DEFAULT_PRIVATE = private

[security]
INSTALL_LOCK = true
SECRET_KEY = {secret('SECRET_KEY')}
INTERNAL_TOKEN = {secret('INTERNAL_TOKEN')}

[oauth2]
JWT_SECRET = {secret('JWT_SECRET')}

[service]
; Accounts are the launcher's to make: a task's workers, and the user as the administrator.
DISABLE_REGISTRATION = true
; Nothing is shown to a visitor who has not signed in: every task's repository is private to its team.
REQUIRE_SIGNIN_VIEW = true
AUTO_WATCH_ON_CHANGES = false
AUTO_WATCH_NEW_REPOS = false
ENABLE_NOTIFY_MAIL = false
DEFAULT_ALLOW_CREATE_ORGANIZATION = false

[actions]
ENABLED = false

[packages]
ENABLED = false

[mailer]
ENABLED = false

[indexer]
REPO_INDEXER_ENABLED = false

[openid]
ENABLE_OPENID_SIGNIN = false
ENABLE_OPENID_SIGNUP = false

[cron.update_checker]
ENABLED = false

[log]
MODE = console
LEVEL = Info
''')

    def start(self, foreground: bool = False) -> None:
        """Make the Gitea ready for a task: running, with its administrator on record. Running already, it is
        left as it is. When something else has the port it would have by itself, and it has none yet, it takes another."""
        if not self.managed:
            self.check_administrator()
            if not self.healthy():
                raise Failure(f'your Gitea at {self.url} does not answer')
            return
        if not self.program.exists():
            raise Failure('Gitea is not installed: run install.sh')
        private_dir(self.directory)
        with (self.directory / 'lock').open('w') as lock:
            # One start at a time: two tasks beginning together both find it running afterwards.
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.pid() is not None and not self.healthy():
                # Running and not answering: waited for, however it was to be started. A second one on its data
                # would take its place on record, and nothing could stop the first.
                wait_until(self.healthy, 120, what='the Gitea that is running (`agensh gitea stop` stops it)',
                           alive=lambda: self.pid() is not None, detail=lambda: tail(self.log_file))
            if self.pid() is None:
                if self.port_taken() and self.port == paths.DEFAULT_CONFIG['gitea']['port'] and not self.ini.exists():
                    self.use_managed(port=self.another_port())
                    log(f'port {paths.DEFAULT_CONFIG["gitea"]["port"]} is taken by something else: the skill\'s Gitea has '
                        f'port {self.port} from now on ({paths.config_file()})')
                if self.port_taken():
                    raise Failure(f'port {self.port} is taken by something that is not the skill\'s Gitea: give it '
                                  'another with `agensh gitea start --port <port>`')
                self.before_release()
                self.write_configuration()
                if not signin.into_gitea(self.directory / 'custom'):
                    log(f'{self.directory}/custom/templates/custom/header.tmpl is not Agensh\'s and is left as it is: '
                        'the sign-in form is not filled in')
                if foreground:
                    self.record_process(os.getpid(), foreground=True)
                    self.administrator_once_it_answers()
                    os.execve(str(self.program), self.command('web'), self.environment())
                self.spawn()
            elif not self.outdated() and (read_json(self.release_file) or {}).get('release') != self.release():
                self.note_release()         # its first start took longer than a start waits
            self.ensure_administrator()

    def another_port(self) -> int:
        """The first port after its own that nothing listens on."""
        for port in range(self.port + 1, min(self.port + 100, 65536)):
            with socket.socket(socket.AF_INET6 if ':' in self.host else socket.AF_INET) as listener:
                with contextlib.suppress(OSError):
                    listener.bind((self.host, port))
                    return port
        raise Failure(f'none of the ports after {self.port} is free: name one (`agensh gitea start --port <port>`)')

    def note_release(self) -> None:
        """This release serves the data now: of the copies of the database, the one from before it is kept."""
        release = self.release()
        write_json(self.release_file, dict(release=release))
        for copy in (self.directory / 'data').glob('gitea.db.before-*'):
            if copy.name != f'gitea.db.before-{release}':
                copy.unlink(missing_ok=True)

    def administrator_once_it_answers(self) -> None:
        """For a server that this process is about to become (`--foreground`): a process of its own waits for
        it to answer and makes its administrator, as a start in the background does after it. It is no child
        of the server's (which would never collect it), and it holds the start's lock until it is done, or
        until the server is gone: the next start need not wait for one that ended while starting."""
        server = os.getpid()
        child = os.fork()
        if child:
            os.waitpid(child, 0)
            return
        code = 0
        try:
            if os.fork():
                os._exit(0)
            os.setsid()
            # What a foreground server says goes where this command's output goes, not to gitea.log.
            wait_until(self.healthy, 120, what='Gitea', alive=lambda: pid_alive(server))
            self.note_release()
            self.ensure_administrator()
        except BaseException as error:
            code = 1
            try:
                os.write(2, f'{stamp()} [agensh] the Gitea administrator was not made: {error}\n'.encode())
            except OSError:
                pass
        finally:
            os._exit(code)

    def spawn(self) -> None:
        with self.log_file.open('ab') as output:
            output.write(f'{stamp()} [agensh] starting Gitea at {self.url}\n'.encode())
            output.flush()
            process = subprocess.Popen(self.command('web'), stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                       env=self.environment(), cwd=self.directory, start_new_session=True)
        try:
            self.record_process(process.pid)
        except BaseException:
            process.terminate()     # not on record, no command would know of it
            raise
        wait_until(self.healthy, 120, what='Gitea', alive=lambda: process.poll() is None,
                   detail=lambda: tail(self.log_file))
        self.note_release()

    def ensure_administrator(self) -> None:
        """The administrator's account, password and token, made once: the launcher acts as it, and the user
        signs in as it to look at any task's repository."""
        record = read_json(self.admin_file) or {}
        if record.get('token'):
            status, value, _ = http('GET', self.url + '/api/v1/user', None,
                                    {'Authorization': 'token ' + record['token']}, 15)
            if status == 200 and isinstance(value, dict) and value.get('is_admin'):
                return
        env = self.environment()
        listed = run(self.command('admin', 'user', 'list', '--admin'), env=env, timeout=120,
                     what='listing Gitea administrators')
        if not any(line.split()[1:2] == [ADMIN_USER] for line in listed.stdout.splitlines()[1:]):
            # Gitea's command takes a password only as an argument, which the process list shows: the account is
            # made with a random one, and its own is set through the API below.
            run(self.command('admin', 'user', 'create', '--username', ADMIN_USER, '--random-password',
                             '--email', f'{ADMIN_USER}@agensh.local', '--admin', '--must-change-password=false'),
                env=env, timeout=120, what='creating the Gitea administrator')
        # A name of its own for each: the value of an earlier token cannot be read again.
        token_name = f'{ADMIN_TOKEN_NAME}-{secrets.token_hex(3)}'
        token = run(self.command('admin', 'user', 'generate-access-token', '--username', ADMIN_USER,
                                 '--token-name', token_name, '--scopes', ADMIN_SCOPES, '--raw'),
                    env=env, timeout=120, what='creating the administrator token').stdout.strip().splitlines()[-1]
        password = record.get('password') or secrets.token_urlsafe(18)
        status, value, _ = http('PATCH', f'{self.url}/api/v1/admin/users/{ADMIN_USER}',
                                dict(login_name=ADMIN_USER, source_id=0, password=password,
                                     must_change_password=False),
                                {'Authorization': 'token ' + token}, 30)
        if status != 200:
            raise Failure(f"the Gitea administrator's password could not be set (HTTP {status}): {str(value)[:200]}")
        write_json(self.admin_file, dict(username=ADMIN_USER, password=password, token=token, token_name=token_name))

    def check_administrator(self) -> dict:
        """The user's own Gitea: the token on record must be an administrator's."""
        status, value, answered = http('GET', self.url + '/api/v1/user', None,
                                       {'Authorization': 'token ' + self.admin()['token']}, 15)
        if status == 0:
            raise Failure(f'your Gitea at {self.url} does not answer')
        self.check_no_redirect(self.url, status, answered)
        if status != 200 or not isinstance(value, dict):
            raise Failure(f'your Gitea at {self.url} did not accept the token on record (HTTP {status})')
        if not value.get('is_admin'):
            raise Failure(f"the token on record is {value.get('login')}'s, who is not an administrator of {self.url}: "
                          "a task's accounts and organization are made by one")
        return value

    @staticmethod
    def check_no_redirect(url: str, status: int, answered) -> None:
        """A Failure that names the address, when `url` answered the question for the token's user with a
        redirect (http:// sent on to https://, say)."""
        elsewhere = redirected_to(url, '/api/v1/user', status, answered)
        if elsewhere:
            raise Failure(f'{url} redirects to {elsewhere}: name the address your Gitea itself answers at '
                          f'(`agensh gitea use --url {elsewhere} --token-file <file>`)')

    def stop(self) -> bool:
        """Stop the managed Gitea. False when it was not running."""
        if not self.managed:
            raise Failure('your own Gitea is not the skill\'s to stop')
        pid = self.pid()
        if pid is None:
            return False
        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 60
            while pid_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.2)
            if pid_alive(pid):
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # it ended between the look and the signal
        self.server_file.unlink(missing_ok=True)
        return True

    def signin_link(self, repository: str | None = None) -> str | None:
        """The link that opens the sign-in page with the administrator's account filled in, for the user; none
        for a Gitea of the user's own, whose password is not on record."""
        record = read_json(self.admin_file) or {}
        if not self.managed or not record.get('password'):
            return None
        # Not without the script in its pages (the user's own header is there, or it has run since before
        # the script was): the account would stay in the address bar. Nor when the user has the links off.
        if not signin.wanted() or not signin.in_gitea(self.directory / 'custom') or not self.signin_since_start():
            return None
        return signin.gitea_link(self.public_url, record.get('username') or ADMIN_USER, record['password'], repository)

    def signin_since_start(self) -> bool:
        """Whether the server that is running was started after the script was put into its pages (it reads
        them when it starts)."""
        try:
            return (self.directory / 'custom/templates/custom/header.tmpl').stat().st_mtime \
                <= self.server_file.stat().st_mtime + 1
        except OSError:
            return False

    def status(self) -> dict:
        record = dict(managed=self.managed, url=self.url, public_url=self.public_url, running=self.running())
        if self.managed:
            record.update(pid=self.pid(), directory=str(self.directory))
        admin = read_json(self.admin_file) or {}
        if admin.get('username'):
            record.update(admin=admin['username'], admin_file=str(self.admin_file))
        return record

    # ---- the user's own Gitea
    def use(self, url: str, token: str) -> dict:
        """Send the tasks to a Gitea the user runs, as the administrator whose token this is. The skill's own is
        stopped, and the record of its administrator is kept for `use_managed`."""
        url = check_address(url, '--url').rstrip('/')
        status, value, answered = http('GET', url + '/api/v1/user', None, {'Authorization': 'token ' + token}, 15)
        self.check_no_redirect(url, status, answered)
        if status != 200 or not isinstance(value, dict):
            raise Failure(f'{url} did not accept the token (HTTP {status}): {str(value)[:200]}')
        if not value.get('is_admin'):
            raise Failure(f"the token is {value.get('login')}'s, who is not an administrator of {url}")
        private_dir(self.directory)
        if self.managed:
            if self.pid() is not None and is_local(url) and urllib.parse.urlsplit(url).port == self.port:
                raise Failure(f'{url} is the skill\'s own Gitea, where the tasks go already')
            self.stop()
            if self.admin_file.exists():
                os.replace(self.admin_file, self.managed_admin_file)
        write_json(self.admin_file, dict(username=value['login'], token=token, url=url))
        config = paths.load_config()
        config['gitea'].update(managed=False, url=url)
        paths.save_config(config)
        self.settings = config['gitea']
        return value

    def use_managed(self, host: str | None = None, port: int | None = None, root_url: str | None = None) -> None:
        """Go back to the skill's own Gitea, or give it another address."""
        config = paths.load_config()
        was_managed = config['gitea'].get('managed', True)
        config['gitea'].update(managed=True)
        config['gitea'].pop('url', None)
        if host is not None:
            config['gitea']['host'] = check_host(host)
        if port is not None:
            if not 1 <= int(port) <= 65535:
                raise Failure(f'--port is {port}, which is no port (1 to 65535)')
            config['gitea']['port'] = int(port)
        if root_url is not None:
            config['gitea']['root_url'] = root_url
        paths.save_config(config)
        self.settings = config['gitea']
        if not was_managed:
            # The record of the user's own Gitea is not the managed one's.
            record = read_json(self.admin_file) or {}
            if self.managed_admin_file.exists():
                os.replace(self.managed_admin_file, self.admin_file)
            elif record.get('url'):
                self.admin_file.unlink(missing_ok=True)
