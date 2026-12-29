"""A worker generation's files: what its session is configured with, what it leaves behind, and its archive.

A worker (a slot of the team) has a directory of its own in the run's data, and a checkout of the team's
repository as its workspace:

    <slot>/config/   the role (AGENTS.md), the MCP servers (mcp.json), Git's identity and credentials, and what
                     the harness's setup makes of them; written anew for each generation's account
    <slot>/state/    what the router and the session keep for the generation (group-messages/)
    <tmp>            the generation's TMPDIR: a short path the launcher names (a program's sockets must fit one),
                     <slot>/tmp when it names none
    <workspace>      the checkout, where the harness session runs
    <slot>/left/     what a generation left in its checkout that is a repository of its own (a clone, a
                     linked worktree): moved here whole when the generation ends, by the generation's name

The worker's harness runs as the user who launched the team, in the user's own HOME: nothing of the user's
is archived or cleared here, only these directories.
"""
import datetime
import errno
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import uuid
from urllib.parse import urlsplit

from archive import seal, update_manifest
from harness_config import native_sessions, not_a_workers, write_private

# What each generation is configured with from the files the worker's setup wrote (worker_setup.py); Git's
# identity and credentials are written for each account.
TEMPLATES = ('AGENTS.md', 'mcp.json')
GIT_CONFIG = 'gitconfig'
GIT_CREDENTIALS = 'git-credentials'
# A fetch or a clone of the team's repository may take this long.
GIT_NETWORK_SECONDS = 1800
# What a checkout's own configuration does not carry from one holder to the next: where it fetches from and
# pushes to, how addresses are rewritten, credentials and request headers, who commits and how it is signed,
# other files to read, and the programs Git would start. A copy of the user's checkout (`agensh start
# --workspace-from`) has the user's remotes, and a push URL among them would take a worker's `git push origin`
# to the user's own server; a retired worker may have left its name, a remote or a signing key.
DROPPED_SECTIONS = ('remote', 'branch', 'url', 'credential', 'http', 'user', 'author', 'committer', 'gpg',
                    'include', 'includeif', 'filter', 'diff', 'merge', 'alias', 'pager', 'difftool', 'mergetool',
                    'sequence', 'lfs')
DROPPED_KEYS = ('core.sshcommand', 'core.askpass', 'core.fsmonitor', 'commit.gpgsign', 'tag.gpgsign',
                'push.recursesubmodules', 'submodule.recurse', 'core.hookspath', 'core.pager', 'core.editor',
                'core.gitproxy', 'core.attributesfile', 'core.alternaterefscommand', 'uploadpack.packobjectshook')
# How many entries that could not be archived, or removed, a generation's manifest names one by one.
NAMED_ENTRIES = 200


class Output:
    """The archive's own file. What fails in writing it (a full disk) is remembered: it is no fault of the file that was
    being read, which would be left out and then removed."""

    def __init__(self, path):
        self.stream, self.error = open(path, 'wb'), None

    def write(self, data):
        try:
            return self.stream.write(data)
        except OSError as error:
            self.error = error
            raise

    def flush(self):
        self.stream.flush()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stream.close()


class Unreachable(Exception):
    """The team's repository could not be reached (its Gitea does not answer): nothing is wrong with the
    worker's checkout, and the next connection tries again."""


class TurnState:
    def __init__(self, slot_dir, workspace, archive, harness, keep_ignored=False, tmp=None):
        self.slot = Path(slot_dir).resolve()
        self.config_root = self.slot / 'config'
        self.state = self.slot / 'state'
        self.tmp = Path(tmp).resolve() if tmp else self.slot / 'tmp'
        self.workspace = Path(workspace).resolve()
        self.archive = Path(archive).resolve()
        self.harness = harness
        # Ignored files a task's environment installed in its repository, such as dependencies, survive cleanup.
        self.keep_ignored = keep_ignored
        for path in (self.slot, self.workspace):
            if self.archive == path or self.archive.is_relative_to(path) or path.is_relative_to(self.archive):
                raise ValueError('trajectory archive must be outside the worker state and workspace')
        if self.workspace == self.slot or self.workspace.is_relative_to(self.slot) \
                or self.slot.is_relative_to(self.workspace):
            raise ValueError("the workspace must be outside the worker's own directory")
        self.archive.mkdir(parents=True, exist_ok=True)
        self.archive.chmod(0o700)
        for path in (self.config_root, self.state, self.state / 'group-messages'):
            path.mkdir(parents=True, exist_ok=True)
        self.tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
        # What a generation leaves in its checkout that is a repository of its own goes here (_set_aside).
        self.left = self.slot / 'left'
        self.active = None
        # The native sessions of the open generation, by the ids the harness gave them (the bridge notes them).
        self.sessions = set()
        self.unarchived = []
        # What of a generation's own directories could not be emptied and was set aside.
        self.unremoved = []
        self.unnamed = 0
        # The repositories of their own that the generation left in its checkout (clones, linked worktrees),
        # and whether Git could read the checkout when it was archived.
        self.nested = []
        self.kept_in_place = []
        self.unread = False
        self.templates = {}
        for name in TEMPLATES:
            path = self.config_root / name
            if path.is_file() and not path.is_symlink():
                self.templates[name] = (path.read_bytes(), path.stat().st_mode & 0o777)

    # ---- generations
    def begin(self):
        if self.active is not None:
            raise RuntimeError('previous turn has not been archived and cleaned')
        name = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ-') + uuid.uuid4().hex[:8]
        turn = self.archive / name
        turn.mkdir(mode=0o700)
        try:
            update_manifest(turn, status='running', started_at=name)
        except BaseException:
            # A generation that could not be recorded (a disk that is full for a moment) has not begun: the
            # next connection begins one, and nothing is left that would be taken for an unfinished one.
            for entry in (turn / 'manifest.json', turn):
                try:
                    entry.rmdir() if entry.is_dir() else entry.unlink()
                except OSError:
                    pass
            raise
        self.active = turn
        self.sessions = set()
        self._own_tmp()
        return turn

    def _own_tmp(self):
        """The generation's temporary directory, made again when a worker removed it (`rm -rf "$TMPDIR"`)."""
        try:
            self.tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            sys.stderr.write(f'[worker-session] {self.tmp} could not be made: {error}\n')

    def adopt(self, turn):
        """Continue a generation whose bridge stopped without ending it, such as after a crash."""
        if self.active is not None:
            raise RuntimeError('previous turn has not been archived and cleaned')
        turn = Path(turn).resolve()
        if turn.parent != self.archive or not (turn / 'manifest.json').is_file():
            raise ValueError('only a generation in this archive can be continued')
        manifest = json.loads((turn / 'manifest.json').read_text())
        if manifest.get('status') != 'running':
            raise ValueError('only a running generation can be continued')
        self.active = turn
        self.sessions = set(manifest.get('sessions') or [])
        self._own_tmp()
        return turn

    def supersede(self, turn):
        """Generations an earlier bridge did not finish are interrupted: `turn`, which archives the
        state they left behind, stands for them when archives are verified."""
        for path in self.archive.glob('*/manifest.json'):
            if path.parent == turn or path.parent.name == 'shutdown':
                continue
            try:
                status = json.loads(path.read_text()).get('status')
            except (OSError, ValueError, AttributeError):
                # A record that cannot be read is left for the archive check to report.
                continue
            if status not in ('complete', 'interrupted'):
                update_manifest(path.parent, status='interrupted', superseded_by=turn.name)

    def note_session(self, identifier):
        """Remember a native session of the open generation, so that its record is archived with it."""
        if self.active is not None and identifier and identifier not in self.sessions:
            self.sessions.add(str(identifier))
            try:
                update_manifest(self.active, sessions=sorted(self.sessions))
            except OSError:
                pass

    # ---- the generation's account
    def git_environment(self):
        """The environment of Git as the worker: the account's identity and credentials and none of the user's,
        on the repository Git is run in."""
        env = {key: value for key, value in os.environ.items() if not not_a_workers(key)}
        return dict(env, GIT_CONFIG_GLOBAL=str(self.config_root / GIT_CONFIG), GIT_TERMINAL_PROMPT='0')

    def configure_identity(self, identity, gitea_host, coordination=None):
        """Write the generation's configuration: the role and the MCP servers as the worker's setup rendered
        them, with this account's name and credentials, and Git's identity for the account."""
        worker, username = identity['worker'], identity['username']
        for name, (original, mode) in self.templates.items():
            if name == 'AGENTS.md':
                prompt = original.decode().replace('You are ' + worker + '.', 'You are ' + username + '.')
                for variable, key in (('MM_TEAM_ID', 'team_id'), ('TASK_CHANNEL_ID', 'channel_id'),
                                      ('TEAM_WORKERS', 'workers'), ('LAST_WORKER', 'last_worker')):
                    value = (coordination or {}).get(key)
                    if value:
                        prompt = prompt.replace('${' + variable + '}', str(value))
                content = prompt
            else:
                config = json.loads(original)
                servers = config['mcpServers']
                if 'gitea' in servers:
                    servers['gitea']['env']['GITEA_ACCESS_TOKEN'] = identity['gitea_token']
                if 'mattermost' in servers:
                    servers['mattermost']['env']['MATTERMOST_TOKEN'] = identity['mattermost_token']
                content = json.dumps(config, indent=2) + '\n'
            write_private(self.config_root / name, content, mode)
        host = urlsplit(gitea_host)
        credentials = self.config_root / GIT_CREDENTIALS
        write_private(credentials, f'{host.scheme}://{username}:{identity["gitea_token"]}@{host.netloc}\n')
        # The empty `helper` below leaves out the helpers of the system's configuration. The other is read twice,
        # by Git as a value and by a shell as a command: the path is quoted for the shell, and the whole for Git.
        helper = 'store --file ' + shlex.quote(str(credentials))
        quoted = '"' + helper.replace('\\', '\\\\').replace('"', '\\"') + '"'
        write_private(self.config_root / GIT_CONFIG, '\n'.join((
            '[user]', f'    name = {username}', f'    email = {username}@agensh.local',
            '[credential]', '    helper =', f'    helper = {quoted}',
            '[init]', '    defaultBranch = main',
            '[safe]', '    directory = *',
            '[commit]', '    gpgsign = false',
            '[tag]', '    gpgsign = false',
            # The team's repository holds no LFS objects: with the filter of the system's configuration a clone
            # would fail for want of them. Without it a file under LFS is its pointer file.
            '[filter "lfs"]', '    clean =', '    smudge =', '    process =', '    required = false',
            '[advice]', '    detachedHead = false', '')))

    # ---- the workspace
    def is_repository(self):
        try:
            root = self._git('rev-parse', '--show-toplevel', capture=True,
                             stderr=subprocess.DEVNULL).stdout.decode().strip()
        except (subprocess.SubprocessError, OSError):
            return False
        return bool(root) and Path(root).resolve() == self.workspace

    def refresh_repository(self, gitea_host, org, repo='main'):
        """Open the generation on the team's current main, with its newly installed credentials: a first
        session's workspace is cloned, a later one's fetched and reset.

        A checkout that Git cannot take there (an index or objects that cannot be read, a branch that stands
        in main's way) is kept beside the workspace as it is, and the workspace is cloned anew. Unreachable is
        raised when it is the team's repository that does not answer."""
        remote = gitea_host.rstrip('/') + '/' + org + '/' + repo + '.git'
        self._own_tmp()
        if self.is_repository():
            try:
                self._refresh(remote)
                return
            except (subprocess.SubprocessError, OSError) as error:
                if not self._reachable(remote):
                    raise Unreachable(f'the team\'s repository at {gitea_host} does not answer') from None
                self._aside(f'it could not be taken to the team\'s main ({self._step(error)})')
        elif self.workspace.exists() and any(self.workspace.iterdir()):
            # A worker removed its .git, say.
            self._aside('it was no checkout')
        self.workspace.parent.mkdir(parents=True, exist_ok=True)
        if self.workspace.exists():
            self.workspace.rmdir()
        try:
            subprocess.run(['git', 'clone', '--quiet', '--branch', 'main', remote, str(self.workspace)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           env=self.git_environment(), timeout=GIT_NETWORK_SECONDS)
        except (subprocess.SubprocessError, OSError):
            if not self._reachable(remote):
                raise Unreachable(f'the team\'s repository at {gitea_host} does not answer') from None
            raise

    def _refresh(self, remote):
        """Take an existing checkout to the team's main, as the next holder's."""
        self._unlock()
        # Before the files are taken back to what is committed: that would run the filters the configuration
        # names.
        self._own_configuration()
        self._settle()
        try:
            self._git('remote', 'add', 'origin', remote, stderr=subprocess.DEVNULL)
        except subprocess.CalledProcessError:
            self._git('remote', 'set-url', 'origin', remote)
        self._git('fetch', '--quiet', 'origin', '+refs/heads/main:refs/remotes/origin/main', timeout=GIT_NETWORK_SECONDS)
        # The retired worker may have left main checked out in a linked worktree, which Git
        # 2.44 and later would not move from here without being told.
        self._git('checkout', '--quiet', '--ignore-other-worktrees', '-B', 'main', 'refs/remotes/origin/main')

    @staticmethod
    def _step(error):
        """Which Git command of a refresh failed, without its arguments."""
        command = getattr(error, 'cmd', None)
        if isinstance(command, (list, tuple)) and '-C' in command and len(command) > command.index('-C') + 2:
            return f'git {command[command.index("-C") + 2]} failed'
        return type(error).__name__

    def _reachable(self, remote):
        """Whether the team's repository answers, asked from outside the checkout."""
        try:
            return subprocess.run(['git', 'ls-remote', '--quiet', remote, 'refs/heads/main'], cwd='/',
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.git_environment(),
                                  timeout=120).returncode == 0
        except (subprocess.SubprocessError, OSError):
            return False

    def _aside(self, reason):
        """Keep the workspace as it is beside its place, for whoever looks into the run, and leave the place
        empty for a new clone."""
        aside = self.workspace.with_name(f'{self.workspace.name}.{uuid.uuid4().hex[:8]}.aside')
        os.replace(self.workspace, aside)
        sys.stderr.write(f'[worker-session] {self.workspace}: {reason}; kept as {aside.name}, and cloned anew\n')

    def _settle(self):
        """End what a Git command of the last holder left half done (a rebase stopped on a conflict, a patch
        series, a pick, a merge, a bisection) and take the files back to what is committed: the next holder
        starts on main with none of it."""
        for arguments in (('rebase', '--quit'), ('am', '--quit'), ('cherry-pick', '--quit'), ('revert', '--quit'),
                          ('merge', '--quit')):
            self._git(*arguments, check=False, stderr=subprocess.DEVNULL)
        # What it told Git not to look at (a sparse checkout, single files) would stay missing or as it left it.
        if self._git('config', '--type=bool', '--get', 'core.sparseCheckout', capture=True, check=False).stdout.strip() == b'true':
            self._git('sparse-checkout', 'disable', check=False, stderr=subprocess.DEVNULL)
        files = self._git('ls-files', '-v', '-z', capture=True, check=False, stderr=subprocess.DEVNULL).stdout or b''
        if any(entry[:1] == b'S' or entry[:1].islower() for entry in files.split(b'\0')):
            self._git('read-tree', 'HEAD', check=False, stderr=subprocess.DEVNULL)
            self._git('update-index', '-q', '--refresh', check=False)
        self._git('reset', '--hard')
        self._git('bisect', 'reset', check=False, stderr=subprocess.DEVNULL)

    def _own_configuration(self):
        """Take out of the checkout's own configuration what is not the next holder's (DROPPED_SECTIONS),
        and out of the configuration of every submodule in it. A submodule is left without a remote (`git
        submodule sync` gives it the address the repository names)."""
        self._drop_configuration(['--local'])
        for config in self._submodule_configurations():
            self._drop_configuration(['--file', str(config)], check=False)

    def _drop_configuration(self, scope, check=True):
        try:
            listed = self._git('config', *scope, '--name-only', '--list', '-z', capture=True, check=check,
                               stderr=subprocess.DEVNULL).stdout
        except subprocess.TimeoutExpired:
            if check:
                raise
            return
        for name in dict.fromkeys(os.fsdecode(name) for name in (listed or b'').split(b'\0') if name):
            if name.split('.', 1)[0].lower() in DROPPED_SECTIONS or name.lower() in DROPPED_KEYS:
                self._git('config', *scope, '--unset-all', name, check=False, stderr=subprocess.DEVNULL)

    def _submodule_configurations(self):
        """The configuration files of the submodules' repositories: the ones the checkout's own repository
        keeps (.git/modules, at any depth), and the ones that are still in their submodule's directory."""
        found = []
        try:
            top = Path(self._git('rev-parse', '--absolute-git-dir', capture=True,
                                 stderr=subprocess.DEVNULL).stdout.decode().strip())
        except (subprocess.SubprocessError, OSError):
            return found
        pending = [top / 'modules']
        while pending and len(found) < 10000:
            directory = pending.pop()
            try:
                entries = sorted(entry for entry in directory.iterdir() if entry.is_dir() and not entry.is_symlink())
            except OSError:
                continue
            for entry in entries:
                if (entry / 'HEAD').is_file() and (entry / 'config').is_file():
                    # A submodule's repository: its own submodules are below its `modules`.
                    found.append(entry / 'config')
                    pending.append(entry / 'modules')
                else:
                    pending.append(entry)              # a part of a submodule's name (modules/vendor/lib)
        # Checked-out submodules whose repository is in their own directory (added from a clone that was there).
        listed = self._git('submodule', '--quiet', 'foreach', '--recursive', 'git rev-parse --absolute-git-dir',
                           capture=True, check=False, stderr=subprocess.DEVNULL, timeout=600).stdout or b''
        for line in listed.decode(errors='replace').splitlines():
            config = Path(line.strip()) / 'config'
            if line.strip() and config.is_file() and config not in found:
                found.append(config)
        return found

    def _unlock(self):
        """Remove the lock files of the checkout's repository. No worker process is left when a
        generation is refreshed, so a lock is what a Git process held when it was killed, and it
        would fail every Git command here, for every connection of the replacement."""
        directories = set()
        for option in ('--absolute-git-dir', '--git-common-dir'):
            try:
                found = self._git('rev-parse', option, capture=True, stderr=subprocess.DEVNULL).stdout.decode().strip()
            except subprocess.CalledProcessError:
                continue
            if found:
                directories.add(str((self.workspace / found).resolve()))
        for directory in sorted(directories):
            subprocess.run(['find', directory, '-xdev', '-name', '*.lock', '-type', 'f', '-delete'],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)

    # ---- the end of a generation
    def finish(self, turn, reason):
        if turn != self.active:
            raise RuntimeError('turn does not own the active state')
        try:
            self._finish(turn, reason)
        except Exception as error:
            # Keep the unclean state blocked, but do not leave a failed refresh
            # looking like a running native session. Avoid logging credentials
            # that could be embedded in a failing Git command's arguments.
            update_manifest(turn, status='failed', reason=reason,
                            error_type=type(error).__name__)
            raise

    def _finish(self, turn, reason):
        # Commit the archive before removing anything. A failure leaves active
        # set, so the bridge cannot admit another session into unclean state.
        temp = turn / 'state.tar.gz.tmp'
        recorded = json.loads((turn / 'manifest.json').read_text())
        if recorded.get('sha256') and (turn / 'state.tar.gz').is_file() and not temp.exists():
            # An earlier attempt sealed the whole state and failed while cleaning up. Archiving
            # again would replace that archive with what the cleanup left.
            reason = recorded.get('reason', reason)
            self.unread = any(isinstance(entry, dict) and entry.get('entry') == 'workspace'
                              for entry in recorded.get('unarchived') or [])
            # Repositories of their own may still be in the checkout, and this object may know none of them.
            self.unarchived = [entry for entry in recorded.get('unarchived') or [] if isinstance(entry, dict)]
            self.nested = [] if self.unread or not self.is_repository() else self._nested()
        else:
            repository = self.is_repository()
            update_manifest(turn, repository=dict(path=str(self.workspace), head=self._head()) if repository else None)
            self.unarchived, self.unnamed, self.nested, self.unread = [], 0, [], False
            with Output(temp) as self.output, \
                    tarfile.open(temp, 'w:gz', fileobj=self.output, dereference=False, compresslevel=1) as bundle:
                for child in sorted(self.state.iterdir()):
                    self._add(bundle, child, 'state/' + child.name)
                # The role as this generation's account had it. The other files of its configuration hold
                # the account's credentials, or are made from this one.
                role = self.config_root / 'AGENTS.md'
                if role.is_file():
                    self._add(bundle, role, 'config/AGENTS.md')
                self._archive_workspace(bundle, repository)
                # The harness keeps its own record of a session where it keeps the user's; a copy goes here.
                for index, path in enumerate(native_sessions(self.harness, sorted(self.sessions))):
                    self._add(bundle, path, f'sessions/{index}-{path.name}')
            if self.unnamed:
                self.unarchived.append(dict(entry='(more)', reason=f'{self.unnamed} more entries were not archived'))
            if self.unarchived:
                update_manifest(turn, unarchived=self.unarchived)
            seal(turn, temp, status='archived', reason=reason)
        self._set_aside(turn)
        # The router keeps writing into group-messages: its records go, the directory stays.
        self.unremoved = []
        self._clear(self.state, inner=('group-messages',))
        self._clear(self.tmp)
        self._own_tmp()
        if self.unremoved:
            update_manifest(turn, unremoved=self.unremoved)
        self._clean_workspace()
        for name, (original, mode) in self.templates.items():
            write_private(self.config_root / name, original.decode(), mode)
        for name in (GIT_CONFIG, GIT_CREDENTIALS):
            (self.config_root / name).unlink(missing_ok=True)
        update_manifest(turn, status='complete', reason=reason,
                        finished_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        **({'error_type': None} if recorded.get('error_type') else {}))
        self.active = None
        self.sessions = set()

    @staticmethod
    def _remove(path):
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
            return
        # A worker's tests can leave a tree deeper than Python recurses or longer than a path may be;
        # rm removes it relative to each directory.
        try:
            TurnState._run(['rm', '-rf', '--', str(path)])
        except RuntimeError:
            # A directory left without write permission keeps rm out of it (Go's module cache is such a
            # tree): made writable, it goes.
            subprocess.run(['chmod', '-R', 'u+rwX', '--', str(path)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=1800)
            TurnState._run(['rm', '-rf', '--', str(path)])

    def _clear(self, directory, inner=()):
        """Empty a directory of the generation's own; the directories in it named by `inner` stay, emptied.
        Where something cannot be removed even so (another user's files, which a container the worker ran can
        leave), the directory is set aside whole, named in the generation's manifest, and an empty one takes
        its place."""
        if not directory.is_dir():
            return
        try:
            for child in directory.iterdir():
                if child.name in inner and child.is_dir() and not child.is_symlink():
                    self._clear_directory(child)
                else:
                    self._remove(child)
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            aside = directory.with_name(f'{directory.name}.left-{uuid.uuid4().hex[:8]}')
            os.replace(directory, aside)
            directory.mkdir(mode=0o700)
            for name in inner:
                (directory / name).mkdir()
            self.unremoved.append(dict(entry=str(aside), reason=str(error)[-300:]))
            sys.stderr.write(f'[worker-session] {directory} could not be emptied; set aside as {aside.name}\n')

    @staticmethod
    def _run(command):
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
        if done.returncode != 0:
            raise RuntimeError(f'{command[0]} exited {done.returncode}: '
                               + done.stderr.decode(errors='replace').strip()[-300:])
        return done.stdout

    @staticmethod
    def _clear_directory(path):
        if not path.is_dir():
            return
        for child in path.iterdir():
            TurnState._remove(child)

    def _add(self, bundle, path, arcname):
        """Archive an entry and all that is below it, one entry at a time. What cannot be archived is named in
        the manifest and left out; the cleanup after removes it with the rest."""
        pending = [(Path(path), arcname)]
        while pending:
            path, arcname = pending.pop()
            try:
                bundle.add(path, arcname=arcname, recursive=False)
                if path.is_dir() and not path.is_symlink():
                    # The last pushed is the next archived: in reverse, so that entries go in by name.
                    pending.extend((path / name, f'{arcname}/{name}') for name in sorted(os.listdir(path), reverse=True))
            except UnicodeError:
                self._unarchived(arcname, 'a name in it cannot be archived')
            except FileNotFoundError:
                self._unarchived(arcname, 'it went away while it was archived')
            except OSError as error:
                if self.output.error is not None:
                    raise
                self._unarchived(arcname, {errno.ENAMETOOLONG: 'its path is too long',
                                           errno.EACCES: 'it cannot be read (permission denied)',
                                           errno.EPERM: 'it cannot be read (not permitted)'}.get(
                                               error.errno, f'it cannot be read ({os.strerror(error.errno or 0)})'))

    def _unarchived(self, arcname, reason):
        if len(self.unarchived) < NAMED_ENTRIES:
            self.unarchived.append(dict(entry=os.fsencode(arcname).decode('utf-8', 'replace'), reason=reason))
        else:
            self.unnamed += 1

    def _archive_workspace(self, bundle, repository):
        """What the generation left in its workspace beyond the team's repository: the tracked changes it
        did not commit, as a patch, and its untracked files that Git does not ignore. Commits and branches
        it did not push stay in the checkout, which is kept; their names go in the archive."""
        if not repository:
            if self.workspace.is_dir():
                for child in sorted(self.workspace.iterdir()):
                    self._add(bundle, child, 'workspace/' + child.name)
            return
        # The patch is Git's own, whatever the environment or the checkout's configuration has in its place.
        diff = ('diff', '--no-ext-diff', '--no-textconv', '--no-color', '--binary')
        try:
            if self._head():
                patch = self._git(*diff, 'HEAD', capture=True).stdout
            else:
                patch = (self._git(*diff, '--cached', capture=True).stdout
                         + self._git(*diff, capture=True).stdout)
            names = self._git('ls-files', '--others', '--exclude-standard', '-z', capture=True).stdout
            refs = self._git('for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads', capture=True).stdout
        except (subprocess.SubprocessError, OSError) as error:
            # A repository Git cannot read is left as it is (_clean_workspace), and the next generation's refresh
            # keeps it aside.
            self.unread = True
            self.unarchived.append(dict(entry='workspace', reason=f'git could not read it ({type(error).__name__}): '
                                                                   'it is left as it is'))
            return
        for name, data in (('workspace.patch', patch), ('workspace-branches.txt', refs)):
            if data:
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                bundle.addfile(entry, io.BytesIO(data))
        for name in names.split(b'\0'):
            if name:
                path = self.workspace / os.fsdecode(name)
                if path.is_symlink() or not path.is_dir():
                    self._add(bundle, path, 'workspace/' + os.fsdecode(name))
                else:
                    # A repository of its own inside the checkout (a clone, a linked worktree), which Git
                    # lists as one entry and does not look into: kept whole once the archive is sealed.
                    self.nested.append(os.fsdecode(name).rstrip('/'))

    def _nested(self):
        """The repositories of their own in the checkout that Git does not ignore, as Git lists them: an
        untracked entry that is a directory."""
        try:
            names = self._git('ls-files', '--others', '--exclude-standard', '-z', capture=True,
                              stderr=subprocess.DEVNULL).stdout
        except (subprocess.SubprocessError, OSError):
            return []
        found = []
        for name in names.split(b'\0'):
            path = self.workspace / os.fsdecode(name)
            if name and path.is_dir() and not path.is_symlink():
                found.append(os.fsdecode(name).rstrip('/'))
        return found

    def _set_aside(self, turn):
        """Move the repositories of their own that the generation left in its checkout to
        <slot>/left/<generation>/, whole, with their commits and uncommitted changes. One that cannot be moved
        is named and left where it is. The manifest has where they go before any is moved, so that an attempt
        that ends in between loses no record."""
        self.kept_in_place = []
        if not self.nested:
            return
        earlier = [entry for entry in json.loads((turn / 'manifest.json').read_text()).get('set_aside') or []
                   if isinstance(entry, dict)]
        moves = [(name, self.workspace / name, self.left / turn.name / name) for name in self.nested]
        update_manifest(turn, set_aside=earlier + [dict(entry='workspace/' + name, kept=str(target))
                                                   for name, _, target in moves])
        failed = []
        for name, source, target in moves:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)
                # A linked worktree names its repository, and that one names it.
                self._git('worktree', 'repair', str(target), check=False, stderr=subprocess.DEVNULL)
            except OSError as error:
                failed.append(name)
                self._unarchived('workspace/' + name, 'a repository of its own that could not be set aside '
                                 f'({os.strerror(error.errno or 0)}): it is left where it is')
        self.nested, self.kept_in_place = [], failed
        if failed:
            update_manifest(turn, unarchived=self.unarchived,
                            set_aside=earlier + [dict(entry='workspace/' + name, kept=str(target))
                                                 for name, _, target in moves if name not in failed])

    def _git(self, *args, capture=False, stderr=None, timeout=120, check=True):
        # No hook and no file-system monitor may act for the worker or outlive the generation, and the submodules
        # a worker made are not acted on.
        return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
                               '-c', 'submodule.recurse=false', '-C', str(self.workspace), *args],
                              check=check, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=stderr, env=self.git_environment(), timeout=timeout)

    def _head(self):
        try:
            return self._git('rev-parse', '--verify', '--quiet', 'HEAD', capture=True).stdout.decode().strip()
        except subprocess.CalledProcessError:
            return None

    def _clean_workspace(self):
        # Keep tracked code and Git metadata. Remove scratch files and ignored
        # or untracked memory/build records: the next generation starts from the team's main.
        if not self.is_repository():
            try:
                self._clear_directory(self.workspace)
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                sys.stderr.write(f'[worker-session] {self.workspace} was not emptied: {type(error).__name__}\n')
            return
        if self.unread:
            sys.stderr.write(f'[worker-session] {self.workspace} was not archived and is left as it is\n')
            return
        try:
            # With the ignored files goes a repository of its own among them (a build's clone, a package
            # manager's), which Git removes only when told twice; one that could not be set aside stays. Git
            # takes its name for a pattern: what has a meaning there is escaped.
            kept = [word for name in self.kept_in_place
                    for word in ('-e', '/' + re.sub(r'[\\*?\[ ]', r'\\\g<0>', name))]
            self._git('clean', '-fd' if self.keep_ignored else '-ffdx', *kept)
            # A linked worktree that was set aside is no longer where the repository has it on record.
            self._git('worktree', 'prune', check=False, stderr=subprocess.DEVNULL)
        except (subprocess.SubprocessError, OSError) as error:
            # What cannot be removed stays; the next generation starts all the same.
            sys.stderr.write(f'[worker-session] git clean failed in {self.workspace}: {type(error).__name__}\n')
