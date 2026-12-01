# Token samples have one deadline across discovery and usage retrieval.
# Run: python3 -m unittest discover -s tests/unit

import ast
import importlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
FAKE_DOCKER = '''
import json, os, runpy, subprocess, sys, time
command = sys.argv[1]
with open(os.environ['QUERY_TRACE'], 'a') as trace:
    trace.write(command + '\\n')
if command == 'exec' and os.environ.get('HOLD_OUTPUT') == '1':
    helpers = runpy.run_path(os.environ['TOKEN_TEST_FILE'])
    helpers['write_windows_identity'](os.environ['QUERY_LEADER_INFO'])
    holder = subprocess.Popen([sys.executable, os.environ['TOKEN_TEST_FILE'], '--hold-output'],
                              stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr)
    helpers['write_windows_identity'](os.environ['QUERY_HOLDER_INFO'], holder.pid)
    time.sleep(60)
time.sleep(float(os.environ.get('DISCOVERY_DELAY' if command == 'ps' else 'FETCH_DELAY', '0')))
if os.environ.get('QUERY_ERROR') == command:
    sys.exit(3)
if command == 'ps':
    print('fixture-proxy')
elif os.environ.get('BAD_USAGE') == '1':
    print('{broken')
else:
    print(json.dumps({'agents': {'worker': {'input_tokens': 600, 'output_tokens': 150}}}))
'''


def windows_api():
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    api.GetProcessTimes.restype = wintypes.BOOL
    api.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    api.GetExitCodeProcess.restype = wintypes.BOOL
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    return api, ctypes, wintypes


def creation_time(api, ctypes, wintypes, handle):
    times = [wintypes.FILETIME() for _ in range(4)]
    if not api.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime


def write_windows_identity(path, pid=None):
    api, ctypes, wintypes = windows_api()
    handle = api.GetCurrentProcess() if pid is None else api.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        Path(path).write_text(json.dumps({'pid': os.getpid() if pid is None else pid,
                                        'creation': creation_time(api, ctypes, wintypes, handle)}))
    finally:
        if pid is not None:
            api.CloseHandle(handle)


def stop_owned_windows_fixture(path):
    if not path.exists():
        return
    record = json.loads(path.read_text())
    api, ctypes, wintypes = windows_api()
    handle = api.OpenProcess(0x1000 | 0x0001 | 0x100000, False, record['pid'])
    if not handle:
        if ctypes.get_last_error() == 87:  # The exact fixture process already exited.
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if creation_time(api, ctypes, wintypes, handle) == record['creation']:
            exit_code = wintypes.DWORD()
            if not api.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                raise ctypes.WinError(ctypes.get_last_error())
            if exit_code.value != 259:
                return
            if not api.TerminateProcess(handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
            api.WaitForSingleObject(handle, 5000)
    finally:
        api.CloseHandle(handle)


def load_runner(docker):
    tree = ast.parse((ROOT / 'agensh/team_run.py').read_text(encoding='utf-8'))
    team = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'TeamRun')
    methods = [node for node in team.body if isinstance(node, ast.FunctionDef)
               and node.name in ('team_tokens', 'docker_ps')]
    helpers = [node for node in tree.body if isinstance(node, ast.FunctionDef)
               and node.name in ('env_int', 'output')]
    imports = [node for node in tree.body if isinstance(node, ast.ImportFrom)
               and node.module == 'agensh.token_usage']
    namespace = dict(os=os, time=time, subprocess=subprocess, json=json, DOCKER=docker)
    exec(compile(ast.Module(body=[*imports, *helpers, *methods], type_ignores=[]),
                 str(ROOT / 'agensh/team_run.py'), 'exec'), namespace)
    instance = type('TokenRunner', (), {name: namespace[name] for name in ('team_tokens', 'docker_ps')})()
    instance.profile = 'fixture'
    return instance


class TokenUsageTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='agensh-token-query-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.docker = self.root / 'docker.py'
        self.docker.write_text(FAKE_DOCKER)
        self.trace = self.root / 'trace'

    def sample(self, **env):
        runner = load_runner([sys.executable, str(self.docker)])
        with mock.patch.dict(os.environ, dict(QUERY_TRACE=str(self.trace), AGENSH_TOKEN_QUERY_S='1', **env)):
            started = time.monotonic()
            used = runner.team_tokens()
            elapsed = time.monotonic() - started
        commands = self.trace.read_text().splitlines() if self.trace.exists() else []
        return used, elapsed, commands

    def test_valid_sample_keeps_token_total(self):
        used, _, commands = self.sample()
        self.assertEqual(used, 750)
        self.assertEqual(commands, ['ps', 'exec'])

    def test_discovery_is_inside_the_total_deadline(self):
        used, elapsed, commands = self.sample(DISCOVERY_DELAY='2')
        self.assertIsNone(used)
        self.assertLess(elapsed, 1.8)
        self.assertEqual(commands, ['ps'])

    def test_discovery_and_fetch_share_one_budget(self):
        used, elapsed, commands = self.sample(DISCOVERY_DELAY='.4', FETCH_DELAY='.8')
        self.assertIsNone(used, 'separate per-command timeouts exceeded the shared sample deadline')
        self.assertLess(elapsed, 1.8)
        self.assertEqual(commands, ['ps', 'exec'])

    def test_fetch_timeout_returns_no_sample(self):
        used, elapsed, commands = self.sample(FETCH_DELAY='2')
        self.assertIsNone(used)
        self.assertLess(elapsed, 1.8)
        self.assertEqual(commands, ['ps', 'exec'])

    def test_nonzero_discovery_and_fetch_are_no_sample(self):
        for command in ('ps', 'exec'):
            with self.subTest(command=command):
                used, _, _ = self.sample(QUERY_ERROR=command)
                self.assertIsNone(used)

    def test_invalid_usage_does_not_stop_the_monitor(self):
        used, _, _ = self.sample(BAD_USAGE='1')
        self.assertIsNone(used)

    def test_oversized_usage_is_no_sample(self):
        if not (ROOT / 'agensh/token_usage.py').exists():
            self.skipTest('new bounded query helper is absent on the original revision')
        module = importlib.import_module('agensh.token_usage')
        with mock.patch.object(module, 'MAX_USAGE_BYTES', 32):
            used, _, _ = self.sample()
        self.assertIsNone(used)

    def test_command_start_error_is_no_sample(self):
        runner = load_runner([str(self.root / 'missing-executable')])
        with mock.patch.dict(os.environ, {'AGENSH_TOKEN_QUERY_S': '1'}):
            self.assertIsNone(runner.team_tokens())

    @unittest.skipUnless(os.name == 'nt', 'native Windows inherited-handle regression')
    def test_descendant_holding_output_cannot_extend_the_caller_deadline(self):
        leader = self.root / 'leader.json'
        holder = self.root / 'holder.json'
        result = self.root / 'worker-result.json'
        env = dict(os.environ, QUERY_TRACE=str(self.trace), AGENSH_TOKEN_QUERY_S='1', HOLD_OUTPUT='1',
                   TOKEN_TEST_FILE=str(Path(__file__).resolve()), QUERY_LEADER_INFO=str(leader),
                   QUERY_HOLDER_INFO=str(holder), QUERY_RESULT=str(result))
        worker = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                                   '--sample-worker', str(self.docker)],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stalled = False
        try:
            try:
                worker.wait(timeout=4)
            except subprocess.TimeoutExpired:
                stalled = True
        finally:
            if worker.poll() is None:
                worker.kill()  # The direct test worker only.
                worker.wait(timeout=5)
            # Validate creation identity through a handle before terminating either
            # known fixture descendant; never signal a reused/unrelated PID.
            stop_owned_windows_fixture(leader)
            stop_owned_windows_fixture(holder)
        self.assertFalse(stalled, 'inherited output made query/pipe cleanup exceed the caller deadline')
        self.assertTrue(leader.exists() and holder.exists(), 'inherited-output fixture was not reached')
        self.assertEqual(worker.returncode, 0)
        outcome = json.loads(result.read_text())
        self.assertIsNone(outcome['used'])
        self.assertLess(outcome['seconds'], 1.8)

    def test_posix_timeout_kills_only_the_new_query_process_group(self):
        if not (ROOT / 'agensh/token_usage.py').exists():
            self.skipTest('new bounded query helper is absent on the original revision')
        module = importlib.import_module('agensh.token_usage')
        process = mock.MagicMock()
        process.pid = 12345
        process.wait.side_effect = [subprocess.TimeoutExpired(['fixture'], 1),
                                    subprocess.TimeoutExpired(['fixture'], .5), None]
        factory = mock.MagicMock()
        factory.return_value = process
        fake_os = SimpleNamespace(name='posix', killpg=mock.Mock())
        with mock.patch.object(module, 'os', fake_os), mock.patch.object(module.subprocess, 'Popen', factory):
            with self.assertRaises(subprocess.TimeoutExpired):
                module._output(['fixture'], time.monotonic() + 1)
        self.assertEqual(fake_os.killpg.call_args_list,
                         [mock.call(12345, signal.SIGTERM), mock.call(12345, getattr(signal, 'SIGKILL', 9))])
        self.assertTrue(factory.call_args.kwargs['start_new_session'])
        process.kill.assert_not_called()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--hold-output':
        time.sleep(60)
    elif len(sys.argv) > 1 and sys.argv[1] == '--sample-worker':
        started = time.monotonic()
        used = load_runner([sys.executable, sys.argv[2]]).team_tokens()
        Path(os.environ['QUERY_RESULT']).write_text(json.dumps({'used': used, 'seconds': time.monotonic() - started}))
    else:
        unittest.main()
