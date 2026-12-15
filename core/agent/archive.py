# Save per-boot worker state and verify it before profile data can be removed.
# A complete manifest records the sealed archive's size and SHA-256 digest. A boot
# killed before its shutdown archive is marked interrupted by the next boot, whose
# own shutdown archive saves the same state. A task can leave its workspace's
# Git-ignored files out (AGENT_SHUTDOWN_ARCHIVE_IGNORED=false).

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import time
import uuid


def _digest(path):
    with path.open('rb') as stream:
        return _digest_stream(stream)


def _digest_stream(stream):
    value = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        value.update(block)
    return value.hexdigest()


def _note(error, text):
    # Task images choose python3; add_note only exists from 3.11, stderr always does.
    # Reporting is best-effort: a full log disk or closed pipe must not replace the error.
    try:
        print(f'[archive] {text}', file=sys.stderr, flush=True)
    except Exception:
        pass
    if hasattr(error, 'add_note'):
        error.add_note(text)


def open_directory(path):
    # Walk from / refusing symlinks at every component, so a parent swapped after
    # validation cannot redirect where the archive is written or what is deleted.
    descriptor = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def update_manifest(directory, **values):
    if directory.resolve() != directory:
        raise ValueError('manifest directory must not traverse symlinks')
    path = directory / 'manifest.json'
    if path.is_symlink():
        raise ValueError('manifest must not be a symlink')
    descriptor = open_directory(directory)
    try:
        try:
            reading = os.open('manifest.json', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptor)
        except FileNotFoundError:
            current = {}
        else:
            with os.fdopen(reading) as stream:
                current = json.load(stream)
        current.update(values)
        try:
            writing = os.open('manifest.json.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                              0o600, dir_fd=descriptor)
            with os.fdopen(writing, 'w') as output:
                json.dump(current, output, indent=2)
                output.write('\n')
                output.flush()
                os.fchmod(output.fileno(), 0o600)
                os.fsync(output.fileno())
            # Publish the manifest atomically and persist its directory entry.
            os.replace('manifest.json.tmp', 'manifest.json', src_dir_fd=descriptor, dst_dir_fd=descriptor)
        except BaseException:
            # A partial manifest must not consume the space a later attempt needs.
            try:
                os.unlink('manifest.json.tmp', dir_fd=descriptor)
            except FileNotFoundError:
                pass
            raise
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def begin(state_root, archive_root=None):
    parent = Path(archive_root).absolute() if archive_root else Path(state_root).absolute() / 'shutdown'
    if parent.resolve() != parent:
        raise ValueError('shutdown directory must not traverse symlinks')
    parent.mkdir(mode=0o700, exist_ok=True)
    parent.chmod(0o700)
    directory = parent / uuid.uuid4().hex
    # Only one bridge runs per worker: a record still running is a boot that was killed.
    for path in parent.glob('*/manifest.json'):
        if path.resolve() == path and json.loads(path.read_text()).get('status') == 'running':
            update_manifest(path.parent, status='interrupted', superseded_by=directory.name,
                            interrupted_at=time.time())
    directory.mkdir(mode=0o700)
    update_manifest(directory, status='running', started_at=time.time())
    return directory


def superseded(path):
    """An interrupted boot's state is saved once a later boot it led to sealed its own archive."""
    seen = set()
    while True:
        manifest = json.loads(path.read_text())
        if manifest.get('status') == 'complete':
            return True
        later = str(manifest.get('superseded_by') or '')
        if manifest.get('status') != 'interrupted' or not later or later in seen or '/' in later:
            return False
        seen.add(later)
        path = path.parent.parent / later / 'manifest.json'
        if not path.is_file() or path.resolve() != path:
            return False


def seal(directory, temporary, status='complete', **values):
    """Publish a durable archive before marking archival or cleanup complete."""
    if temporary.parent != directory or temporary.is_symlink():
        raise ValueError('archive temporary must be a regular file in its directory')
    temporary.chmod(0o600)
    with temporary.open('rb') as stream:
        os.fsync(stream.fileno())
    archive = directory / 'state.tar.gz'
    temporary.replace(archive)
    update_manifest(directory, status=status, finished_at=time.time(),
                    sha256=_digest(archive), bytes=archive.stat().st_size, **values)


def ignored(workspace, **child):
    """The workspace repository's Git-ignored paths, such as installed dependencies and build output.

    Git reads workspace-controlled configuration, so it runs as the worker (`child`: the
    Popen user and group). When the workspace is not a repository's root or Git fails,
    nothing is left out.
    """
    def git(*args):
        return subprocess.run(['git', '-c', 'safe.directory=' + str(workspace), '-C', str(workspace), *args],
                              check=True, capture_output=True, timeout=120, **child).stdout
    try:
        if Path(os.fsdecode(git('rev-parse', '--show-toplevel').strip())).resolve() != workspace:
            return []
        names = git('ls-files', '--others', '--ignored', '--exclude-standard', '--directory', '-z')
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted(os.fsdecode(name).rstrip('/') for name in names.split(b'\0') if name)


TEMPORARY = 'state.tar.gz.tmp'
ARCHIVE = 'state.tar.gz'


def save(directory, home, workspace, leave_out=()):
    descriptor = None
    try:
        for path in (directory, home, workspace):
            if path.resolve() != path:
                raise ValueError('archive source/destination must not traverse symlinks')
        if directory.is_relative_to(home) or directory.is_relative_to(workspace):
            raise ValueError('archive must be outside saved state')
        # Every archive file operation below is relative to this validated descriptor.
        descriptor = open_directory(directory)
        skipped = {'work/' + name for name in leave_out}
        output = os.open(TEMPORARY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600,
                         dir_fd=descriptor)
        with os.fdopen(output, 'wb') as stream:
            # Preserve links and the complete trees, including Git and ignored files not left out.
            with tarfile.open(fileobj=stream, mode='w:gz', dereference=False, compresslevel=1) as bundle:
                bundle.add(home, arcname='home')
                bundle.add(workspace, arcname='work', filter=lambda info: None if info.name in skipped else info)
            os.fchmod(stream.fileno(), 0o600)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(TEMPORARY, ARCHIVE, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        size = os.stat(ARCHIVE, dir_fd=descriptor, follow_symlinks=False).st_size
        reading = os.open(ARCHIVE, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptor)
        with os.fdopen(reading, 'rb') as stream:
            digest = _digest_stream(stream)
        values = dict(left_out=list(leave_out)[:100], left_out_count=len(leave_out)) if leave_out else {}
        # Completion is recorded only after the archive has been flushed and sealed.
        update_manifest(directory, status='complete', finished_at=time.time(),
                        sha256=digest, bytes=size, error=None, **values)
    except Exception as error:
        # Clean up only inside the validated directory. On a full disk the failure
        # manifest needs the space the partial archive holds.
        if descriptor is not None:
            try:
                try:
                    os.unlink(TEMPORARY, dir_fd=descriptor)
                except FileNotFoundError:
                    pass
                os.fsync(descriptor)
            except OSError as cleanup:
                _note(error, f'partial archive cleanup failed: {type(cleanup).__name__}: {cleanup}')
        try:
            update_manifest(directory, status='failed', error=type(error).__name__)
        except Exception as secondary:
            # The archive failure stays primary; the unpublished status is reported beside it.
            _note(error, f'failed manifest not published: {type(secondary).__name__}: {secondary}')
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)


def check(data):
    # The data root may be reached through a link (a relocated checkout or trajectory store);
    # links inside it are still refused.
    data = Path(data).resolve()
    agents = data / 'agents'
    failures = []
    if not agents.exists():
        return failures
    for agent in sorted(agents.iterdir()):
        if not agent.is_dir():
            continue
        try:
            if agent.resolve() != agent:
                raise ValueError('agent directory traverses a symlink')
            manifests = list((agent / 'shutdown').glob('*/manifest.json'))
            session_archives = data / 'trajectories' / agent.name
            if session_archives.exists():
                if session_archives.resolve() != session_archives:
                    raise ValueError('session archive directory traverses a symlink')
                manifests.extend(session_archives.rglob('manifest.json'))
            if not manifests:
                raise ValueError('missing worker shutdown manifest')
            # Validate every boot so an earlier incomplete archive prevents cleanup.
            for path in manifests:
                if path.resolve() != path:
                    raise ValueError('manifest traverses a symlink')
                leftovers = sorted(path.parent.glob('*.tmp'))
                if leftovers:
                    raise ValueError('worker shutdown left temporary files: ' + ', '.join(
                        f'{item.name} ({item.lstat().st_size} bytes)' for item in leftovers))
                manifest = json.loads(path.read_text())
                archive = path.parent / 'state.tar.gz'
                if manifest['status'] == 'interrupted':
                    if not superseded(path):
                        raise ValueError('an interrupted worker boot was not followed by a finished shutdown')
                    continue
                if manifest['status'] != 'complete' or archive.is_symlink():
                    detail = f"status={manifest['status']}"
                    error = manifest.get('error') or manifest.get('error_type')
                    if error:
                        detail += f", error={error}"
                    raise ValueError(f'worker shutdown did not finish ({detail})')
                if archive.stat().st_size != manifest['bytes'] or _digest(archive) != manifest['sha256']:
                    raise ValueError('archive size/checksum mismatch')
        except (OSError, ValueError, KeyError, TypeError) as error:
            failures.append(f'{agent.name}: {type(error).__name__}: {error}')
    return failures


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != 'check':
        sys.exit('usage: archive.py check <profile-data-root>')
    failures = check(sys.argv[2])
    if failures:
        sys.stderr.write('Incomplete worker archives; preserve data for recovery:\n' + '\n'.join(failures) + '\n')
        sys.exit(1)
    print('Worker shutdown archives verified')
