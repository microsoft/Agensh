# Compose run settings must survive sudo filtering without preserving unrelated keys.
# Run: python3 -m unittest discover -s tests/unit

import ast
from contextlib import redirect_stderr
import errno
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/compose.py'
MAKE = os.environ.get('MAKE') or shutil.which('make')
FAKE_SUDO = '''
import os, subprocess, sys
args = sys.argv[1:]
assert args.pop(0) == 'env'
env = {k: v for k, v in os.environ.items() if k.upper() in ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP')}
while args and '=' in args[0]:
    key, value = args.pop(0).split('=', 1)
    env[key] = value
sys.exit(subprocess.run(args, env=env).returncode)
'''
FAKE_COMPOSE = '''
import json, os, sys
print(json.dumps({'args': sys.argv[1:], 'env': {k: os.environ[k] for k in (
    'AGENSH_TASK_PROMPTS', 'PBENCH_BIN', 'AGENSH_RUN_START_MS', 'AGENSH_ALLOW_DOMAINS',
    'AGENSH_MAX_MODEL_TOKENS', 'AGENSH_AGENT_MODELS', 'AGENT_IMAGE', 'UNRELATED_TOKEN', 'ANTHROPIC_API_KEY'
) if k in os.environ}}))
if '--fail' in sys.argv:
    print('compose enumeration failed', file=sys.stderr)
    sys.exit(37)
'''


class ComposeCommandTest(unittest.TestCase):
    def invoke(self, privileged=True, fail=False):
        with tempfile.TemporaryDirectory(prefix='agensh-compose-test-') as directory:
            sudo = Path(directory, 'sudo.py')
            compose = Path(directory, 'compose.py')
            sudo.write_text(FAKE_SUDO)
            compose.write_text(FAKE_COMPOSE)
            env = dict(os.environ, AGENSH_TASK_PROMPTS=f'{directory}/run with spaces/$prompts',
                       PBENCH_BIN=f'{directory}/reference', AGENSH_RUN_START_MS='123456',
                       AGENSH_ALLOW_DOMAINS='', AGENSH_MAX_MODEL_TOKENS='820',
                       AGENSH_AGENT_MODELS='{"worker2":"model"}', AGENT_IMAGE='dummy-agent:run',
                       UNRELATED_TOKEN='dummy-unrelated',
                       ANTHROPIC_API_KEY='dummy-legacy')
            command = [sys.executable, str(SCRIPT), '--sudo',
                       shlex.join([sys.executable, str(sudo)]) if privileged else '',
                       '--', sys.executable, str(compose), 'config', '--services',
                       '-f', 'override with spaces.yml']
            if fail:
                command.append('--fail')
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
        return result, env

    def test_run_variables_survive_environment_filtering(self):
        result, env = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        for key in ('AGENSH_TASK_PROMPTS', 'PBENCH_BIN', 'AGENSH_RUN_START_MS',
                    'AGENSH_ALLOW_DOMAINS', 'AGENSH_MAX_MODEL_TOKENS', 'AGENSH_AGENT_MODELS', 'AGENT_IMAGE'):
            self.assertEqual(output['env'][key], env[key], key)
        self.assertNotIn('UNRELATED_TOKEN', output['env'])
        self.assertNotIn('ANTHROPIC_API_KEY', output['env'])
        self.assertEqual(output['args'][-2:], ['-f', 'override with spaces.yml'])

    def test_unprivileged_inspection_scrubs_legacy_keys(self):
        result, _ = self.invoke(privileged=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('ANTHROPIC_API_KEY', json.loads(result.stdout)['env'])

    def test_enumeration_failure_preserves_stderr_and_exit_code(self):
        result, _ = self.invoke(privileged=False, fail=True)
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertIn('compose enumeration failed', result.stderr)

    def test_driver_does_not_discard_enumeration_stderr(self):
        module = ast.parse((ROOT / 'agensh/team_run.py').read_text())
        team = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == 'TeamRun')
        bring_up = next(node for node in team.body if isinstance(node, ast.FunctionDef) and node.name == 'bring_up')
        output = next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == 'output')

        def enumerate_services(*args, **kwargs):
            if not kwargs.get('capture_output'):
                print('compose enumeration diagnostic', file=sys.stderr)
            return SimpleNamespace(returncode=37, stdout='', stderr='compose enumeration diagnostic')

        with tempfile.TemporaryDirectory(prefix='agensh-enumeration-test-') as directory:
            namespace = {
                'os': SimpleNamespace(environ={'AGENT_IMAGE': 'unused'}, getpid=lambda: 1),
                'run': lambda *args, **kwargs: SimpleNamespace(returncode=0),
                'subprocess': SimpleNamespace(run=enumerate_services, PIPE=subprocess.PIPE),
                'fcntl': SimpleNamespace(flock=lambda *args: None, LOCK_EX=1, LOCK_NB=2),
                'ROOT': Path(directory), 'UP_LOCK': str(Path(directory, 'lock')),
                'DOCKER': [], 'Fatal': RuntimeError, 'log': lambda *args: None,
                'errno': errno, 'time': time, 're': re,
            }
            # Execute only these real methods, without importing unrelated Linux-only code.
            exec(compile(ast.Module(body=[output, bring_up], type_ignores=[]), '<team_run>', 'exec'), namespace)
            runner = SimpleNamespace(values={}, profile='test', make=lambda *args, **kwargs:
                                     SimpleNamespace(returncode=0))
            stderr = io.StringIO()
            with redirect_stderr(stderr), self.assertRaisesRegex(RuntimeError, 'enumerate infra'):
                namespace['bring_up'](runner)
        self.assertIn('compose enumeration diagnostic', stderr.getvalue())


@unittest.skipUnless(MAKE and os.name == 'posix', 'needs POSIX make and executable fixture scripts')
class MakefileInspectionTest(unittest.TestCase):
    def inspect(self, makeflags=False, fail=False):
        with tempfile.TemporaryDirectory(prefix='agensh-make-test-') as directory:
            work = Path(directory)
            (work / 'bin').mkdir()
            (work / 'scripts').mkdir()
            shutil.copyfile(ROOT / 'Makefile', work / 'Makefile')
            if SCRIPT.exists():
                shutil.copyfile(SCRIPT, work / 'scripts/compose.py')
            (work / '.env.test').write_text('AGENSH_PACK=software-project\nAGENSH_NETWORK=allowlist\n')
            for name, text in {
                'python3': '#!/bin/sh\nexec ' + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"\n',
                'deny-sudo': '#!/bin/sh\necho unexpected-sudo >&2\nexit 71\n',
                'docker': '#!/bin/sh\n'
                          'if [ "${ENUM_FAIL:-0}" = 1 ]; then echo enum-diagnostic >&2; exit 37; fi\n'
                          'printf "services:%s\\n" "$AGENSH_TASK_PROMPTS"\n',
            }.items():
                path = work / 'bin' / name
                path.write_text(text)
                path.chmod(0o755)
            env = dict(os.environ, PATH=str(work / 'bin') + os.pathsep + os.environ.get('PATH', ''),
                       AGENSH_TASK_PROMPTS='generated prompts/$literal', ENUM_FAIL='1' if fail else '0')
            command = [MAKE, '-s', '-o', 'render-base', 'compose-services', 'PROFILE=test']
            if makeflags:
                env['MAKEFLAGS'] = 'SUDO=./bin/deny-sudo'
            else:
                command.append('SUDO=./bin/deny-sudo')
            result = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, timeout=20)
        return result

    def test_command_line_sudo_cannot_privilege_inspection(self):
        result = self.inspect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('services:generated prompts/$literal', result.stdout)
        self.assertNotIn('unexpected-sudo', result.stderr)

    def test_makeflags_sudo_cannot_privilege_inspection(self):
        result = self.inspect(makeflags=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('unexpected-sudo', result.stderr)

    def test_makefile_retains_enumeration_error(self):
        result = self.inspect(fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('enum-diagnostic', result.stderr)


if __name__ == '__main__':
    unittest.main()
