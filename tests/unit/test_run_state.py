# Checkpoint publication must survive interruption and report its commit point.
# Run: python3 -m unittest discover -s tests/unit

import ast
import errno
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
ORIGINAL = (json.dumps({'state': 'running', 'pid': 123,
                       'segments': [{'mode': 'run', 'started': '2026-01-01T00:00:00Z'}]}) + '\n').encode()


def runner(directory):
    # Execute the real state methods without importing the unrelated Unix flock code.
    tree = ast.parse((ROOT / 'agensh/team_run.py').read_text(encoding='utf-8'))
    team = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'TeamRun')
    methods = [node for node in team.body if isinstance(node, ast.FunctionDef)
               and node.name in ('read_state', 'write_state')]
    imports = [node for node in tree.body if isinstance(node, ast.ImportFrom)
               and node.module == 'agensh.run_state']
    fatal = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'Fatal')
    warnings = []
    namespace = {'os': os, 'json': json, 'Path': Path, 'time': time, 'log': warnings.append}
    exec(compile(ast.Module(body=[*imports, fatal, *methods], type_ignores=[]),
                 str(ROOT / 'agensh/team_run.py'), 'exec'), namespace)
    instance = type('StateRunner', (), {name: namespace[name] for name in ('read_state', 'write_state')})()
    instance.task_out = Path(directory)
    instance.mode = 'run'
    return instance, warnings, namespace['Fatal']


def interruption_child(directory):
    instance, _, _ = runner(directory)
    original_open = io.open

    class HeldWrite:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, text):
            with original_open(Path(directory, 'write-blocked'), 'w') as marker:
                marker.write('opened before first write\n')
            time.sleep(30)
            return self.stream.write(text)

    def held_open(file, mode='r', *args, **kwargs):
        stream = original_open(file, mode, *args, **kwargs)
        return HeldWrite(stream) if 'w' in mode else stream

    with mock.patch('io.open', side_effect=held_open):
        instance.write_state('paused', reason='pause')


class RunStateTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='agensh-state-test-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'run_state.json'
        self.path.write_bytes(ORIGINAL)
        (self.root / 'profile-data').write_bytes(b'untouched')
        self.instance, self.warnings, self.Fatal = runner(self.root)

    def test_interruption_preserves_previous_checkpoint(self):
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                                    '--interruption-child', str(self.root)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            while not (self.root / 'write-blocked').exists() and time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                time.sleep(.01)
            self.assertTrue((self.root / 'write-blocked').exists(), 'child did not reach the held write')
        finally:
            if process.poll() is None:
                process.kill()  # Only the child created by this test.
            _, stderr = process.communicate(timeout=5)
        self.assertEqual(self.path.read_bytes(), ORIGINAL,
                         f'canonical checkpoint changed during interruption; child stderr={stderr!r}')
        self.assertEqual(self.instance.read_state()['state'], 'running')
        self.assertEqual((self.root / 'profile-data').read_bytes(), b'untouched')

    def test_one_time_raw_eio_does_not_publish_despite_buffered_close_retry(self):
        original_open = io.open
        failures = []

        class FailOnce(io.FileIO):
            def write(self, data):
                if not failures:
                    failures.append(True)
                    raise OSError(errno.EIO, 'injected one-time raw write error')
                return super().write(data)

        def failing_open(file, mode='r', *args, **kwargs):
            if 'w' not in mode:
                return original_open(file, mode, *args, **kwargs)
            raw = FailOnce(file, mode, closefd=kwargs.get('closefd', True))
            return io.TextIOWrapper(io.BufferedWriter(raw), encoding=kwargs.get('encoding') or 'utf-8',
                                    errors=kwargs.get('errors'), newline=kwargs.get('newline'))

        with mock.patch('io.open', side_effect=failing_open):
            with self.assertRaises((OSError, self.Fatal)):
                self.instance.write_state('paused', reason='pause')
        self.assertEqual(len(failures), 1)
        self.assertEqual(self.path.read_bytes(), ORIGINAL,
                         'write raised EIO but buffered cleanup published a new checkpoint')
        self.assertEqual(self.instance.read_state()['state'], 'running')
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         ['profile-data', 'run_state.json'])

    def test_fsync_failure_before_replace_preserves_checkpoint(self):
        with mock.patch('os.fsync', side_effect=OSError(errno.EIO, 'injected fsync failure')):
            with self.assertRaises(self.Fatal) as error:
                self.instance.write_state('paused', reason='pause')
        self.assertIn(str(self.path), str(error.exception))
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         ['profile-data', 'run_state.json'])

    def test_close_failure_after_flush_does_not_publish(self):
        original_open = io.open

        class CloseFailure:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def __exit__(self, *args):
                self.stream.__exit__(*args)
                raise OSError(errno.EIO, 'injected close failure')

        def closing_open(file, mode='r', *args, **kwargs):
            stream = original_open(file, mode, *args, **kwargs)
            return CloseFailure(stream) if 'w' in mode else stream

        with mock.patch('io.open', side_effect=closing_open):
            with self.assertRaises((OSError, self.Fatal)):
                self.instance.write_state('paused', reason='pause')
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()),
                         ['profile-data', 'run_state.json'])

    def test_success_publishes_complete_state(self):
        self.instance.write_state('paused', reason='pause')
        state = self.instance.read_state()
        self.assertEqual(state['state'], 'paused')
        self.assertIsNone(state['pid'])
        self.assertEqual(state['segments'][-1]['reason'], 'pause')
        self.assertEqual((self.root / 'profile-data').read_bytes(), b'untouched')

    def test_post_publication_directory_error_is_warning_not_failed_write(self):
        original_open = os.open

        def fail_directory(path, flags, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path) == self.root:
                raise OSError(errno.EIO, 'injected directory durability failure')
            return original_open(path, flags, *args, **kwargs)

        with mock.patch('os.open', side_effect=fail_directory):
            self.instance.write_state('paused', reason='pause')
        self.assertEqual(self.instance.read_state()['state'], 'paused')
        self.assertTrue(self.warnings)
        self.assertIn('published', self.warnings[-1])
        self.assertIn(str(self.path), self.warnings[-1])

    def test_malformed_checkpoint_is_contextual_and_preserved(self):
        for contents in ('', '{"state":', '[]'):
            with self.subTest(contents=contents):
                self.path.write_text(contents)
                with self.assertRaises(self.Fatal) as error:
                    self.instance.read_state()
                self.assertIn(str(self.path), str(error.exception))
                self.assertEqual(self.path.read_text(), contents)

    def test_project_status_reader_reports_context_without_changing_bad_file(self):
        project = importlib.import_module('agensh.project')
        self.path.write_text('{broken')
        with mock.patch.dict(os.environ, {'OUT_DIR': str(self.root.parent)}):
            with self.assertRaises(project.ProjectError) as error:
                project.run_state(type('Project', (), {'name': self.root.name})())
        self.assertIn(str(self.path), str(error.exception))
        self.assertEqual(self.path.read_text(), '{broken')


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--interruption-child':
        interruption_child(sys.argv[2])
    else:
        unittest.main()
