# Worker shutdown archives must fail visibly and leave room for recovery (#37).
# Run: python3 -m unittest discover -s tests/unit

import errno
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agent'))
import archive  # noqa: E402

PARTIAL_BYTES = 256 * 1024
REAL_MANIFEST = archive._manifest


def enospc_after_partial_write(self, *args, **kwargs):
    # Model a full disk: some archive bytes reach the temporary file, then ENOSPC.
    self.fileobj.write(os.urandom(PARTIAL_BYTES))
    self.fileobj.flush()
    raise OSError(errno.ENOSPC, 'No space left on device')


def manifest_needs_free_space(directory, **values):
    # While the partial archive still holds the remaining space, no manifest fits.
    if (directory / 'state.tar.gz.tmp').exists():
        raise OSError(errno.ENOSPC, 'No space left on device')
    return REAL_MANIFEST(directory, **values)


@unittest.skipUnless(hasattr(os, 'O_DIRECTORY'), 'archive directory sync needs POSIX')
class ArchiveFailureTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / 'home'
        self.work = self.root / 'work'
        for tree in (self.home, self.work):
            tree.mkdir()
            (tree / 'data.bin').write_bytes(os.urandom(4096))
        # check() expects <data>/agents/<agent>/shutdown/<boot>/manifest.json.
        self.data = self.root / 'data'
        self.agent = self.data / 'agents' / 'agent-1'
        self.agent.mkdir(parents=True)
        self.directory = archive.begin(self.agent)

    def manifest(self):
        return json.loads((self.directory / 'manifest.json').read_text())

    def save(self):
        archive.save(self.directory, self.home, self.work)

    def test_enospc_removes_partial_archive_and_publishes_failed(self):
        with mock.patch.object(tarfile.TarFile, 'add', enospc_after_partial_write), \
                mock.patch.object(archive, '_manifest', manifest_needs_free_space):
            with self.assertRaises(OSError) as raised:
                self.save()
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertFalse((self.directory / 'state.tar.gz.tmp').exists())
        self.assertEqual(self.manifest()['status'], 'failed')
        self.assertEqual(self.manifest()['error'], 'OSError')
        [failure] = archive.check(self.data)
        self.assertIn('status=failed, error=OSError', failure)

    def test_unpublishable_failure_manifest_does_not_mask_original_error(self):
        def read_only(directory, **values):
            raise OSError(errno.EROFS, 'Read-only file system')
        with mock.patch.object(tarfile.TarFile, 'add', enospc_after_partial_write), \
                mock.patch.object(archive, '_manifest', read_only), \
                mock.patch('sys.stderr') as stderr:
            with self.assertRaises(OSError) as raised:
                self.save()
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        reported = ''.join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn('failed manifest not published: OSError', reported)
        self.assertIn('Read-only file system', reported)
        if hasattr(raised.exception, '__notes__'):
            self.assertTrue(any('Read-only' in note for note in raised.exception.__notes__))
        self.assertFalse((self.directory / 'state.tar.gz.tmp').exists())
        self.assertEqual(self.manifest()['status'], 'running')

    def test_partial_manifest_write_is_removed(self):
        real_fsync = os.fsync
        def failing_fsync(descriptor):
            if os.readlink(f'/proc/self/fd/{descriptor}').endswith('manifest.json.tmp'):
                raise OSError(errno.ENOSPC, 'No space left on device')
            return real_fsync(descriptor)
        with mock.patch.object(tarfile.TarFile, 'add', enospc_after_partial_write), \
                mock.patch.object(archive.os, 'fsync', failing_fsync), mock.patch('sys.stderr'):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), ['manifest.json'])

    def test_digest_failure_leaves_no_temporary_artifact(self):
        with mock.patch.object(archive, '_digest_stream', side_effect=OSError(errno.EIO, 'I/O error')):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(self.manifest()['status'], 'failed')
        self.assertEqual(list(self.directory.glob('*.tmp')), [])

    def test_completion_manifest_failure_publishes_failed(self):
        def completion_fails(directory, **values):
            if values.get('status') == 'complete':
                raise OSError(errno.ENOSPC, 'No space left on device')
            return REAL_MANIFEST(directory, **values)
        with mock.patch.object(archive, '_manifest', completion_fails):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(self.manifest()['status'], 'failed')
        self.assertEqual(list(self.directory.glob('*.tmp')), [])

    def test_retry_succeeds_after_space_is_reclaimed(self):
        with mock.patch.object(tarfile.TarFile, 'add', enospc_after_partial_write), \
                mock.patch.object(archive, '_manifest', manifest_needs_free_space):
            with self.assertRaises(OSError):
                self.save()
        self.save()
        manifest = self.manifest()
        self.assertEqual(manifest['status'], 'complete')
        self.assertIsNone(manifest.get('error'))
        self.assertEqual(archive.check(self.data), [])

    def symlinked_destination(self):
        # A sentinel outside the archive tree that cleanup must never touch.
        outside = self.root / 'outside'
        outside.mkdir()
        sentinel = outside / 'state.tar.gz.tmp'
        sentinel.write_bytes(b'owned by someone else')
        link = self.root / 'link'
        link.symlink_to(outside, target_is_directory=True)
        return link, sentinel

    def test_rejected_symlink_destination_is_not_cleaned_up(self):
        link, sentinel = self.symlinked_destination()
        with mock.patch('sys.stderr'):
            with self.assertRaises(ValueError):
                archive.save(link, self.home, self.work)
        self.assertEqual(sentinel.read_bytes(), b'owned by someone else')

    def test_destination_swapped_after_validation_is_refused(self):
        link, sentinel = self.symlinked_destination()
        # Model a parent replaced by a symlink between validation and use.
        with mock.patch.object(Path, 'resolve', lambda path, strict=False: path), mock.patch('sys.stderr'):
            with self.assertRaises(OSError):
                archive.save(link, self.home, self.work)
        self.assertEqual(sentinel.read_bytes(), b'owned by someone else')
        self.assertEqual(sorted(path.name for path in sentinel.parent.iterdir()), ['state.tar.gz.tmp'],
                         'nothing may be written through the swapped parent')

    def test_failing_stderr_does_not_mask_error_or_skip_failure_manifest(self):
        broken = mock.Mock()
        broken.write.side_effect = BrokenPipeError(errno.EPIPE, 'Broken pipe')
        real_unlink = os.unlink
        def unlink(path, *args, **kwargs):
            if str(path).endswith('state.tar.gz.tmp'):
                raise OSError(errno.EIO, 'I/O error')
            return real_unlink(path, *args, **kwargs)
        with mock.patch.object(tarfile.TarFile, 'add', enospc_after_partial_write),                 mock.patch.object(archive.os, 'unlink', unlink), mock.patch('sys.stderr', broken):
            with self.assertRaises(OSError) as raised:
                self.save()
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertEqual(self.manifest()['status'], 'failed', 'a reporting failure skipped publication')

    def test_check_reports_leftover_temporary_files_with_sizes(self):
        self.save()
        (self.directory / 'state.tar.gz.tmp').write_bytes(b'x' * 123)
        [failure] = archive.check(self.data)
        self.assertIn('state.tar.gz.tmp (123 bytes)', failure)


if __name__ == '__main__':
    unittest.main()
