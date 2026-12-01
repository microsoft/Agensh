# Exercise smoke-script functions without Docker, privilege elevation or model calls.
# Run: python3 -m unittest discover -s tests/unit

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'tests/smoke/run_smoke.sh').read_text()
BASH = os.environ.get('BASH') or shutil.which('bash')


def function(name, required=True):
    single = re.search(r'^' + name + r'\(\) \{[^\n]*\}[ \t]*$', SOURCE, re.M)
    multi = re.search(r'^' + name + r'\(\) \{.*?^\}', SOURCE, re.M | re.S)
    match = single or multi
    if match is None:
        if required:
            raise AssertionError(f'missing function {name}')
        return ''
    return match.group(0) + '\n'


@unittest.skipUnless(BASH, 'needs Bash')
class SmokeLifecycleTest(unittest.TestCase):
    def shell(self, script, timeout=20):
        with tempfile.TemporaryDirectory(prefix='agensh-smoke-test-') as directory:
            env = dict(os.environ, HOME=directory)
            result = subprocess.run([BASH, '--noprofile', '--norc', '-s'],
                                    input='set -euo pipefail\n' + script, cwd=directory,
                                    env=env, capture_output=True, text=True, timeout=timeout)
        return result

    def warning_check(self, script):
        check = function('check_lifecycle').split('    before="$(sessions)"', 1)[0] + '}\n'
        return self.shell(
            'OUT="$PWD"; WORKERS=2; TOKEN_CHECK_S=1; TOKEN_QUERY_S=1\n: > run.log\n'
            + function('log') + function('die')
            + function('wait_for_budget_warning', required=False) + check + script)

    def test_delayed_warning_is_accepted(self):
        result = self.warning_check('''
(sleep .2; echo 'token budget at 91%: 750 of 820' > run.log; sleep 2) &
runner=$!
trap 'kill "$runner" 2>/dev/null || true; wait "$runner" 2>/dev/null || true' EXIT
check_lifecycle "$runner"
''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_runner_exit_is_reported_without_waiting_for_timeout(self):
        result = self.warning_check('''
(exit 0) & runner=$!
wait "$runner"
check_lifecycle "$runner"
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('runner exited', result.stderr)

    def test_missing_warning_times_out(self):
        result = self.warning_check('''
sleep 20 & runner=$!
trap 'kill "$runner" 2>/dev/null || true; wait "$runner" 2>/dev/null || true' EXIT
# Advance the shell clock instead of spending the full deadline in this unit test.
sleep() { SECONDS=$((SECONDS + 1)); }
check_lifecycle "$runner"
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('timed out', result.stderr)

    def test_one_worker_does_not_require_warning(self):
        result = self.warning_check('WORKERS=1\ncheck_lifecycle 0\n')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_warning_after_a_timed_out_sample_and_slow_next_sample_is_accepted(self):
        result = self.warning_check('''
TOKEN_CHECK_S=10; TOKEN_QUERY_S=10
sleep 20 & runner=$!
trap 'kill "$runner" 2>/dev/null || true; wait "$runner" 2>/dev/null || true' EXIT
# Model: wait 10, time out after 10, wait 10, then spend 10 on the next sample.
sleep() {
    SECONDS=$((SECONDS + 1))
    if [ "$SECONDS" -ge 40 ]; then echo 'token budget at 91%: 750 of 820' > run.log; fi
}
check_lifecycle "$runner"
''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_project_command_passes_the_query_budget_used_by_the_assertion(self):
        result = self.shell('''
OUT="$PWD"; PROJECT_FILE=fixture; TOKEN_CHECK_S=10; TOKEN_QUERY_S=10
env() { printf '%s\\0' "$@"; }
''' + function('project_command') + 'project_command run\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('AGENSH_TOKEN_QUERY_S=10', result.stdout.split('\0'))

    def isolated_environment(self, setting):
        lines = (ROOT / 'tests/smoke/run_isolated.sh').read_text().splitlines()
        start = lines.index('env_args=()')
        end = next(index for index in range(start, len(lines))
                   if lines[index].startswith('done < <(env | grep -E '))
        script = ('unset SMOKE_DRIVER_STOP_S\n'
                  'export SMOKE_MINUTES=1 SMOKE_ARBITRARY=not-forwarded\n'
                  + setting + '\n' + '\n'.join(lines[start:end + 1])
                  + '\nprintf "%s\\0" "${env_args[@]}"\n')
        result = self.shell(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        fields = result.stdout.rstrip('\0').split('\0')
        return dict(field.split('=', 1) for field in fields[1::2])

    def test_isolated_wrapper_forwards_only_the_named_shutdown_override(self):
        forwarded = self.isolated_environment('export SMOKE_DRIVER_STOP_S=600')
        self.assertEqual(forwarded['SMOKE_DRIVER_STOP_S'], '600')
        self.assertEqual(forwarded['SMOKE_MINUTES'], '1')
        self.assertNotIn('SMOKE_ARBITRARY', forwarded)

    def test_isolated_wrapper_preserves_the_unset_shutdown_default(self):
        forwarded = self.isolated_environment('')
        self.assertNotIn('SMOKE_DRIVER_STOP_S', forwarded)
        assignment = next(line for line in SOURCE.splitlines() if line.startswith('DRIVER_STOP_S='))
        result = self.shell('unset SMOKE_DRIVER_STOP_S\n' + assignment + '\nprintf "%s" "$DRIVER_STOP_S"\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '180')

    def failure_case(self, mode, refuses_term=False):
        helpers = ''.join(function(name, required=False) for name in
                          ('log', 'die', 'stop_driver', 'cleanup', 'wait_for_budget_warning'))
        # Keep the actual initial pause and resumed launch, then fail a live check.
        lifecycle = function('check_lifecycle').split('    for _ in $(seq 1 60)', 1)[0]
        lifecycle += '''
    for _ in $(seq 1 200); do
        [[ -f "$OUT/run/resume-ready" ]] && break
        sleep .01
    done
    [[ -f "$OUT/run/resume-ready" ]] || return 96
    return 37
}
'''
        script = r'''
OUT="$PWD/out"; ROOT="$PWD"; PACK=software-project; KEEP=0; WORKERS=2; PROFILE=repro
MINUTES=1; INTERRUPT=0; DRIVER_PID=; DRIVER_STOP_S=0
TOKEN_CHECK_S=1; TOKEN_QUERY_S=1
mkdir -p "$OUT"
MODE=__MODE__
REFUSES_TERM=__REFUSES__
remove_profile() {
    if [[ -f "$OUT/run/ready" ]]; then
        echo remove >> events
        rm -r -- "$OUT/run"
    fi
}
preserve_failure() {
    echo archive >> events
    cp -R "$OUT/run" "$OUT/saved"
}
make_upstream() { :; }
build_images() { :; }
write_profile() { :; }
python3() {
    if [[ "$*" == *json.load* ]]; then echo paused; else echo 0.01; fi
}
contributions_on_main() {
    for _ in $(seq 1 200); do
        [[ -f "$OUT/run/ready" ]] && { echo 2; return 0; }
        sleep .01
    done
    return 1
}
check_live_state() { [[ "$MODE" == resumed ]] || return 37; }
sessions() { printf 'w1\told\nw2\told\n'; }
DOCKER=(true)
sudo() { return 0; }
profile_value() { echo "$PWD/data"; }
project_command() {
    case "$1" in
        pause) touch paused; return 0 ;;
        status) echo '{"state":"paused"}'; return 0 ;;
    esac
    mkdir -p "$OUT/run"
    if [[ "$REFUSES_TERM" == 1 ]]; then
        trap '' TERM
    else
        trap 'echo stopped >> events; echo final-diagnostic > "$OUT/run/shutdown.log"; exit 0' TERM
    fi
    echo 'token budget at 91%: 750 of 820'
    touch "$OUT/run/$1-ready"
    touch "$OUT/run/ready"
    for _ in $(seq 1 30); do
        if [[ "$1" == run && "$MODE" == resumed && -f paused ]]; then return 0; fi
        sleep .1
    done
}
check_outputs() { return 99; }
'''
        script = script.replace('__MODE__', mode).replace('__REFUSES__', '1' if refuses_term else '0')
        # 0 gives the refusing-driver case an immediate deadline; normal teardown gets room.
        if not refuses_term:
            script += 'DRIVER_STOP_S=5\n'
        script += helpers + lifecycle + function('main') + r'''
set +e
(set -e; main)
rc=$?
printf 'original-exit=%s\n' "$rc"
if [[ "$REFUSES_TERM" == 1 ]]; then
    [[ -f "$OUT/run/ready" && ! -d "$OUT/saved" ]] || exit 91
    echo state-kept
else
    [[ -f "$OUT/saved/shutdown.log" && ! -d "$OUT/run" ]] || exit 92
    [[ "$(tr '\n' ' ' < events)" == "stopped archive remove " ]] || exit 93
    echo shutdown-before-archive-and-remove
fi
[[ "$rc" == 37 ]]
'''
        # Run main in a child shell so its EXIT trap cannot terminate the assertions.
        return self.shell(script)

    def test_initial_driver_stops_before_archiving_and_cleanup(self):
        result = self.failure_case('initial')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_resumed_driver_stops_before_archiving_and_cleanup(self):
        result = self.failure_case('resumed')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unconfirmed_termination_keeps_state(self):
        result = self.failure_case('initial', refuses_term=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('state-kept', result.stdout)
        self.assertIn('original-exit=37', result.stdout)

    def test_non_child_is_never_signalled(self):
        result = self.shell(function('log') + function('stop_driver') + '''
DRIVER_PID=$$; DRIVER_STOP_S=0
if stop_driver; then exit 95; fi
kill -0 "$$"
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('cannot confirm ownership', result.stderr)

    def test_archive_failure_retains_state_and_original_status(self):
        result = self.shell(function('log') + function('stop_driver') + function('cleanup') + '''
DRIVER_PID=; DRIVER_STOP_S=0; KEEP=0
preserve_failure() { return 9; }
remove_profile() { echo unexpected-removal; }
set +e
(cleanup 42)
rc=$?
[[ "$rc" == 42 ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('unexpected-removal', result.stdout)
        self.assertIn('keeping run state', result.stderr)

    def test_profile_query_failure_does_not_remove_files(self):
        result = self.shell(function('log') + function('remove_profile') + '''
OUT="$PWD/out"; PROFILE=test; ENV_FILE="$PWD/missing-profile"
mkdir -p "$OUT/run"
touch "$OUT/run/needed"
DOCKER=(false)
sudo() { echo unexpected-removal; }
if remove_profile; then exit 95; fi
[[ -f "$OUT/run/needed" ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('unexpected-removal', result.stdout)

    def test_exited_driver_is_reaped_without_a_signal(self):
        result = self.shell(function('log') + function('stop_driver') + '''
DRIVER_STOP_S=0
(exit 3) & DRIVER_PID=$!
wait "$DRIVER_PID" || true
stop_driver
[[ -z "$DRIVER_PID" ]]
''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cleanup_error_preserves_failure_but_fails_an_otherwise_successful_run(self):
        for original, expected in ((42, 42), (0, 1)):
            with self.subTest(original=original):
                result = self.shell(function('log') + function('stop_driver') + function('cleanup') + f'''
DRIVER_PID=; DRIVER_STOP_S=0; KEEP=0
preserve_failure() {{ return 0; }}
remove_profile() {{ return 9; }}
set +e
(cleanup {original})
rc=$?
[[ "$rc" == {expected} ]]
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
