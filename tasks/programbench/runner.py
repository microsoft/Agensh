#!/usr/bin/env python3
"""Run and score ProgramBench tasks with an agensh team (from the repository root).

A run's team works in one container of the task's team image, beside the model proxy, as every benchmark's
does (tasks/common/host.py says how). What is ProgramBench's is here: the team image is the task's cleanroom with
the skill and one harness's command in it, and the reference program where the team can run it and cannot
read it; a run's result is the team's `main` as the evaluator takes it.

    runner.py image   --task <id> [--harness claude|codex|copilot|pi] [--harness-version <release>]
    runner.py run     --task <id> --upstream <gateway> [--harness ...] [--workers n] [--hours h] [--model m] ...
    runner.py eval    --task <id> --out <run directory> [--include-failed]
    runner.py report  --out <run directory> [<id> ...]
    runner.py all     --task <id> --upstream <gateway> ...       image, run, eval and report

    --task        a ProgramBench task id (jgm__pandoc.5caad90); its cleanroom image
                  programbench/<id with __ as _1776_>:task_cleanroom_v6 must be on this host
    --upstream    the model gateway's address, without the API's own path (/v1/...); its credential is read
                  from the environment variable --upstream-token-env names (default UPSTREAM_AUTH_TOKEN) and
                  goes to the proxy alone, never into the team's container or onto a command line

`run` writes <out>/<task>/submission.tar.gz (the team's main, as the evaluator takes it) with the run's
result, logs and worker archives beside it, the proxy's token ledger in <out>/usage/, and what the two
containers printed in <out>/team.log and <out>/proxy.log. A run that failed (its team could not go on) is no
result: `run` exits with an error, what the team's main held is kept beside <out>/<task>/RUN_FAILED, and
`eval` leaves it alone unless it is told to (--include-failed); so is a run whose model gateway had stopped
serving it (its last model calls were all refused, for minutes). A runner that is interrupted (Ctrl-C,
SIGTERM, a closed terminal) stops the team, which exports what it had merged, and takes the output before it
removes the containers. `eval` runs ProgramBench's evaluator on the submission (`uv run programbench eval`, in
the checkout PROGRAMBENCH_REPO names, default ~/programbench) and `report` prints its scores
(score_report.py). AGENSH_DOCKER names the docker command when it is not `docker` (`sudo docker`, say).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tasks.common import host  # noqa: E402
from tasks.common.host import die, log  # noqa: E402

TASK_DIR = ROOT / 'tasks/programbench'
CLEANROOM_TAG = 'task_cleanroom_v6'
# What the team's container has room for by default: so much for each worker, and for the team's services.
WORKER_MEMORY_MB = 65536
SERVICES_MEMORY_MB = 8192
# The memory limit of an evaluation's container, and where the evaluations that run on this host are counted.
EVAL_MEMORY_MB = 131072
EVAL_SLOTS = Path('/tmp/agensh-eval-slots')
# What marks a run in <out>/<task> that failed, or whose main could not be exported.
FAILURES = ('RUN_FAILED', 'EXPORT_FAILED')


def short_name(task: str) -> str:
    """The project's name in a task id (jgm__pandoc.5caad90 -> pandoc), as team_entry.py names the run."""
    name = re.sub(r'[^a-z0-9-]+', '-', task.split('__')[-1].split('.')[0].lower()).strip('-')
    return (name or 'pbench')[:15]


def cleanroom_image(task: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9._-]+__[A-Za-z0-9._-]+', task):
        die(f'{task!r} is not a ProgramBench task id (owner__project.commit)')
    return f'programbench/{task.replace("__", "_1776_")}:{CLEANROOM_TAG}'


def team_image(task: str, harness: str, tag: str | None = None) -> str:
    """The team image's name: the whole task id is in it. Two tasks may be of projects of one name
    (astaxie__bat and sharkdp__bat), and each has its own reference program."""
    return tag or f'agensh-pbench:{task}-{harness}'


# ---- image

def build_image(args) -> str:
    """The task's team image: built once for a task and a harness, whatever the team's size."""
    base = cleanroom_image(args.task)
    if host.image_id(base) is None:
        die(f'the cleanroom image {base} is not on this host: pull or build it with ProgramBench first')
    image = team_image(args.task, args.harness, args.tag)
    host.build_image(dockerfile=TASK_DIR / 'docker/Dockerfile', base=base, image=image, harness=args.harness,
                     version=host.harness_release(args.harness, args.harness_version))
    # The reference program is there, and the team's user can run it but not read it.
    probe = host.probe(image, 'test -x /opt/pbench/executable && ! cat /opt/pbench/executable >/dev/null 2>&1 '
                              '&& test ! -e /workspace/executable && ! sudo -n true 2>/dev/null '
                              '&& { agensh doctor >/dev/null || { agensh doctor >&2; false; }; } && id -u')
    if probe.returncode or probe.stdout.strip() == '0':
        die(f'{image} is not usable: the reference program must be executable and unreadable for the team\'s '
            f'user, which must not be root or able to become it, and the skill installed\n'
            f'{(probe.stderr or probe.stdout).strip()[-500:]}')
    host.check_harness(image, args, args.skill_config or TASK_DIR / 'skill_pack.py', args.task)
    log(f'built {image}')
    return image


# ---- run

def run_team(args, at_once: int = 1) -> Path:
    """Run a team on the task; `at_once` runs of this runner share the host."""
    pack = args.skill_config or TASK_DIR / 'skill_pack.py'
    setup = host.pack_setup(pack, args.task)
    if args.workers is not None and args.workers < 1:
        die('--workers is 1 at least')
    workers = args.workers if args.workers is not None else setup.get('workers') or 4
    hours = float(args.hours if args.hours is not None else setup.get('hours') or 6)
    if not (math.isfinite(hours) and hours > 0):
        die('--hours must be more than 0')
    image = team_image(args.task, args.harness, args.tag)
    name = host.run_name('pbench', short_name(args.task))
    out = (Path(args.out) if args.out else ROOT / 'out/pbench' / name).resolve()
    if (out / args.task / 'submission.tar.gz').exists():
        die(f'{out / args.task} already holds a submission: evaluate it (runner.py eval) or name another --out')
    for marker in FAILURES:
        (out / args.task / marker).unlink(missing_ok=True)      # an earlier run's, which left no submission
    config = dict(task=args.task, workers=int(workers), hours=hours, **host.team_settings(args, setup, pack))
    memory = host.limit(args.memory, host.memory_limit(WORKER_MEMORY_MB * workers + SERVICES_MEMORY_MB, at_once))
    log(f'{args.task}: {workers} {args.harness} worker(s) for {hours:g} h in {image} with '
        f'{memory or "no limit"} of memory; output in {out}')
    try:
        code = host.run_team(args, image=image, name=name, out=out, config=config, seconds=hours * 3600, leaves=[args.task],
                             limits=host.container_limits(memory, args.cpus, args.pids), echo=at_once == 1)
    finally:
        # The evaluator's to write, and no team's, also of a run that was interrupted.
        for graded in (out / args.task).glob('*.eval*'):
            shutil.rmtree(graded) if graded.is_dir() and not graded.is_symlink() else graded.unlink()
    submission = out / args.task / 'submission.tar.gz'
    usage = host.usage_totals(out / 'usage/usage.jsonl')
    log(f'{args.task}: {host.calls_said(usage)}')
    lost = host.gateway_lost(usage)
    if lost and (out / args.task).is_dir() and run_failed(out, args.task) is None:
        (out / args.task / 'RUN_FAILED').write_text(f'{lost}\n')
    failed = run_failed(out, args.task)
    if failed is not None and not submission.exists():
        die(f'the run failed ({failed}) and left no submission: see {out / "team.log"}')
    if failed is not None:
        die(f'the run failed ({failed}): what its main held then is kept in {out / args.task} and is no result '
            f'(`runner.py eval --include-failed` evaluates it all the same); see {out / "team.log"}')
    if not submission.exists():
        die(f'the run left no submission (exit {code}): see {out / "team.log"}')
    log(f'submission: {submission}')
    return out


def run_failed(out: Path, task: str) -> str | None:
    """Why the run in `out`, or the export of its main, failed, when one did (team_entry.py leaves RUN_FAILED or
    EXPORT_FAILED in <out>/<task>)."""
    for marker in (out / task / name for name in FAILURES):
        if marker.is_file():
            return marker.read_text().strip() or 'no reason was recorded'
    return None


# ---- eval and report

def evaluator(repo: Path) -> list[str]:
    """ProgramBench's own command, in its checkout's environment."""
    if not (repo / 'pyproject.toml').is_file():
        die(f'{repo} is not a ProgramBench checkout (PROGRAMBENCH_REPO, or --programbench-repo)')
    return ['uv', 'run', '--project', str(repo)]


@contextlib.contextmanager
def evaluation_slot(slots: int):
    """One of the host's `slots` places for an evaluation, waited for while all are taken, by whichever runner. A
    place is the lock on a directory, which ends with its runner."""
    if not EVAL_SLOTS.is_dir():
        EVAL_SLOTS.mkdir(exist_ok=True)
        EVAL_SLOTS.chmod(0o1777)

    def take() -> int | None:
        for number in range(1, slots + 1):
            (EVAL_SLOTS / str(number)).mkdir(exist_ok=True)
            place = os.open(EVAL_SLOTS / str(number), os.O_RDONLY)
            try:
                fcntl.flock(place, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return place
            except BlockingIOError:
                os.close(place)
        return None

    place = take()
    if place is None:
        log(f'{slots} evaluation(s) are running on this host already (--eval-slots): waiting for one to end')
    while place is None:
        host.STOP.wait(host.POLL_SECONDS)
        host.told_to_end()
        place = take()
    try:
        yield
    finally:
        os.close(place)


def evaluate(args, out: Path) -> Path:
    repo = Path(args.programbench_repo or os.environ.get('PROGRAMBENCH_REPO') or Path.home() / 'programbench')
    if not (out / args.task / 'submission.tar.gz').exists():
        die(f'{out / args.task} holds no submission.tar.gz to evaluate')
    failed = run_failed(out, args.task)
    if failed is not None and not getattr(args, 'include_failed', False):
        die(f'{out / args.task} is what a run that failed left ({failed}): it is no result '
            '(--include-failed evaluates it all the same)')
    if not os.access(out / args.task, os.W_OK):
        die(f'{out / args.task} is not yours to write in, and the evaluator puts its result there')
    command = [*evaluator(repo), 'programbench', 'eval', str(out), '--filter', args.task, '--image-tag', CLEANROOM_TAG]
    memory = args.eval_memory or host.memory_limit(EVAL_MEMORY_MB)
    if args.eval_slots is not None and args.eval_slots < 1:
        die('--eval-slots must be at least 1')
    slots = args.eval_slots or max(1, int(host.host_memory() * host.HOST_SHARE / EVAL_MEMORY_MB))
    label = f'agensh.evaluation={host.run_name("eval", short_name(args.task))}'
    environment = dict(os.environ, PBENCH_EVAL_MEMORY=memory, PBENCH_EVAL_LABEL=label, PBENCH_EVAL_PYTEST_ADDOPTS=args.pytest_addopts or '',
                       PBENCH_EVAL_DOCKER=os.environ.get('PROGRAMBENCH_DOCKER_EXECUTABLE') or ' '.join(host.DOCKER),
                       PROGRAMBENCH_DOCKER_EXECUTABLE=str(TASK_DIR / 'docker/eval_docker.sh'))
    with evaluation_slot(slots):
        log(f'evaluating {args.task} with ProgramBench ({repo}), {memory} of memory for each container')
        try:
            code = host.run_group(command, signal.SIGTERM, cwd=repo, env=environment)
        except BaseException:
            # The evaluator takes an interrupt for a failed attempt, and tries again: it is ended, and what it had in
            # Docker is removed here.
            for kind, remove in (('container', ('rm', '-f')), ('image', ('rmi', '-f'))):
                found = host.docker(kind, 'ls', '-q', *(['-a'] if kind == 'container' else []), '--filter', f'label={label}',
                                    check=False, capture=True, apart=True).stdout.split()
                if found:
                    host.docker(*remove, *dict.fromkeys(found), check=False, capture=True, apart=True)
            raise
    result = out / args.task / f'{args.task}.eval.json'
    if not result.exists():
        die(f'the evaluator exited {code} without {result.name}')
    return result


def report(args, out: Path) -> int:
    repo = Path(args.programbench_repo or os.environ.get('PROGRAMBENCH_REPO') or Path.home() / 'programbench')
    tasks = getattr(args, 'tasks', None) or ([args.task] if getattr(args, 'task', None) else [])
    code = subprocess.run([*evaluator(repo), 'python', str(TASK_DIR / 'score_report.py'), str(out), *tasks],
                          cwd=repo).returncode
    print(f'  {host.calls_said(host.usage_totals(out / "usage/usage.jsonl"))}', flush=True)
    return code


# ---- all, for one task or several

def run_and_evaluate(args, at_once: int = 1) -> Path:
    out = run_team(args, at_once)
    host.told_to_end()
    evaluate(args, out)
    return out


def run_all(args) -> int:
    """Image, run, eval and report for every task named. Several run side by side, each in a directory of its own,
    and one that comes to nothing does not keep the others from their results."""
    tasks, runs = list(dict.fromkeys(args.task)), []
    if args.jobs is not None and args.jobs < 1:
        die('--jobs must be at least 1')
    if len(tasks) > 1 and args.tag:
        die('--tag names one image, and each task has its own: leave it out')
    for task in tasks:
        mine = argparse.Namespace(**dict(vars(args), task=task))
        if args.out and len(tasks) > 1:
            mine.out = str(Path(args.out) / task)
        host.pack_harness(mine, host.pack_setup(args.skill_config or TASK_DIR / 'skill_pack.py', task))
        if not args.skip_image:
            build_image(mine)
        runs.append(mine)
    if len(runs) == 1:
        return report(runs[0], run_and_evaluate(runs[0]))

    at_once, failures = min(args.jobs or len(runs), len(runs)), []

    def run(mine) -> Path | None:
        try:
            host.told_to_end()
            return run_and_evaluate(mine, at_once)
        except (SystemExit, host.Interrupted, OSError, subprocess.SubprocessError) as error:
            failures.append(f'{mine.task} has no result: {error}')
            log(failures[-1])

    log(f'{len(runs)} tasks, {at_once} at a time')
    pool = ThreadPoolExecutor(max_workers=at_once)
    futures = [pool.submit(run, mine) for mine in runs]
    try:
        results = [future.result() for future in futures]
    except BaseException:
        # The runs under way stop their teams and take their output; no further one is begun.
        host.STOP.set()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    codes = [report(mine, out) for mine, out in zip(runs, results) if out is not None]
    for failure in failures:
        log(failure)
    return 1 if failures or any(codes) else 0


# ---- the command line

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='runner.py', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)

    def image_options(command, several: bool = False):
        command.add_argument('--task', required=True, **dict(action='append') if several else {},
                             help='the ProgramBench task id' + (' (repeatable: several run side by side)' if several else ''))
        host.image_options(command)

    def run_options(command):
        host.gateway_options(command)
        host.team_options(command, workers='the team\'s size (default: the pack\'s, 4)')
        command.add_argument('--hours', type=float, help='the run\'s length (default: the pack\'s, 6)')
        command.add_argument('--out', help='the run\'s output directory (default out/pbench/<run>)')
        host.container_options(command, memory='default: 64 GiB for each worker and 8 GiB for the services')

    def eval_options(command):
        command.add_argument('--programbench-repo', help='the ProgramBench checkout (default: PROGRAMBENCH_REPO, '
                             'else ~/programbench)')

    def evaluation_options(command):
        eval_options(command)
        command.add_argument('--eval-memory', help='the memory limit of each container of the evaluation (default 128g, '
                             'within 80 %% of the host\'s)')
        command.add_argument('--pytest-addopts', help='options for the evaluation\'s pytest: with '
                             '--pytest-addopts=--rootdir=. a pyproject.toml or pytest.ini that the team wrote does not '
                             'change the names the hidden tests are counted by')
        command.add_argument('--eval-slots', type=int, help='how many evaluations run on this host at a time, whichever '
                             'runner began them (default: as many as fit into 80 %% of its memory)')

    image = commands.add_parser('image', help='build a task\'s team image')
    image_options(image)
    run = commands.add_parser('run', help='run a team on a task; leaves its submission')
    image_options(run)
    run_options(run)
    evaluation = commands.add_parser('eval', help='evaluate a run\'s submission')
    evaluation.add_argument('--task', required=True)
    evaluation.add_argument('--out', required=True)
    evaluation.add_argument('--include-failed', action='store_true',
                            help='also evaluate what a run that failed had merged (never a result)')
    evaluation_options(evaluation)
    reporting = commands.add_parser('report', help='print the scores of evaluated submissions')
    reporting.add_argument('--out', required=True)
    reporting.add_argument('tasks', nargs='*')
    eval_options(reporting)
    everything = commands.add_parser('all', help='image, run, eval and report')
    image_options(everything, several=True)
    run_options(everything)
    evaluation_options(everything)
    everything.add_argument('--jobs', type=int, help='how many of several tasks run at a time (default: all)')
    everything.add_argument('--skip-image', action='store_true', help='the team image is built already')

    args = parser.parse_args(argv)
    host.check_places(args)
    host.end_on_signals()
    if args.command in ('image', 'run'):
        # The harness: the one named, else the pack's own (a run's pack; an image is built for a run's).
        pack = args.skill_config or TASK_DIR / 'skill_pack.py'
        host.pack_harness(args, host.pack_setup(pack, args.task))
    try:
        return dispatch(args)
    except KeyboardInterrupt as error:
        log(f'interrupted ({error or "Ctrl-C"})')
        return 130
    except host.Interrupted as error:
        log(f'given up: {error}')
        return 1


def dispatch(args) -> int:
    if args.command == 'image':
        build_image(args)
    elif args.command == 'run':
        run_team(args)
    elif args.command == 'eval':
        evaluate(args, Path(args.out).resolve())
    elif args.command == 'report':
        return report(args, Path(args.out).resolve())
    else:
        return run_all(args)
    return 0


if __name__ == '__main__':
    sys.exit(main())
