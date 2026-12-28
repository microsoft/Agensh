# Records of a worker's boots and generations, and their verification.
# A generation's manifest records its sealed archive's size and SHA-256 digest. A bridge that was killed
# before it ended leaves its boot's record running: the next boot marks it interrupted, and the check accepts
# it once that later boot ended cleanly, since it ended what the earlier one left.

import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid


def _digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def update_manifest(directory, **values):
    """Merge `values` into the directory's manifest.json, replacing the file whole."""
    directory = Path(directory)
    path = directory / 'manifest.json'
    current = json.loads(path.read_text()) if path.is_file() else {}
    current.update(values)
    temporary = directory / f'.manifest.json.{uuid.uuid4().hex[:8]}.tmp'
    try:
        with temporary.open('w') as output:
            json.dump(current, output, indent=2)
            output.write('\n')
            output.flush()
            os.fchmod(output.fileno(), 0o600)
            os.fsync(output.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def begin(archive_root):
    """Record a bridge's boot under `archive_root` (<trajectories>/<worker>/shutdown/): its record is running
    until the bridge ends it (finish_boot)."""
    parent = Path(archive_root)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = parent / uuid.uuid4().hex
    # Only one bridge runs per worker: a record still running is a boot that was killed.
    for path in parent.glob('*/manifest.json'):
        if json.loads(path.read_text()).get('status') == 'running':
            update_manifest(path.parent, status='interrupted', superseded_by=directory.name,
                            interrupted_at=time.time())
    directory.mkdir(mode=0o700)
    update_manifest(directory, status='running', started_at=time.time())
    return directory


def finish_boot(directory, error=None):
    """The bridge ended: every generation it served is archived (or `error` says what was left)."""
    if error:
        update_manifest(directory, status='failed', error=str(error), finished_at=time.time())
    else:
        update_manifest(directory, status='complete', finished_at=time.time(), error=None)


def superseded(path):
    """An interrupted boot's state is saved once a later boot it led to ended cleanly."""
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
        if not path.is_file():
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


def check(data):
    """What is wrong with the workers' records under a run's data directory (<data>/trajectories/<worker>/):
    one line per worker whose boots or generations did not end cleanly, or whose archives do not verify."""
    root = Path(data).resolve() / 'trajectories'
    failures = []
    if not root.exists():
        return failures
    for worker in sorted(root.iterdir()):
        if not worker.is_dir():
            continue
        try:
            manifests = sorted(worker.rglob('manifest.json'))
            if not manifests:
                raise ValueError('no record of a worker session')
            for path in manifests:
                leftovers = sorted(path.parent.glob('*.tmp'))
                if leftovers:
                    raise ValueError('temporary files left: ' + ', '.join(
                        f'{item.name} ({item.lstat().st_size} bytes)' for item in leftovers))
                manifest = json.loads(path.read_text())
                if manifest['status'] == 'interrupted':
                    if not superseded(path):
                        raise ValueError(f'{path.parent.name} was interrupted and not followed by a finished one')
                    continue
                if manifest['status'] != 'complete':
                    detail = f"status={manifest['status']}"
                    error = manifest.get('error') or manifest.get('error_type')
                    if error:
                        detail += f", error={error}"
                    raise ValueError(f'{path.parent.name} did not finish ({detail})')
                archive = path.parent / 'state.tar.gz'
                if 'sha256' in manifest and (archive.is_symlink() or archive.stat().st_size != manifest['bytes']
                                             or _digest(archive) != manifest['sha256']):
                    raise ValueError(f'{path.parent.name}: archive size/checksum mismatch')
        except (OSError, ValueError, KeyError, TypeError) as error:
            failures.append(f'{worker.name}: {type(error).__name__}: {error}')
    return failures


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != 'check':
        sys.exit('usage: archive.py check <run-data-directory>')
    failures = check(sys.argv[2])
    if failures:
        sys.stderr.write('Incomplete worker archives:\n' + '\n'.join(failures) + '\n')
        sys.exit(1)
    print('Worker archives verified')
