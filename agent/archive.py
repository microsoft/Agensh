# Save per-boot worker state and verify it before profile data can be removed.
# A complete manifest records the sealed archive's size and SHA-256 digest.

import hashlib
import json
import os
from pathlib import Path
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


def _open_directory(path):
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


def _manifest(directory, **values):
    if directory.resolve() != directory:
        raise ValueError('manifest directory must not traverse symlinks')
    path = directory / 'manifest.json'
    if path.is_symlink():
        raise ValueError('manifest must not be a symlink')
    descriptor = _open_directory(directory)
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


def begin(state_root):
    parent = Path(state_root).absolute() / 'shutdown'
    if parent.resolve() != parent:
        raise ValueError('shutdown directory must not traverse symlinks')
    parent.mkdir(mode=0o700, exist_ok=True)
    parent.chmod(0o700)
    directory = parent / uuid.uuid4().hex
    directory.mkdir(mode=0o700)
    _manifest(directory, status='running', started_at=time.time())
    return directory


TEMPORARY = 'state.tar.gz.tmp'
ARCHIVE = 'state.tar.gz'


def save(directory, home, workspace):
    descriptor = None
    try:
        for path in (directory, home, workspace):
            if path.resolve() != path:
                raise ValueError('archive source/destination must not traverse symlinks')
        if directory.is_relative_to(home) or directory.is_relative_to(workspace):
            raise ValueError('archive must be outside saved state')
        # Every archive file operation below is relative to this validated descriptor.
        descriptor = _open_directory(directory)
        output = os.open(TEMPORARY, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600,
                         dir_fd=descriptor)
        with os.fdopen(output, 'wb') as stream:
            # Preserve links and the complete trees, including Git and ignored files.
            with tarfile.open(fileobj=stream, mode='w:gz', dereference=False, compresslevel=1) as bundle:
                bundle.add(home, arcname='home')
                bundle.add(workspace, arcname='work')
            os.fchmod(stream.fileno(), 0o600)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(TEMPORARY, ARCHIVE, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        size = os.stat(ARCHIVE, dir_fd=descriptor, follow_symlinks=False).st_size
        reading = os.open(ARCHIVE, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptor)
        with os.fdopen(reading, 'rb') as stream:
            digest = _digest_stream(stream)
        # Completion is recorded only after the archive has been flushed and sealed.
        _manifest(directory, status='complete', finished_at=time.time(),
                  sha256=digest, bytes=size, error=None)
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
            _manifest(directory, status='failed', error=type(error).__name__)
        except Exception as secondary:
            # The archive failure stays primary; the unpublished status is reported beside it.
            _note(error, f'failed manifest not published: {type(secondary).__name__}: {secondary}')
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)


def check(data):
    agents = Path(data).absolute() / 'agents'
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
                if manifest['status'] != 'complete' or archive.is_symlink():
                    detail = f"status={manifest['status']}"
                    if manifest.get('error'):
                        detail += f", error={manifest['error']}"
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
