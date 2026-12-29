"""A run's Mattermost: the team's chat, new for every run, with the PostgreSQL it keeps its state in.

Both are processes of this user on this host (PostgreSQL does not run as root: under root it runs as
`nobody`), listening on this host only, on ports that were free when the run began. Nothing of an earlier
run's chat is in it, and at the run's end both are stopped and their data removed: what the team said is
kept as the run's chat export (results.py).

    <run>/mattermost/pg/          the PostgreSQL cluster
    <run>/mattermost/config.json  Mattermost's configuration, which it writes itself; its settings are given
                                  to it in its environment
    <run>/mattermost/data/        its files
    <run>/logs/postgres.log, <run>/logs/mattermost.log
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import pwd
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile

from .nowatch import watch_state
from .paths import Install
from .util import OWN_PYTHON, Failure, Service, free_port, http, log, wait_until, write_text

ADMIN_USER = 'agensh-admin'
# The cluster is this Mattermost's alone: it keeps its tables in the database every new cluster has.
DATABASE = 'postgres'
DATABASE_USER = 'mattermost'


class Mattermost:
    def __init__(self, run_dir: Path, install: Install, environment: dict[str, str]):
        self.run_dir, self.install = Path(run_dir), install
        self.directory = self.run_dir / 'mattermost'
        # Without what configures a PostgreSQL or a Mattermost of the user's own, or has a program take that one's libraries.
        self.environment = {name: value for name, value in environment.items()
                            if not name.startswith(('PG', 'MM_')) and name != 'LD_LIBRARY_PATH'}
        self.port = self.database_port = 0
        self.database_password = secrets.token_hex(16)
        self.admin_password = secrets.token_hex(16)
        self.postgres: Service | None = None
        self.server: Service | None = None
        # PostgreSQL refuses to run as root: its processes are another user's then, and so is its data.
        self.user = pwd.getpwnam('nobody') if os.geteuid() == 0 else None
        # Under root, in a directory of root's own that the other user can pass through and nobody else can
        # write to: a name straight in the temporary directory could be taken by any user beforehand.
        self.cluster = (Path(tempfile.gettempdir()) / f'agensh-pg-{os.getuid()}' / self.run_dir.name if self.user
                        else self.directory / 'pg')

    @property
    def url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    def record(self) -> dict:
        return dict(port=self.port, database_port=self.database_port, database_password=self.database_password,
                    admin_user=ADMIN_USER, admin_password=self.admin_password, url=self.url)

    # ---- PostgreSQL
    def _as_database_user(self) -> dict:
        return dict(user=self.user.pw_uid, group=self.user.pw_gid) if self.user else {}

    def _database_environment(self) -> dict[str, str]:
        env = dict(self.environment, PGPASSWORD=self.database_password, LC_ALL='C', TZ='UTC')
        if self.user:
            env.update(HOME=self.user.pw_dir, USER=self.user.pw_name, LOGNAME=self.user.pw_name)
        return env

    def _own_parent(self) -> bool:
        """Whether the directory that holds the data under root is one of root's own, and no link: another user could have taken
        its name beforehand, and nothing is written or removed through that."""
        if not self.user:
            return True
        try:
            parent = os.lstat(self.cluster.parent)
        except FileNotFoundError:
            return False
        return stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid()

    def start_database(self) -> None:
        binaries = self.install.postgres / 'bin'
        env = self._database_environment()
        self.database_port = free_port()
        with contextlib.suppress(FileExistsError, PermissionError):     # (what is there is looked at next)
            self.cluster.parent.mkdir(parents=True, exist_ok=True)
        if not self._own_parent():
            raise Failure(f'{self.cluster.parent} is not a directory of this user\'s: remove it')
        if not (self.cluster / 'PG_VERSION').exists():
            shutil.rmtree(self.cluster, ignore_errors=True)
            if self.user:
                os.chmod(self.cluster.parent, 0o711)
            self.cluster.mkdir(mode=0o700)
            password_file = self.cluster.with_name(self.cluster.name + '.pw')
            write_text(password_file, self.database_password + '\n')
            if self.user:
                os.chown(self.cluster, self.user.pw_uid, self.user.pw_gid)
                os.chown(password_file, self.user.pw_uid, self.user.pw_gid)
            try:
                self._run_database([binaries / 'initdb', '-D', self.cluster, '-U', DATABASE_USER,
                                    '--pwfile', password_file, '--auth=scram-sha-256', '-E', 'UTF8',
                                    '--no-locale', '--no-sync'], env, 'initializing PostgreSQL')
            finally:
                password_file.unlink(missing_ok=True)
        self.postgres = Service('postgres', [
            binaries / 'postgres', '-D', self.cluster,
            '-c', 'listen_addresses=127.0.0.1', '-c', f'port={self.database_port}',
            # No Unix socket: its path would have to be short, and nothing here needs one.
            '-c', 'unix_socket_directories=',
            # The chat of one run: what a crash of this host loses is not worth every write waiting for the disk.
            '-c', 'fsync=off', '-c', 'synchronous_commit=off', '-c', 'full_page_writes=off',
            '-c', 'max_connections=300', '-c', 'shared_buffers=64MB',
        ], env, self.run_dir / 'logs/postgres.log', grace=30, **self._as_database_user()).start()
        wait_until(self.database_ready, 60, what='PostgreSQL', alive=self.postgres.running,
                   detail=self.postgres.describe)

    def database_ready(self) -> bool:
        """Whether PostgreSQL takes connections: it answers a connection's first message by asking for the
        password, and while it is still starting with an error."""
        try:
            with socket.create_connection(('127.0.0.1', self.database_port), timeout=3) as connection:
                body = (b'\x00\x03\x00\x00user\x00' + DATABASE_USER.encode() + b'\x00database\x00'
                        + DATABASE.encode() + b'\x00\x00')
                connection.sendall(struct.pack('!I', len(body) + 4) + body)
                return connection.recv(1) == b'R'
        except OSError:
            return False

    def _run_database(self, command: list, env: dict[str, str], what: str) -> None:
        try:
            done = subprocess.run([str(part) for part in command], env=env, capture_output=True, text=True,
                                  errors='replace', timeout=300, **self._as_database_user())
        except (OSError, subprocess.SubprocessError) as error:
            raise Failure(f'{what} failed: {error}' + self._root_hint()) from None
        if done.returncode:
            raise Failure(f'{what} failed (exit {done.returncode}):\n{(done.stderr or done.stdout).strip()[-2000:]}'
                          + self._root_hint())

    def _root_hint(self) -> str:
        if not self.user:
            return ''
        return (f'\nPostgreSQL does not run as root: it runs as `nobody`, which must be able to reach '
                f'{self.install.postgres}. Install the skill under a directory other users can enter '
                '(./install.sh --home /opt/agensh), or run the team as an ordinary user.')

    # ---- Mattermost
    def settings(self) -> dict[str, str]:
        """Mattermost's settings, given in its environment (MM_<SECTION>_<SETTING>): they outrank its
        configuration file, which it then writes with its own defaults for the rest."""
        directory = self.directory
        source = (f'postgres://{DATABASE_USER}:{self.database_password}@127.0.0.1:{self.database_port}/{DATABASE}'
                  '?sslmode=disable&connect_timeout=10')
        return {
            'MM_SQLSETTINGS_DRIVERNAME': 'postgres',
            'MM_SQLSETTINGS_DATASOURCE': source,
            'MM_SQLSETTINGS_MAXOPENCONNS': '100',
            'MM_SQLSETTINGS_MAXIDLECONNS': '20',
            'MM_SERVICESETTINGS_LISTENADDRESS': f'127.0.0.1:{self.port}',
            'MM_SERVICESETTINGS_SITEURL': self.url,
            'MM_SERVICESETTINGS_ENABLELOCALMODE': 'false',
            'MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS': 'true',
            'MM_SERVICESETTINGS_ENABLESECURITYFIXALERT': 'false',
            'MM_SERVICESETTINGS_ENABLEONBOARDINGFLOW': 'false',
            'MM_SERVICESETTINGS_ENABLEDEVELOPER': 'false',
            # The user comes with a link to the sign-in page (signin.py), not to a choice of programs before it.
            'MM_SERVICESETTINGS_ENABLEDESKTOPLANDINGPAGE': 'false',
            # Accounts are the launcher's to make (and the identity service's, for a replacement worker).
            'MM_TEAMSETTINGS_ENABLEOPENSERVER': 'false',
            'MM_TEAMSETTINGS_ENABLEUSERCREATION': 'true',
            'MM_TEAMSETTINGS_MAXUSERSPERTEAM': '5000',
            'MM_RATELIMITSETTINGS_ENABLE': 'false',
            'MM_EMAILSETTINGS_SENDEMAILNOTIFICATIONS': 'false',
            'MM_EMAILSETTINGS_REQUIREEMAILVERIFICATION': 'false',
            'MM_EMAILSETTINGS_ENABLESIGNUPWITHEMAIL': 'true',
            'MM_EMAILSETTINGS_SENDPUSHNOTIFICATIONS': 'false',
            'MM_LOGSETTINGS_ENABLEDIAGNOSTICS': 'false',
            'MM_LOGSETTINGS_ENABLECONSOLE': 'true',
            'MM_LOGSETTINGS_CONSOLELEVEL': 'INFO',
            'MM_LOGSETTINGS_ENABLEFILE': 'false',
            'MM_NOTIFICATIONLOGSETTINGS_ENABLEFILE': 'false',
            'MM_ANNOUNCEMENTSETTINGS_ADMINNOTICESENABLED': 'false',
            'MM_ANNOUNCEMENTSETTINGS_USERNOTICESENABLED': 'false',
            'MM_PLUGINSETTINGS_ENABLE': 'false',
            'MM_PLUGINSETTINGS_ENABLEUPLOADS': 'false',
            'MM_PLUGINSETTINGS_ENABLEMARKETPLACE': 'false',
            'MM_PLUGINSETTINGS_ENABLEREMOTEMARKETPLACE': 'false',
            'MM_PLUGINSETTINGS_AUTOMATICPREPACKAGEDPLUGINS': 'false',
            'MM_PLUGINSETTINGS_DIRECTORY': str(directory / 'plugins'),
            'MM_PLUGINSETTINGS_CLIENTDIRECTORY': str(directory / 'client-plugins'),
            'MM_FILESETTINGS_DIRECTORY': str(directory / 'data') + '/',
            'MM_COMPLIANCESETTINGS_DIRECTORY': str(directory / 'data') + '/',
            'MM_BLEVESETTINGS_INDEXDIR': str(directory / 'bleve'),
        }

    def start(self) -> None:
        """Start PostgreSQL and Mattermost and make the chat's administrator, as whom the launcher sends the
        kickoff and the run's skills post."""
        for name in ('', 'data', 'plugins', 'client-plugins'):
            (self.directory / name).mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        self.start_database()
        self.port = free_port()
        command = [str(self.install.mattermost / 'bin/mattermost'), 'server', '--config',
                   str(self.directory / 'config.json')]
        watching, hint = watch_state(str(self.install.mattermost / 'templates')), ''
        if watching == 'no_watchers':
            hint = ('this user has no inotify instance left (fs.inotify.max_user_instances), which Mattermost '
                    'needs for its templates: close a program that watches files, or raise the limit')
            log(hint)
        try:
            self.serve(command, watching != 'no_watches')
        except Failure as error:
            if watching != 'ok' or 'server templates: no space left on device' not in str(error):
                raise Failure(f'{error}\n{hint}' if hint else str(error)) from None
            self.serve(command, False)      # another program took the last watch meanwhile
        self.ensure_administrator()

    def serve(self, command: list[str], watch: bool) -> None:
        """Start Mattermost. It does not start without a watch for its templates: unless `watch`, that is left out."""
        if not watch:
            log('no inotify watch is left for this user: Mattermost runs without watching its files')
            command = [*OWN_PYTHON, str(Path(__file__).with_name('nowatch.py')), '--', *command]
        self.server = Service('mattermost', command, dict(self.environment, **self.settings()),
                              self.run_dir / 'logs/mattermost.log', cwd=self.install.mattermost, grace=30).start()

        def answers() -> bool:
            status, _, _ = http('GET', self.url + '/api/v4/system/ping', timeout=5)
            return status == 200

        wait_until(answers, 180, interval=0.5, what='Mattermost', alive=self.server.running, detail=self.server.describe)

    def login(self, username: str, password: str) -> str | None:
        """A session token of the account, or None when it cannot log in."""
        status, _, headers = http('POST', self.url + '/api/v4/users/login', dict(login_id=username, password=password))
        return headers.get('Token') if status == 200 else None

    def ensure_administrator(self) -> None:
        """Make the administrator: the first account of a new server is that."""
        token = self.login(ADMIN_USER, self.admin_password)
        if token is None:
            status, value, _ = http('POST', self.url + '/api/v4/users', dict(
                username=ADMIN_USER, password=self.admin_password, email=f'{ADMIN_USER}@agensh.local'))
            if status not in (200, 201):
                raise Failure(f'the chat administrator could not be made (HTTP {status}): {str(value)[:300]}')
            token = self.login(ADMIN_USER, self.admin_password)
        if token is None:
            raise Failure('the chat administrator cannot log in')
        status, value, _ = http('GET', self.url + '/api/v4/users/me', None, {'Authorization': 'Bearer ' + token})
        if status != 200 or 'system_admin' not in str((value or {}).get('roles')):
            raise Failure('the chat already had an account before its administrator: it is not a new one')

    def stop(self) -> None:
        """Stop the chat and its database, and remove their data (the next run's are new)."""
        if self.server is not None:
            self.server.stop()
        if self.postgres is not None:
            # A fast shutdown: SIGINT ends the sessions and stops PostgreSQL cleanly.
            if self.postgres.running():
                self.postgres.signal(signal.SIGINT)
            self.postgres.stop()
        if self._own_parent():
            shutil.rmtree(self.cluster, ignore_errors=True)
        for name in ('data', 'plugins', 'client-plugins', 'bleve'):
            shutil.rmtree(self.directory / name, ignore_errors=True)
