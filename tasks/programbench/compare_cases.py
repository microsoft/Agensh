#!/usr/bin/env python3
"""Run the testers' cases of ProgramBench (tester.py): record what the reference program does in each, or compare a
build of the team's with that. Standard library only.

    compare_cases.py record  --suite DIR --program FILE --reference FILE
    compare_cases.py compare [--suite DIR] [--program FILE] [--reference FILE] [--json FILE]

A case is a script tests/cases/<area>/<name>.sh in the suite, which prepares its inputs and runs "$CANDIDATE". What
counts is its exit status, its stdout and stderr, and the files it leaves in its directory. `record` runs the whole
suite twice: a case whose results differ between the two, or that fails or runs out of time, is left out, with the
reason. A released suite holds this file and the recording, and a worker compares its own build by
`sh <suite>/run-cases` from the top of its checkout. It prints PASS or FAIL for every case, what differs on stderr, and
"ran=N failed=M" last.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import difflib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib

OUTPUT_LIMIT = 16 * 1024 * 1024
JOBS = 8
CASE_SECONDS, SUITE_SECONDS = 10, 180
# In KiB of address space, as the workers run the reference program (prompts/worker/work_cycle.txt): the cases run
# beside the team, and none may take the container's memory.
MEMORY = 67108864


def cases(suite):
    # A script in a directory below is an input of a case, not a case.
    return {str(path.relative_to(suite / 'tests/cases'))[:-3]: path
            for path in sorted((suite / 'tests/cases').glob('*/*.sh')) if path.is_file()}


def encoded(data):
    return base64.b64encode(data).decode('ascii')


def normalize(data, places):
    """`data` without what differs from run to run and says nothing: `places` are the paths of this run (the
    program's own and its directory, the suite's, the cases' directories), each with the name that stands for it."""
    for path, name in places:
        data = data.replace(os.fsencode(path), name)
    # GROMACS writes the time into its files: only these labelled lines vary.
    if b'GROMACS' in data:
        data = re.sub(rb'(?m)^([;#]\s*(?:At date:|This file was created))[^\r\n]*', rb'\1 <TIMESTAMP>', data)
    return data


def contents(data, places):
    # A ZIP archive's times, order and compression are the container's, not the program's.
    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > OUTPUT_LIMIT:
                    raise ValueError('expanded archive exceeds the output limit')
                return dict(zip=[dict(name=entry.filename, mode=entry.external_attr,
                                      data=encoded(normalize(archive.read(entry), places)))
                                 for entry in sorted(archive.infolist(), key=lambda item: item.filename)])
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError, OSError):
            pass  # a damaged archive is compared as the bytes it is
    return dict(bytes=encoded(normalize(data, places)))


def remove(directory):
    shutil.rmtree(directory, ignore_errors=True)
    if directory.exists():
        # A case left directories there without the right to write in them.
        subprocess.run(['chmod', '-R', 'u+rwX', '--', str(directory)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(directory, ignore_errors=True)


def observe(name, path, program, suite, scratch, seconds):
    """Run a case in a directory of its own, and say what it did."""
    work, temporary, logs = scratch / 'work' / name, scratch / 'tmp' / name, scratch / 'logs' / name
    for directory in (work, temporary, logs):
        remove(directory)
        directory.mkdir(parents=True)
    places = [(program, b'<CANDIDATE>'), (suite, b'<SUITE_ROOT>'), (scratch, b'<CASES>'), (program.parent, b'<PROGRAM_ROOT>')]
    environment = dict(os.environ, CANDIDATE=str(program), SUITE_ROOT=str(suite), HOME=str(work), TMPDIR=str(temporary),
                       LC_ALL='C.UTF-8', LANG='C.UTF-8', TZ='UTC', TERM='dumb', COLUMNS='80',
                       SOURCE_DATE_EPOCH='1700000000', OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', GHCRTS='-N1',
                       GMX_NO_QUOTES='1', GMX_NO_CREDITS='1')
    command = ['bash', '-c', f'umask 022; ulimit -c 0; ulimit -f 32768; ulimit -v {MEMORY}; ulimit -t "$2"; exec bash "$1"',
               'pbench-case', str(path), str(max(1, math.ceil(seconds)))]
    with (logs / 'stdout').open('w+b') as stdout, (logs / 'stderr').open('w+b') as stderr:
        process = subprocess.Popen(command, cwd=work, env=environment, stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=stderr, start_new_session=True)
        try:
            process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            raise ValueError('case timed out') from None
        finally:
            # With what it started, also when it has ended itself.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        if process.returncode < 0:
            raise ValueError(f'case terminated by signal {-process.returncode}')
        streams = []
        for stream in (stdout, stderr):
            stream.seek(0)
            streams.append(stream.read(OUTPUT_LIMIT + 1))
    if any(len(data) > OUTPUT_LIMIT for data in streams):
        raise ValueError('stdout or stderr exceeds the output limit')
    files, size = {}, 0
    for entry in sorted(work.rglob('*')):
        key = str(entry.relative_to(work))
        if entry.is_symlink():
            files[key] = dict(link=encoded(normalize(os.fsencode(os.readlink(entry)), places)))
        elif entry.is_file():
            size += entry.stat().st_size
            if size > OUTPUT_LIMIT or len(files) >= 1024:
                raise ValueError('produced files exceed the output limit')
            files[key] = dict(mode=entry.stat().st_mode & 0o777, **contents(entry.read_bytes(), places))
    return dict(status=process.returncode, stdout=encoded(normalize(streams[0], places)),
                stderr=encoded(normalize(streams[1], places)), files=files)


def difference(expected, actual):
    details = []
    if expected['status'] != actual['status']:
        details.append(f'exit status: expected {expected["status"]}, got {actual["status"]}')
    for stream in ('stdout', 'stderr'):
        if expected[stream] == actual[stream]:
            continue
        before, after = (base64.b64decode(side[stream]).decode('utf-8', 'backslashreplace').splitlines(True)
                         for side in (expected, actual))
        details.append(f'{stream} mismatch:\n' + ''.join(difflib.unified_diff(before, after, 'reference', 'candidate'))[:4000])
    for name in sorted(set(expected['files']) | set(actual['files'])):
        if expected['files'].get(name) != actual['files'].get(name):
            details.append('produced file differs: ' + name)
    return '\n'.join(details)


def run_all(paths, program, suite, scratch, end):
    """Every case once, JOBS at a time, until `end`: what each did, or why it has no result."""
    def execute(item):
        try:
            seconds = min(CASE_SECONDS, end - time.monotonic())
            if seconds <= 0:
                raise ValueError('suite time budget exhausted')
            return item[0], observe(*item, program, suite, scratch, seconds)
        except (OSError, ValueError) as error:
            return item[0], str(error)
    with ThreadPoolExecutor(max_workers=JOBS) as pool:
        return dict(pool.map(execute, paths.items()))


def record(paths, program, suite, scratch):
    began = time.monotonic()
    first = run_all(paths, program, suite, scratch, began + SUITE_SECONDS * 0.45)
    # A whole pass later, and past a clock's tick: what holds the time of a second differs.
    time.sleep(1.05)
    second = run_all(paths, program, suite, scratch, began + SUITE_SECONDS * 0.9)
    recorded, invalid = {}, {}
    for name in paths:
        failed = next((result for result in (first[name], second[name]) if isinstance(result, str)), None)
        if failed is None and first[name] != second[name]:
            failed = 'reference behavior is not reproducible'
        if failed is None:
            recorded[name] = second[name]
        else:
            invalid[name] = failed
    return dict(cases=recorded, invalid=invalid)


def compare(paths, program, suite, scratch, reference):
    if set(paths) != set(reference['cases']) | set(reference['invalid']):
        raise ValueError("the reference's results are not those of this suite")
    wanted = {name: path for name, path in paths.items() if name in reference['cases']}
    failed = []
    for name, result in run_all(wanted, program, suite, scratch, time.monotonic() + SUITE_SECONDS * 0.9).items():
        problem = result if isinstance(result, str) else difference(reference['cases'][name], result)
        print(('FAIL ' if problem else 'PASS ') + name, flush=True)
        if problem:
            failed.append(name)
            print(f'{name}: {problem}', file=sys.stderr, flush=True)
    print(f'ran={len(wanted)} failed={len(failed)}', flush=True)
    return dict(passed=len(wanted) - len(failed), total=len(wanted), failed=failed)


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mode', choices=('record', 'compare'))
    parser.add_argument('--suite', type=Path, default=here, help='the suite (default: the one this file is in)')
    parser.add_argument('--program', type=Path, default=Path('executable'), help='the program (default: ./executable)')
    parser.add_argument('--reference', type=Path, help="the reference program's results (default: the suite's)")
    parser.add_argument('--json', type=Path, help='write the outcome of a comparison here')
    args = parser.parse_args()
    suite, program = args.suite.resolve(), args.program.absolute()
    reference = args.reference or suite / 'reference.json'
    # In /tmp by name: the path is as long for every run, whoever's temporary directory is where.
    scratch = Path(tempfile.mkdtemp(prefix='pbench-cases-', dir='/tmp'))
    try:
        paths = cases(suite)
        if not paths:
            raise ValueError('no cases at tests/cases/<area>/<name>.sh')
        if not os.access(program, os.X_OK):
            raise ValueError(f'{program} is not an executable: build it first (./compile.sh)')
        if args.mode == 'record':
            reference.write_text(json.dumps(record(paths, program, suite, scratch)) + '\n')
            return 0
        outcome = compare(paths, program, suite, scratch, json.loads(reference.read_text()))
        if args.json:
            args.json.write_text(json.dumps(outcome) + '\n')
        return 1 if outcome['failed'] else 0
    except (OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        return 2
    finally:
        remove(scratch)


if __name__ == '__main__':
    sys.exit(main())
