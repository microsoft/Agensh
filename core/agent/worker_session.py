"""Owned worker session filesystem lifecycle; upstream harnesses stay intact."""
import datetime
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import uuid
from urllib.parse import urlsplit
from archive import open_directory, update_manifest, seal


def own_directory(path, uid, gid, mode=0o700):
    """Make `path` a directory of the worker's, creating it if it is missing.

    The worker can write beside it, so it is reached without following links, and a link or a
    file in its place is an error rather than something whose target changes owner."""
    path = Path(path)
    parent = open_directory(path.parent)
    try:
        try:
            os.mkdir(path.name, mode, dir_fd=parent)
        except FileExistsError:
            pass
        descriptor = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            os.fchown(descriptor, uid, gid)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


class TurnState:
    def __init__(self, home, workspace, archive, uid, gid, copilot_home=None, state_root=None, scratch_dirs=(),
                 config_root=None, keep_ignored=False):
        self.home, self.workspace, self.archive = map(lambda p: Path(p).resolve(), (home, workspace, archive))
        self.native = Path(copilot_home).resolve() if copilot_home else self.home / '.copilot'
        self.state_root = Path(state_root).resolve() if state_root else self.home
        # The worker's role prompt and MCP config. A task repository used as the workspace
        # keeps them elsewhere, so a task repository's own AGENTS.md is never rewritten.
        self.config_root = Path(config_root).resolve() if config_root else self.workspace
        # Ignored files a task image installed in its repository, such as dependencies, survive cleanup.
        self.keep_ignored = keep_ignored
        self.scratch_dirs = tuple(Path(p) for p in scratch_dirs)
        if not self.home.is_relative_to(self.state_root):
            raise ValueError('HOME must be inside the agent state root')
        for path in (self.home, self.workspace, self.native, self.state_root, self.config_root):
            if self.archive == path or self.archive.is_relative_to(path) or path.is_relative_to(self.archive):
                raise ValueError('trajectory archive must be outside agent state and workspace')
        self.uid, self.gid = uid, gid
        self.archive.mkdir(parents=True, exist_ok=True)
        os.chown(self.archive, os.geteuid(), os.getegid())
        self.archive.chmod(0o700)
        self.active = None
        # Links the entrypoint made in HOME, such as a task image's toolchain caches.
        self.links = {path: os.readlink(path) for path in self.home.iterdir() if path.is_symlink()}
        self.bootstrap = {}
        for root, names in ((self.home, ('.gitconfig', '.git-credentials')),
                            (self.config_root, ('AGENTS.md', 'CLAUDE.md', '.mcp.json'))):
            for name in names:
                path = root / name
                if path.is_file() and not path.is_symlink():
                    self.bootstrap[path] = (root, path.read_bytes(), path.stat().st_mode & 0o777)

    def begin(self):
        if self.active is not None:
            raise RuntimeError('previous turn has not been archived and cleaned')
        name = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ-') + uuid.uuid4().hex[:8]
        turn = self.archive / name
        turn.mkdir(mode=0o700)
        self.active = turn
        update_manifest(turn, status='running', started_at=name)
        return turn

    def adopt(self, turn):
        """Continue a generation whose bridge stopped without ending it, such as after a crash."""
        if self.active is not None:
            raise RuntimeError('previous turn has not been archived and cleaned')
        turn = Path(turn).resolve()
        if turn.parent != self.archive or not (turn / 'manifest.json').is_file():
            raise ValueError('only a generation in this archive can be continued')
        if json.loads((turn / 'manifest.json').read_text()).get('status') != 'running':
            raise ValueError('only a running generation can be continued')
        self.active = turn
        return turn

    def supersede(self, turn):
        """Generations an earlier bridge did not finish are interrupted: `turn`, which archives the
        state they left behind, stands for them when archives are verified."""
        for path in self.archive.glob('*/manifest.json'):
            if path.parent == turn or path.resolve() != path:
                continue
            try:
                status = json.loads(path.read_text()).get('status')
            except (OSError, ValueError, AttributeError):
                # A record that cannot be read is left for the archive check to report.
                continue
            if status not in ('complete', 'interrupted'):
                update_manifest(path.parent, status='interrupted', superseded_by=turn.name)

    def _install(self, root, path, content, mode, own_parent=False):
        """Write one of the worker's bootstrap files as its own.

        The worker may have left a link in the file's place or in a directory above it, so the
        directories are entered without following links, and the file is created under an unused
        name and renamed over the old one."""
        *parents, name = path.relative_to(root).parts
        directory = open_directory(root)
        try:
            for part in parents:
                try:
                    os.mkdir(part, 0o755, dir_fd=directory)
                    made = True
                except FileExistsError:
                    made = False
                entered = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = entered
                if made:
                    os.fchown(directory, self.uid, self.gid)
            temporary = f'.{name}.{uuid.uuid4().hex[:8]}.tmp'
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                                 dir_fd=directory)
            try:
                with os.fdopen(descriptor, 'wb') as output:
                    output.write(content)
                    output.flush()
                    os.fchmod(output.fileno(), mode)
                    os.fchown(output.fileno(), self.uid, self.gid)
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
                raise
            if own_parent:
                os.fchown(directory, self.uid, self.gid)
        finally:
            os.close(directory)

    def configure_identity(self, identity, gitea_host, coordination=None):
        """Restore the original instructions with this session's account credentials."""
        worker, username = identity['worker'], identity['username']
        for path, (root, original, mode) in self.bootstrap.items():
            content = original
            if path.name in ('AGENTS.md', 'CLAUDE.md'):
                prompt = original.decode().replace('You are ' + worker + '.',
                    'You are ' + username + '.')
                for variable, key in (('MM_TEAM_ID', 'team_id'), ('TASK_CHANNEL_ID', 'channel_id')):
                    value = (coordination or {}).get(key)
                    if value:
                        prompt = prompt.replace('${' + variable + '}', value)
                content = prompt.encode()
            elif path.name == '.mcp.json':
                config = json.loads(original)
                servers = config['mcpServers']
                if 'gitea' in servers:
                    servers['gitea']['env']['GITEA_ACCESS_TOKEN'] = identity['gitea_token']
                if 'mattermost' in servers:
                    servers['mattermost']['env']['MATTERMOST_TOKEN'] = identity['mattermost_token']
                content = (json.dumps(config, indent=2) + '\n').encode()
            elif path.name == '.git-credentials':
                host = urlsplit(gitea_host)
                content = f'{host.scheme}://{username}:{identity["gitea_token"]}@{host.netloc}\n'.encode()
            elif path.name == '.gitconfig':
                content = original.decode().replace(worker, username).encode()
            self._install(root, path, content, mode)

    def refresh_repository(self, gitea_host, org, repo='main'):
        """Open the new worker on current main, using its newly installed credentials."""
        remote = gitea_host.rstrip('/') + '/' + org + '/' + repo + '.git'
        target = urlsplit(remote)
        repositories = []
        found = self._repositories()
        for checkout in found:
            try:
                origin = urlsplit(self._git(checkout, 'remote', 'get-url', 'origin', capture=True).stdout.decode().strip())
            except subprocess.CalledProcessError:
                continue
            if (origin.hostname, origin.port, origin.path.removesuffix('.git')) == (
                    target.hostname, target.port, target.path.removesuffix('.git')):
                repositories.append(checkout)
        if not repositories:
            # The predecessor pointed origin elsewhere: the checkout where the team's repository is kept (the
            # workspace itself, or the repository's directory in it) is the team's whatever its origin says.
            places = {self.workspace.resolve(), (self.workspace / repo).resolve()}
            repositories = [checkout for checkout in found if checkout.resolve() in places]
        if not repositories:
            self._git(self.workspace, 'clone', '--branch', 'main', remote, repo)
            repositories.append(self.workspace / repo)
        for checkout in repositories:
            self._unlock(checkout)
            # A clone may embed the retired account's credentials in its URL.
            self._git(checkout, 'remote', 'set-url', 'origin', remote)
            self._git(checkout, 'fetch', 'origin', '+refs/heads/main:refs/remotes/origin/main')
            self._git(checkout, 'reset', '--hard')
            # The retired worker may have left main checked out in a linked worktree, which Git
            # 2.44 and later would not move from here without being told.
            self._git(checkout, 'checkout', '--ignore-other-worktrees', '-B', 'main', 'refs/remotes/origin/main')

    def _unlock(self, checkout):
        """Remove the lock files of a checkout's repository. No worker process is left when a
        generation is refreshed, so a lock is what a Git process held when it was killed, and it
        would fail every Git command here, for every connection of the replacement."""
        directories = set()
        for option in ('--absolute-git-dir', '--git-common-dir'):
            try:
                found = self._git(checkout, 'rev-parse', option, capture=True,
                                  stderr=subprocess.DEVNULL).stdout.decode().strip()
            except subprocess.CalledProcessError:
                continue
            if found:
                directories.add(str((Path(checkout) / found).resolve()))
        for directory in sorted(directories):
            # As the worker, like every Git command here: the repository is its own.
            subprocess.run(['find', directory, '-xdev', '-name', '*.lock', '-type', 'f', '-delete'],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           user=self.uid, group=self.gid, timeout=120)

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
        for path in (self.home, self.workspace, self.native, self.state_root, self.config_root, self.archive):
            if path.resolve() != path:
                raise ValueError('state path changed to a symlink; refusing archive or cleanup')
        # Commit the archive before removing anything. A failure leaves active
        # set, so the bridge cannot admit another child into unclean state.
        temp = turn / 'state.tar.gz.tmp'
        repositories = self._repositories()
        recorded = json.loads((turn / 'manifest.json').read_text())
        if recorded.get('sha256') and (turn / 'state.tar.gz').is_file() and not temp.exists():
            # An earlier attempt sealed the whole state and failed while cleaning up. Archiving
            # again would replace that archive with what the cleanup left.
            reason = recorded.get('reason', reason)
        else:
            update_manifest(turn, repositories=[dict(path=str(repo.relative_to(self.workspace)),
                head=self._head(repo))
                for repo in repositories])
            self.unarchived = []
            with tarfile.open(temp, 'w:gz', dereference=False, compresslevel=1) as bundle:
                bundle.add(self.home, arcname='home', recursive=False)
                for child in sorted(self.home.iterdir()):
                    self._add(bundle, child, 'home/' + child.name)
                if self.state_root != self.home:
                    for path in self.state_root.iterdir():
                        if path != self.home:
                            self._add(bundle, path, 'agent-state/' + path.name)
                if not self.native.is_relative_to(self.home) and self.native.exists():
                    self._add(bundle, self.native, 'copilot-state')
                for child in self._config_records():
                    self._add(bundle, child, 'config/' + child.name)
                self._archive_workspace_records(bundle, repositories)
            if self.unarchived:
                update_manifest(turn, unarchived=self.unarchived)
            seal(turn, temp, status='archived', reason=reason)
        # The router bind-mounts this directory rather than the whole HOME.
        # Clear its records while retaining the mount's directory inode.
        messages = self.home / 'group-messages'
        preserve = (messages,) if not messages.is_symlink() and messages.is_dir() else ()
        self._clear_directory(self.home, preserve=preserve)
        if self.state_root != self.home:
            for child in self.state_root.iterdir():
                if child != self.home:
                    self._remove(child)
        if not self.native.is_relative_to(self.home) and self.native.exists():
            self._clear_directory(self.native)
        self._clean_workspace(repositories)
        for child in self._config_records():
            self._remove(child)
        # These paths are explicitly supplied by the container bridge. A
        # filesystem unit test never cleans the host's /tmp or /dev/shm.
        for scratch in self.scratch_dirs:
            for path in self._owned(scratch):
                self._remove(path)
        for path, target in self.links.items():
            path.symlink_to(target)
            os.lchown(path, self.uid, self.gid)
        for path, (root, content, mode) in self.bootstrap.items():
            self._install(root, path, content, mode, own_parent=True)
        for path in (self.home, self.native, *preserve):
            path.mkdir(parents=True, exist_ok=True)
            os.chown(path, self.uid, self.gid, follow_symlinks=False)
        update_manifest(turn, status='complete', reason=reason,
                        finished_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        **({'error_type': None} if recorded.get('error_type') else {}))
        self.active = None

    @staticmethod
    def _remove(path):
        # Never follow a link: in a sticky directory such as /tmp the kernel refuses to
        # resolve a worker's symlink for root (fs.protected_symlinks).
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            # A worker's tests can leave a tree deeper than Python recurses or longer than a path may be;
            # GNU rm removes it relative to each directory.
            TurnState._run(['rm', '-rf', '--one-file-system', '--', str(path)])

    @staticmethod
    def _run(command):
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
        if done.returncode != 0:
            raise RuntimeError(f'{command[0]} exited {done.returncode}: '
                               + done.stderr.decode(errors='replace').strip()[-300:])
        return done.stdout

    def _owned(self, scratch):
        """The worker's entries in a scratch directory: each topmost one it owns, whatever is inside it."""
        if not scratch.is_dir():
            return []
        found = self._run(['find', str(scratch), '-xdev', '-mindepth', '1', '-uid', str(self.uid), '-prune', '-print0'])
        return [Path(os.fsdecode(name)) for name in found.split(b'\0') if name]

    @staticmethod
    def _clear_directory(path, preserve=()):
        for child in path.iterdir():
            if child in preserve:
                TurnState._clear_directory(child)
            else:
                TurnState._remove(child)

    def _config_records(self):
        """What a worker left in the role prompt's directory when it is not in the workspace (DeepSWE's /work):
        cleared with the rest of its local context. The role and its configuration are installed again."""
        root = self.config_root
        if root == self.workspace or root.is_relative_to(self.workspace) or root.is_relative_to(self.home) \
                or root.is_symlink() or not root.is_dir():
            return []
        return sorted(root.iterdir())

    def _repositories(self):
        repositories = []
        # find, not os.walk: a tree a worker left in the workspace can be deeper than Python recurses.
        found = self._run(['find', str(self.workspace), '-xdev', '-name', '.git', '-prune', '-print0'])
        for name in sorted(name for name in found.split(b'\0') if name):
            checkout = Path(os.fsdecode(name)).parent
            # Test inputs can contain dummy .git directories or files.
            # Ask Git for the worktree root, including unborn repositories
            # and linked worktrees, and reject discovery of a parent repo.
            try:
                root = self._git(checkout, 'rev-parse', '--show-toplevel',
                                 capture=True, stderr=subprocess.DEVNULL).stdout.decode().strip()
            except subprocess.CalledProcessError:
                continue
            if Path(root).resolve() == checkout.resolve():
                repositories.append(checkout)
        return repositories

    def _add(self, bundle, path, arcname):
        """Archive an entry. A tree deeper than Python recurses, or with paths longer than the kernel takes,
        is archived as far as it goes and named in the manifest; the cleanup after removes it all the same."""
        try:
            bundle.add(path, arcname=arcname)
        except RecursionError:
            self.unarchived.append(dict(entry=os.fsencode(arcname).decode('utf-8', 'replace'),
                                        reason='deeper than the archive can follow'))
        except UnicodeError:
            self.unarchived.append(dict(entry=os.fsencode(arcname).decode('utf-8', 'replace'),
                                        reason='a name in it cannot be archived'))
        except OSError as error:
            if error.errno != errno.ENAMETOOLONG:
                raise
            self.unarchived.append(dict(entry=os.fsencode(arcname).decode('utf-8', 'replace'),
                                        reason='a path in it is too long'))

    def _archive_workspace_records(self, bundle, repositories):
        # Preserve nonignored untracked files, including unfinished source on a
        # scheduled restart. Tracked code and Git history stay in the checkout;
        # ignored build outputs are disposable and need not inflate every turn.
        for index, repo in enumerate(repositories):
            # Session shutdown can interrupt edits. Save the tracked
            # delta before the next session replaces the checkout with main.
            # A repository Git cannot read (a fixture, a broken one) is named in the manifest instead: one
            # repository must not keep the slot from its next generation.
            try:
                if self._head(repo):
                    patch = self._git(repo, 'diff', '--binary', 'HEAD', capture=True).stdout
                else:
                    patch = (self._git(repo, 'diff', '--binary', '--cached', capture=True).stdout
                             + self._git(repo, 'diff', '--binary', capture=True).stdout)
                names = self._git(repo, 'ls-files', '--others', '--exclude-standard', '-z', capture=True).stdout
            except (subprocess.SubprocessError, OSError) as error:
                self.unarchived.append(dict(entry='workspace/' + str(repo.relative_to(self.workspace)),
                                            reason=f'git could not read it ({type(error).__name__})'))
                continue
            if patch:
                entry = tarfile.TarInfo('workspace-diffs/' + str(index) + '.patch')
                entry.size = len(patch)
                bundle.addfile(entry, io.BytesIO(patch))
            for name in names.split(b'\0'):
                if name:
                    path = repo / os.fsdecode(name)
                    if path.is_symlink() or not path.is_dir():
                        self._add(bundle, path, 'workspace/' + str(path.relative_to(self.workspace)))

        def archive(path):
            if path in repositories:
                return
            for child in path.iterdir():
                if any(repo.is_relative_to(child) for repo in repositories):
                    archive(child)
                else:
                    self._add(bundle, child, 'workspace/' + str(child.relative_to(self.workspace)))
        archive(self.workspace)

    def _git(self, repo, *args, capture=False, stderr=None):
        # Git can execute workspace-controlled hooks/configuration. Archival
        # has root filesystem access; Git must retain the worker's identity.
        # Nothing it starts may outlive the generation: no hook, no file-system monitor daemon.
        return subprocess.run(['git', '-c', 'safe.directory=' + str(repo), '-c', 'core.hooksPath=/dev/null',
                               '-c', 'core.fsmonitor=false', '-C', str(repo), *args],
                              check=True, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=stderr,
                              env=dict(os.environ, HOME=str(self.home)), user=self.uid, group=self.gid,
                              timeout=120)

    def _head(self, repo):
        try:
            return self._git(repo, 'rev-parse', '--verify', '--quiet', 'HEAD', capture=True).stdout.decode().strip()
        except subprocess.CalledProcessError:
            return None

    def _clean_workspace(self, repositories):
        # Keep tracked code and Git metadata. Remove scratch files and ignored
        # or untracked memory/build records, including records inside a clone.
        for repo in repositories:
            try:
                self._git(repo, 'clean', '-fd' if self.keep_ignored else '-fdx')
            except (subprocess.SubprocessError, OSError) as error:
                # What the worker made Git unable to remove stays; the next generation starts all the same.
                sys.stderr.write(f'[worker-session] git clean failed in {repo}: {type(error).__name__}\n')

        def clean(path):
            if path in repositories:
                return
            for child in path.iterdir():
                if child in repositories:
                    continue
                if any(repo.is_relative_to(child) for repo in repositories):
                    clean(child)
                else:
                    self._remove(child)
        clean(self.workspace)
