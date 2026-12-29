"""ProgramBench's part of the tester skill (skills/library/tester.py): a case is an invocation of the program, its
expected result is what the reference program does in it, and the team's build is compared with that
(compare_cases.py).

All of it is in the team's one container, where the reference program is at /opt/pbench/executable and the
cleanroom's documents in /workspace: the testers work in a directory of their own, and `main` is built and
compared in another. Nothing holds them to a share of the container's CPUs and memory.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import shlex
import sys

from skills.infra.config import SkillConfig, minutes
from skills.infra.context import SkillContext, clip, parse_json
from skills.infra.host import Artifact, EnvSpec, SkillError
from skills.library import register_tester

REFERENCE = '/opt/pbench/executable'
RUNNER = Path(__file__).resolve().parent / 'compare_cases.py'
# What the testers are not given of the team's build: its history, the team's own tests, notes and build files, and the
# sources and objects a compiled program does not need. Of a script that is the program itself they have the text, and
# are told not to read it.
NOT_THE_PROGRAM = ('.git', 'tests', 'test', 'probes', 'test_*', '*_test.*', 'README*', 'compile.sh', 'Makefile', 'CMakeLists.txt',
                   '*.[acho]', '*.cc', '*.cpp', '*.cxx', '*.hpp', '*.rs', '*.go', '*.java')


def register(config: SkillConfig) -> None:
    """Register the tester skill on ProgramBench's pack, off unless a run names it."""
    config.param('tester_build_limit', minutes(15), description='Seconds ./compile.sh has')
    config.param('tester_suite_limit', minutes(4), description='Seconds recording or comparing one suite has')
    config.env('lab')(lambda _host: EnvSpec('lab', agent=True))
    config.env('reference')(lambda _host: EnvSpec('reference'))
    config.env('build')(lambda _host, commit: EnvSpec('build', setup=lambda env: env.checkout(commit)))
    register_tester(
        config,
        enabled=False,
        interval=minutes(30),
        angles=[
            'commands and options: each alone, then their combinations and orderings',
            'inputs: empty, minimal, malformed, at the boundaries, large within the limits',
            'output modes and formats, exit statuses and error messages',
        ],
        judge_limit=minutes(8),
        open_main=open_main,
        build=tester_build,
        variables=lambda _ctx, paths: {'PROGRAM': f'{paths["build"]}/executable'} if 'build' in paths else {},
        prepare=prepare_release,
        check=check_main,
    )


@contextmanager
def open_main(ctx: SkillContext, commit: str):
    """Main at `commit`, built as the evaluator builds it: without an ./executable that was committed, and by
    compile.sh's own interpreter line."""
    with ctx.open_env('build', commit) as box:
        built = box.run('cd repository && rm -rf executable && chmod +x compile.sh && ./compile.sh && test -x executable',
                        timeout=ctx.params['tester_build_limit'])
        yield box, dict(ok=built['code'] == 0, log=built['out'])


def tester_build(ctx: SkillContext, opened) -> Artifact | None:
    """The team's build for the testers to probe beside the reference; none while main does not build."""
    box, built = opened
    if not built['ok']:
        return None
    left_out = ' '.join(f'--exclude={shlex.quote(pattern)}' for pattern in NOT_THE_PROGRAM)
    packed = box.run(f'mkdir program && tar -C repository {left_out} -cf program.tar . && tar -C program -xf program.tar',
                     timeout=minutes(3))
    try:
        if packed['code'] != 0:
            raise SkillError(packed['out'][-300:])
        return box.take('program')
    except SkillError as error:
        # Too large to hand over, say: the testers write from the reference alone, as without a build.
        ctx.log(f'the testers are not given the build: {error}')
        return None


def prepare_release(ctx: SkillContext, suite: Artifact, number: int) -> dict | None:
    """A release is the suite with what the reference program does in its cases, and the runner that compares."""
    with ctx.open_env('reference') as box:
        box.put(suite, 'suite')
        ran = box.run(shlex.join([sys.executable, '-E', str(RUNNER), 'record', '--suite', 'suite', '--program', REFERENCE,
                                  '--reference', 'reference.json']), timeout=ctx.params['tester_suite_limit'])
        recorded = parse_json(box.read('reference.json', limit=1 << 30)) if ran['code'] == 0 else None
        if not recorded:
            ctx.log(f"no release: the reference's results could not be recorded: {ran['out'][-400:]}")
            return None
        if not recorded['cases']:
            ctx.log('no release: no case of the suite has reference results that can be reproduced')
            return None
        kit = ctx.overlay(box.take('reference.json'), ctx.files({
            'compare_cases.py': RUNNER.read_text(encoding='utf-8'),
            'run-cases': f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -E "$(dirname "$0")/compare_cases.py" compare "$@"\n'}))
    return dict(shared=ctx.overlay(suite, kit, label=f'release-{number}'), cases=len(recorded['cases']),
                left_out=len(recorded['invalid']))


def check_main(ctx: SkillContext, opened, commit: str, release: dict) -> dict:
    """Compare the build of `main` at `commit` with a release, and report it for the workers."""
    box, built = opened
    head = f'Test release {release["number"]}, main at {commit[:10]}: '
    rerun = (f' Suite and fixtures: {release["path"]}. From your built repository root, run '
             f'`sh {release["path"]}/run-cases` to rerun it.')
    compiled = ctx.files({'compile.log': built['log']}, label='compile-log')
    name = f'report-{release["number"]}-{commit[:10]}'
    if not built['ok']:
        logs = ctx.publish(compiled, name, namespace='tester')
        return dict(failing=True, text=head + f'main did not build ./executable, so none of the {release["cases"]} cases '
                                              f"passes. The build's output: {logs}/compile.log." + rerun)
    box.put(release['shared'], 'suite')
    box.put('', 'report/main.log')
    ran = box.run(shlex.join([sys.executable, '-E', str(RUNNER), 'compare', '--suite', 'suite', '--program',
                              'repository/executable', '--json', 'report/result.json']) + ' > report/main.log 2>&1',
                  timeout=ctx.params['tester_suite_limit'])
    logs = ctx.publish(ctx.overlay(box.take('report'), compiled), name, namespace='tester')
    result = parse_json(box.read('report/result.json')) if ran['code'] in (0, 1) else None
    if not result:
        return dict(failing=None, text=head + 'the suite did not run to its end on main. This is a testing error, not a '
                                               f'result of main. Logs: {logs}.' + rerun)
    text = head + f'{result["passed"]} of {result["total"]} cases pass.'
    if result['failed']:
        text += f' Failed cases: {clip(", ".join(result["failed"]), 6000)}.'
    if release['left_out']:
        text += (f" {release['left_out']} more cases are left out: the reference program's results for them could not"
                 ' be recorded (they varied between two runs, or the case failed or ran out of time).')
    return dict(failing=bool(result['failed']), text=text + f' Full results and logs: {logs}.' + rerun)
