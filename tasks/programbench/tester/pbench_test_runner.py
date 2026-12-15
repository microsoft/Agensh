#!/usr/bin/env python3
"""Capture and compare invocation-only tester cases. Uses only the standard library."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import difflib
import io
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import zipfile
import zlib


OUTPUT_LIMIT = 16 * 1024 * 1024


def cases(root):
    # Nested .sh files are source fixtures, not the documented area/name wrappers.
    return {str(path.relative_to(root / 'tests/cases'))[:-3]: path
            for path in sorted((root / 'tests/cases').glob('*/*.sh')) if path.is_file()}


def encoded(data):
    return base64.b64encode(data).decode('ascii')


def normalize(data, suite_root=None, candidate=None):
    # The program's own path (its usage message names it) is where each run put it: the reference's in
    # the recording, a worker's build in a local rerun.
    if candidate is not None:
        path = os.fsencode(os.fspath(candidate))
        if path and path in data:
            data = data.replace(path, b'<CANDIDATE>')
    # Reference captures run with SUITE_ROOT=/opt/agensh-suite while workers run locally from
    # a published path (e.g. /opt/skills/tester/release-N). Normalize SUITE_ROOT so
    # cases that echo fixture paths in stdout/stderr/files compare identically.
    if suite_root is not None:
        prefix = os.fsencode(os.fspath(suite_root)).rstrip(b'/')
        if prefix and prefix in data:
            data = data.replace(prefix, b'<SUITE_ROOT>')
    # Gromacs file headers record wall time. Preserve trajectory times, values,
    # options and diagnostics; only these explicitly labelled metadata lines vary.
    if b'GROMACS' in data:
        import re
        data = re.sub(rb'(?m)^([;#]\s*(?:At date:|This file was created))[^\r\n]*',
                      rb'\1 <TIMESTAMP>', data)
    return data


def contents(data, suite_root=None, candidate=None):
    # ZIP timestamps, entry ordering and compression are container metadata.
    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > OUTPUT_LIMIT:
                    raise ValueError('expanded archive exceeds the output limit')
                return dict(zip=[dict(name=entry.filename, mode=entry.external_attr,
                                     data=encoded(normalize(archive.read(entry), suite_root, candidate)))
                                 for entry in sorted(archive.infolist(), key=lambda item: item.filename)])
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError, OSError):
            pass  # a damaged or unreadable archive is compared as the bytes it is
    return dict(bytes=encoded(normalize(data, suite_root, candidate)))


def observe(path, candidate, root, work_root, timeout):
    """Run the same case with the same private paths for reference and candidate."""
    name = str(path.relative_to(root / 'tests/cases'))[:-3]
    work = work_root / name
    temporary = work_root / '.tmp' / name
    # Runtime scratch is not a program deliverable. In particular, ctags can
    # leave randomly named temporary tags files when rejecting an option.
    # Keep it outside the observed directory without hiding a real ./tmp output.
    for directory in (work, temporary):
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
    environment = dict(os.environ, CANDIDATE=str(candidate), SUITE_ROOT=str(root),
                       HOME=str(work), TMPDIR=str(temporary), LC_ALL='C.UTF-8',
                       LANG='C.UTF-8', TZ='UTC', TERM='dumb', COLUMNS='80',
                       SOURCE_DATE_EPOCH='1700000000', OMP_NUM_THREADS='1',
                       OPENBLAS_NUM_THREADS='1', GHCRTS='-N1', GMX_NO_QUOTES='1',
                       GMX_NO_CREDITS='1')
    # No virtual-address limit: the evaluator's cgroup bounds aggregate memory.
    command = ['bash', '-c', 'umask 022; ulimit -c 0; ulimit -f 32768; '
               'ulimit -t "$2"; exec bash "$1"', 'pbench-case', str(path),
               str(max(1, math.ceil(timeout)))]
    logs = work_root / '.logs' / name
    logs.parent.mkdir(parents=True, exist_ok=True)
    with Path(str(logs) + '.stdout').open('w+b') as stdout, \
            Path(str(logs) + '.stderr').open('w+b') as stderr:
        process = subprocess.Popen(command, cwd=work, env=environment,
                                   stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                   start_new_session=True)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ValueError('case timed out')
        finally:
            # Include descendants even if the script or executable already exited.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        if process.returncode < 0:
            raise ValueError('case terminated by signal ' + str(-process.returncode))
        stdout.seek(0)
        stderr.seek(0)
        streams = [stdout.read(OUTPUT_LIMIT + 1), stderr.read(OUTPUT_LIMIT + 1)]
    if any(len(data) > OUTPUT_LIMIT for data in streams):
        raise ValueError('stdout or stderr exceeds the output limit')
    artifacts, size = {}, 0
    for artifact in sorted(work.rglob('*')):
        key = str(artifact.relative_to(work))
        if artifact.is_symlink():
            artifacts[key] = dict(link=os.readlink(artifact))
        elif artifact.is_file():
            size += artifact.stat().st_size
            if size > OUTPUT_LIMIT or len(artifacts) >= 1024:
                raise ValueError('produced files exceed the output limit')
            artifacts[key] = dict(mode=artifact.stat().st_mode & 0o777,
                                 **contents(artifact.read_bytes(), root, candidate))
    return dict(status=process.returncode, stdout=encoded(normalize(streams[0], root, candidate)),
                stderr=encoded(normalize(streams[1], root, candidate)), files=artifacts)


def difference(expected, actual):
    details = []
    if expected['status'] != actual['status']:
        details.append(f'exit status: expected {expected["status"]}, got {actual["status"]}')
    for stream in ('stdout', 'stderr'):
        if expected[stream] == actual[stream]:
            continue
        before = base64.b64decode(expected[stream]).decode('utf-8', 'backslashreplace')
        after = base64.b64decode(actual[stream]).decode('utf-8', 'backslashreplace')
        details.append(stream + ' mismatch:\n' + ''.join(difflib.unified_diff(
            before.splitlines(True), after.splitlines(True), 'reference', 'candidate'))[:4000])
    for name in sorted(set(expected['files']) | set(actual['files'])):
        if expected['files'].get(name) != actual['files'].get(name):
            details.append('produced file differs: ' + name)
    return '\n'.join(details)


def run(root, candidate, mode, reference=None, budget=180, jobs=8, work_root=None):
    paths = cases(root)
    if not paths:
        raise ValueError('no cases at tests/cases/<area>/<name>.sh')
    if not candidate.is_absolute() or not os.access(candidate, os.X_OK):
        raise ValueError('CANDIDATE must be an absolute executable path')
    jobs = max(1, min(8, jobs))
    work_root = work_root or Path('/tmp/pbench-cases')
    work_root.mkdir(parents=True, exist_ok=True)
    if mode == 'compare' and set(paths) != set(reference['cases']) | set(reference['invalid']):
        raise ValueError('reference capture does not match the published case list')
    started = time.monotonic()
    deadline = started + budget * 0.9
    # Bound each invocation and the whole pass, rather than giving every case
    # an equal fraction of the suite budget. Thousands of quick cases must not
    # force a valid slower invocation into a subsecond timeout.
    pass_deadline = started + budget * 0.45 if mode == 'record' else deadline

    def execute(item):
        name, path = item
        if mode == 'compare' and name in reference['invalid']:
            return name, 'SKIP', reference['invalid'][name], None
        try:
            remaining = min(10, pass_deadline - time.monotonic())
            if remaining <= 0:
                raise ValueError('suite time budget exhausted')
            actual = observe(path, candidate, root, work_root, remaining)
            if mode == 'record':
                return name, 'PASS', '', actual
            diagnostic = difference(reference['cases'][name], actual)
            return name, 'FAIL' if diagnostic else 'PASS', diagnostic, actual
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            return name, 'FAIL', str(error), None

    captured, invalid, failed = {}, {}, []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        if mode == 'record':
            initial = {name: (state, diagnostic, observation)
                       for name, state, diagnostic, observation in pool.map(execute, paths.items())}
            # Separate whole passes, including a clock tick, rather than repeat
            # each call immediately and miss second-resolution timestamps.
            time.sleep(min(1.05, budget * 0.1))
            pass_deadline = deadline
        for name, state, diagnostic, observation in pool.map(execute, paths.items()):
            if mode == 'record':
                first_state, first_error, first = initial[name]
                if first_state != 'PASS':
                    state, diagnostic = 'FAIL', first_error
                elif state == 'PASS' and first != observation:
                    state, diagnostic = 'FAIL', 'reference behavior is not reproducible'
            print(state + ' ' + name, flush=True)
            if diagnostic:
                print(name + ': ' + diagnostic, file=sys.stderr, flush=True)
            if mode == 'record':
                if state == 'PASS':
                    captured[name] = observation
                else:
                    invalid[name] = diagnostic
            elif state == 'FAIL':
                failed.append(name)
    if mode == 'record':
        print(f'ran={len(paths)} failed={len(invalid)}', flush=True)
        return dict(cases=captured, invalid=invalid)
    print(f'ran={len(reference["cases"])} failed={len(failed)}', flush=True)
    return dict(passed=len(reference['cases']) - len(failed), total=len(reference['cases']),
                failed=failed, invalid=reference['invalid'], published_total=len(paths))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('record', 'compare'))
    parser.add_argument('--reference', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--summary', type=Path,
                        help='write the counts here: of a capture, its reproducible cases and the others with the reason')
    args = parser.parse_args()
    try:
        reference = None
        if args.mode == 'compare':
            if not args.reference or not args.reference.is_file():
                raise ValueError('system reference capture is not ready; wait for the test report')
            reference = json.loads(args.reference.read_text())
        result = run(Path(os.environ['SUITE_ROOT']).resolve(),
                     Path(os.environ['CANDIDATE']).absolute(), args.mode, reference,
                     jobs=int(os.environ.get('JOBS', '8')))
        if args.output:
            args.output.write_text(json.dumps(result) + '\n')
        if args.summary:
            summary = dict(cases=len(result['cases']), invalid=result['invalid']) if args.mode == 'record' else result
            args.summary.write_text(json.dumps(summary) + '\n')
        return 0
    except (OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
