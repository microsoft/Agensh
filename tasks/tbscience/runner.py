#!/usr/bin/env python3
"""Run and score Terminal-Bench and Terminal-Bench-Science tasks with an agensh team (from the repository root).

A run's team works in one container of the task's team image, beside the model proxy, as every benchmark's does
(tasks/common/host.py says how). What is this benchmark's is here: the task's own images are the ones it names, or are built
from its package; the services a task has are beside the team, one set for all of it (services.py); the
team's repository starts from the task's working directory; the team has the Internet when the task has it, and sudo,
as an agent of Harbor's is root; and what is graded are the task's output files as the team's `main` has them, by the
task's own verifier (Harbor, in DeepSWE's pinned environment).

    runner.py download [--suite <file>] [--tasks-dir <new directory>]
    runner.py image    --task <name> [--harness claude|codex|copilot|pi]
    runner.py run      --task <name> --upstream <gateway> [--workers n] [--budget seconds] [--model m] ...
    runner.py eval     --out <attempt or suite directory>
    runner.py report   --out <attempt or suite directory> [--prices ...]
    runner.py suite    --upstream <gateway> --out <directory> [--task <name> ...] [--team-sizes 1 2 4 8]
                       [--trials k] [--tasks-at-once n] [--gap s]

`suite` runs a task's team sizes side by side, for --tasks-at-once tasks at a time: the next task begins when every
team of one has ended, and with --trials the whole suite is run that many times, one after another. What a team leaves
is graded meanwhile. Its attempts are in <out>/<task>/n<N>/trial-<k>/; run again it goes on with the ones that are
missing, and an attempt that was interrupted is run anew (what it left is kept beside it). An attempt's directory holds artifacts.tar and submission.json (the outputs, frozen), attempt.json (how the run went, with its
tokens), the run's own records in team/, the proxy's token ledger in usage/, and once graded evaluation.json and
harbor/. The gateway's credential is read from the environment variable --upstream-token-env names.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tasks.common import host  # noqa: E402
from tasks.deepswe import report as reporting  # noqa: E402
from tasks.deepswe.runner import NOT_GRADED, SERVICES_CPUS, SERVICES_MEMORY_MB, attempt_lock, read, set_aside, write_attempt  # noqa: E402
from tasks.common.host import die, log  # noqa: E402
from tasks.tbscience.services import Services  # noqa: E402
from tasks.tbscience.task import BUILD_ULIMIT, OUTSIDE, Task, TaskError, budget_text  # noqa: E402

TASK_DIR = ROOT / 'tasks/tbscience'
TASKS = ROOT / '.deepswe/tbscience'
PACK = TASK_DIR / 'skill_pack.py'
GRADERS = 8                             # gradings at a time, beside a suite's teams
# When the host's memory runs out a team's process is ended, and not one of the host's own.
LAST_RESORT = ('--oom-score-adj', '500')
# What the entry point leaves in the container's /out (host.save_output).
LEAVES = ('artifacts.tar', 'submission.json', 'changes.txt', 'EXPORT_FAILED', 'program.log', 'team')


def harbor(*arguments: str) -> list[str]:
    return ['uv', 'run', '--project', str(ROOT / 'tasks/deepswe'), '--frozen', 'python', str(TASK_DIR / 'grading.py'), *arguments]


def find_tasks(args) -> list[Task]:
    """The tasks named, or all of --tasks-dir, in the suite's order."""
    directory = Path(args.tasks_dir).expanduser().resolve()
    if not directory.is_dir():
        die(f'{directory} is not there: fetch the tasks first (runner.py download), or name --tasks-dir')
    listed = (read(directory / 'dataset-lock.json').get('dataset') or {}).get('task_names') or []
    named = [args.task] if isinstance(args.task, str) else args.task
    names = [name.split('/')[-1] for name in named or listed or sorted(path.name for path in directory.iterdir() if path.is_dir())]
    try:
        return [Task.load(directory / name) for name in names]
    except TaskError as error:
        die(str(error))


def team_image(task: Task, harness: str, tag: str | None = None) -> str:
    return tag or f'agensh-tbscience:{task.id}-{harness}'


def image_settings(image: str) -> dict:
    """What a task's environment image sets for its agent: the user, the program it starts, the environment."""
    config = json.loads(host.docker('image', 'inspect', '--format', '{{json .Config}}', image, capture=True).stdout)
    user = (config.get('User') or 'root').split(':')[0]
    return dict(user='root' if user == '0' else user, program=config.get('Entrypoint') or [], directory=config.get('WorkingDir') or '/',
                environment=dict(item.split('=', 1) for item in config.get('Env') or []))


def build_images(args, task: Task) -> None:
    """The task's own two images, as Harbor would build them, and on its environment the team's."""
    for kind, folder in (('environment', 'environment'), ('verifier', 'tests')):
        name = task.image_name(kind)
        if host.image_id(name) is None:
            log(f'{"pulling" if task.prebuilt.get(kind) else "building"} {name}')
            if task.prebuilt.get(kind):
                host.docker('pull', '--quiet', name)
            else:
                host.docker('build', '--ulimit', BUILD_ULIMIT, '-t', name, str(task.path / folder))
    if task.compose:
        Services(task, 'images').pull()
    outside = ' '.join(f'{path}|{place}' for path, place in task.outputs if place.startswith(OUTSIDE + '/'))
    graded = ' '.join(place for _, place in task.outputs if place != '.' and not place.startswith(OUTSIDE + '/'))
    image, user = team_image(task, args.harness, args.tag), image_settings(task.image)['user']
    if task.has_program and user != 'root':
        die(f'{task.name}: this runner starts a task\'s own program as root, and the task has its agent be {user}')
    host.build_image(dockerfile=TASK_DIR / 'docker/Dockerfile', base=task.image, image=image, harness=args.harness,
                     version=host.harness_release(args.harness, args.harness_version),
                     arguments=dict(WORKSPACE=task.workspace, OUTSIDE=outside, GRADED=graded,
                                    AGENT_USER=user))
    probe = host.probe(image, 'test "$(id -u)" != 0 && git -C /opt/tbscience/workspace rev-parse HEAD && { agensh doctor >/dev/null || { agensh doctor >&2; false; }; } '
                              '&& /opt/agensh/opt/venv/bin/python /opt/agensh/app/tasks/deepswe/docker/workspace_python.py verify')
    if probe.returncode:
        die(f'{image} is not usable:\n{(probe.stderr or probe.stdout).strip()[-800:]}')
    host.check_harness(image, args, args.skill_config or PACK, task.name)
    log(f'built {image}')


def run_attempt(args, task: Task, workers: int | None, out: Path | None, trial: int = 1, echo: bool = True) -> Path:
    pack = args.skill_config or PACK
    setup = host.pack_setup(pack, task.name)
    workers = int(workers if workers is not None else setup.get('workers') or 4)
    seconds = float(args.budget if args.budget is not None else task.budget)
    if workers < 1 or not seconds >= 60:
        die('a team has one worker at least, and a run lasts a minute at least')
    image, name = team_image(task, args.harness, args.tag), host.run_name('tbscience', task.id[:32].strip('-_'))
    out = (out or ROOT / 'out/tbscience' / name).resolve()
    if any((out / entry).exists() for entry in ('attempt.json', 'submission.json', 'config.json')):
        die(f'{out} already holds an attempt: name another --out')
    services, settings = Services(task, name) if task.compose else None, image_settings(task.image)
    check = (services.main.get('healthcheck') or {}).get('test') if services else None
    # Harbor keeps the environment up with this command, which the image's own program is given.
    program = dict(command=[*settings['program'], 'sh', '-c', 'sleep infinity'], directory=settings['directory'],
                   check=check and (['sh', '-c', check[1]] if check[0] == 'CMD-SHELL' else check[1:])) if task.has_program else None
    path = settings['environment'].get('PYTHONPATH', '')
    config = dict(task=task.name, workspace=task.workspace, outputs=task.outputs, records=task.records,
                  services=services.names if services else [], program=program, agent_user=settings['user'],
                  # (Not what they are: Services.finish says why.)
                  commands_seconds=sum(limit + 60 for service, _, limit in task.hooks if service == 'main'),
                  tool_servers=task.tool_servers, internet=task.internet, verifier_internet=task.verifier_internet, seconds=seconds, budget=budget_text(seconds),
                  worker_env={'PYTHONPATH': re.sub(rf'(?<![^:]){re.escape(task.workspace)}(?=[/:]|$)', '{workspace}', path)}
                  if task.workspace in path else {},
                  instruction=task.instruction, workers=workers, **host.team_settings(args, setup, pack))
    limits = host.container_limits(host.limit(args.memory, host.memory_limit(task.memory_mb * workers + SERVICES_MEMORY_MB)),
                                   host.limit(args.cpus, host.cpu_limit(task.cpus * workers + SERVICES_CPUS)), args.pids)
    log(f'{task.name}: {workers} {args.harness} worker(s) for {budget_text(seconds)} at most in {image}; output in {out}')
    with attempt_lock(out):
        code = host.run_team(args, image=image, name=name, out=out, config=config, seconds=seconds, leaves=LEAVES,
                             limits=[*limits, *LAST_RESORT, '--ulimit', BUILD_ULIMIT], echo=echo,
                             environment={**task.environment, **(services.environment() if services else {})}, services=services,
                             record=dict(task_dir=str(task.path), task_image=task.image, task_image_id=host.image_id(task.image)),
                             internet=task.internet, isolation=() if settings['user'] == 'root' else host.ISOLATION)
        if task.records and not (out / 'services.json').is_file() and (out / 'submission.json').is_file():
            (out / 'submission.json').rename(out / 'submission.incomplete.json')    # what is graded is not all here
        attempt = write_attempt(out, task, config, trial, code)
    log(f'{task.name}, {workers} worker(s): {attempt["state"]} ({attempt["reason"]}), {attempt["merged"]} pull request(s) merged; '
        f'{host.calls_said(attempt["usage"])}')
    return out


def evaluate(out: Path, include_failed: bool = False) -> int:
    """Grade the attempt, or every attempt of a suite; 0 when all that could be graded were."""
    failed, directories = 0, reporting.attempts(out)
    if not directories:
        die(f'{out} holds no attempt')
    for directory in directories:
        task = read(directory / 'run.json').get('task_dir')
        if not task or not Path(task).is_dir():
            die(f'the task of {directory} is not where its run.json says ({task})')
        failed += host.run_group(harbor('grade', '--attempt', str(directory), '--task-dir', task,
                                        *(['--include-failed'] if include_failed else []))) not in (0, NOT_GRADED)
    return 1 if failed else 0


def given_prices(text: str | None) -> dict | None:
    try:
        return reporting.parse_prices(text)
    except ValueError as error:
        die(str(error))


def report(out: Path, prices: str | None) -> None:
    """DeepSWE's report, and before it a line for each task: what became of each team size's attempts."""
    summary = reporting.summarize(out, given_prices(prices))
    if not summary['attempts']:
        die(f'{out} holds no attempt')
    summary['submission_unit'] = 'the graded outputs on main, one submission per team'
    (out / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    sizes, tasks = sorted({item['workers'] for item in summary['attempts']}), {}
    for item in sorted(summary['attempts'], key=lambda item: item['trial']):
        tasks.setdefault(item['task'].split('/')[-1], {}).setdefault(item['workers'], []).append(item)

    def cell(items: list[dict]) -> str:
        said = ' '.join({1: 'pass', 0: 'fail'}.get(item['reward'], item['state'] if item['state'] != 'exported' else 'not graded')
                        for item in items)
        hours, cost = (reporting.mean_known([item[key] for item in items]) for key in ('latency_seconds', 'cost_usd'))
        return said + (f' {hours / 3600:.1f} h' if hours else '') + (f' ${cost:.0f}' if cost is not None else '')

    print('| Task | ' + ' | '.join(f'{size} agent{"s" if size > 1 else ""}' for size in sizes) + ' |\n|---|' + '---|' * len(sizes))
    for name, cells in tasks.items():
        print(f'| {name} | ' + ' | '.join(cell(cells.get(size, [])) for size in sizes) + ' |')
    print('\n' + reporting.markdown(summary), end='')


def suite(args) -> int:
    tasks, out, sizes = find_tasks(args), Path(args.out).resolve(), args.team_sizes or [1, 2, 4, 8]
    if args.tag or len(set(sizes)) != len(sizes):
        die('a suite has distinct team sizes, and an image of its own for each task (no --tag)')
    if min(sizes) < 1 or args.trials < 1 or args.tasks_at_once < 1 or args.gap < 0:
        die('a suite has teams of one worker at least, one trial and one task at a time')
    given_prices(args.prices)
    if not args.skip_image:
        for task in tasks:
            build_images(args, task)
    failures, lock, due = [], threading.Lock(), 0.0

    def attempt(task: Task, size: int, trial: int) -> None:
        nonlocal due
        directory = out / task.id / f'n{size}' / f'trial-{trial:03d}'
        if (directory / 'attempt.json').is_file() or host.STOP.is_set():
            return
        with lock:                                  # --gap seconds between two starts
            begins = max(due, time.monotonic())
            due = begins + args.gap
        if host.STOP.wait(max(0.0, begins - time.monotonic())):
            return
        try:
            set_aside(directory, LEAVES)
            # (Of its own: what the pack sets for this task alone is written into them.)
            run_attempt(argparse.Namespace(**vars(args)), task, size, directory, trial, echo=False)
            if not host.STOP.is_set():
                graders.submit(grade, task, size, trial, directory)
        except (SystemExit, host.Interrupted, KeyboardInterrupt, OSError, subprocess.SubprocessError) as error:
            failures.append(f'{task.id} n={size} trial {trial}: {error}')
            log(f'{task.id}, {size} worker(s), trial {trial}: not run: {error}')

    def grade(task: Task, size: int, trial: int, directory: Path) -> None:
        if not host.STOP.is_set():
            host.run_group(harbor('grade', '--attempt', str(directory), '--task-dir', str(task.path)))
            log(f'{task.id}, {size} worker(s), trial {trial}: graded, reward {read(directory / "evaluation.json").get("reward")}')

    def one_task(task: Task, trial: int) -> None:
        with ThreadPoolExecutor(max_workers=len(sizes)) as teams:
            for running in [teams.submit(attempt, task, size, trial) for size in sizes]:
                running.result()

    log(f'{len(tasks)} task(s) at team sizes {sizes}, {args.trials} trial(s), {args.tasks_at_once} task(s) at a time: up to '
        f'{args.tasks_at_once * sum(sizes)} workers at work')
    with ThreadPoolExecutor(max_workers=GRADERS) as graders, ThreadPoolExecutor(max_workers=args.tasks_at_once) as pool:
        futures = [pool.submit(one_task, task, trial) for trial in range(1, args.trials + 1) for task in tasks]
        try:
            for running in futures:
                running.result()
        except BaseException:
            host.STOP.set()
            log('interrupted: no further team is started, and the ones at work are stopped')
            pool.shutdown(wait=True, cancel_futures=True)
            graders.shutdown(wait=True, cancel_futures=True)
            raise
    ungraded = 0
    if reporting.attempts(out):
        ungraded = evaluate(out)
        report(out, args.prices)
    for failure in failures:
        log(f'not run: {failure}')
    return 1 if failures or ungraded else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='runner.py', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    prices = 'the model\'s prices in US dollars per million tokens: input=..,cached_input=..,cache_write=..,output=..'

    def options(command, *, task: str | None, run: bool = False, workers: str | None = None) -> None:
        command.add_argument('--tasks-dir', default=str(TASKS), help='the downloaded tasks (default .deepswe/tbscience)')
        if task == 'one':
            command.add_argument('--task', required=True, help='the task\'s name, with or without its organization')
        elif task:
            command.add_argument('--task', action='append', help='a task to run (repeatable; default: all in --tasks-dir)')
        host.image_options(command)
        if run:
            host.gateway_options(command)
            host.team_options(command, workers=workers)
            command.add_argument('--budget', type=float, help='a run\'s length in seconds at most (default: the task\'s own)')
            own = 'default: the task\'s own for each worker, and the services\' share'
            host.container_options(command, memory=own, cpus=f' ({own}; 0: no limit)')

    downloading = commands.add_parser('download', help='fetch a suite\'s pinned tasks (no model call)')
    downloading.add_argument('--suite', default=str(TASK_DIR / 'configs/tbscience.yaml'))
    downloading.add_argument('--tasks-dir', default=str(TASKS))
    options(commands.add_parser('image', help='build a task\'s images'), task='one')
    run = commands.add_parser('run', help='run a team on a task; leaves its frozen outputs')
    options(run, task='one', run=True, workers='the team\'s size (default: the pack\'s, 4)')
    run.add_argument('--out', help='the attempt\'s directory (default out/tbscience/<run>)')
    evaluation = commands.add_parser('eval', help='grade frozen outputs with the task\'s verifier')
    evaluation.add_argument('--out', required=True, help='an attempt\'s directory, or a suite\'s')
    evaluation.add_argument('--include-failed', action='store_true', help='also what a failed attempt had merged (never a result)')
    reporter = commands.add_parser('report', help='print the scores of attempts')
    reporter.add_argument('--out', required=True, help='an attempt\'s directory, or a suite\'s')
    reporter.add_argument('--prices', help=prices)
    whole = commands.add_parser('suite', help='every task at every team size, graded, then the report')
    options(whole, task='many', run=True)
    whole.add_argument('--out', required=True, help='the suite\'s directory')
    whole.add_argument('--team-sizes', type=int, nargs='+', help='the team sizes of every task, side by side (default 1 2 4 8)')
    whole.add_argument('--trials', type=int, default=1, help='attempts at every task for each team size (default 1)')
    whole.add_argument('--tasks-at-once', type=int, default=1, help='tasks at a time (default 1)')
    whole.add_argument('--gap', type=float, default=10.0, help='seconds between the starts of two teams (default 10)')
    whole.add_argument('--skip-image', action='store_true', help='the images are built already')
    whole.add_argument('--prices', help=prices)
    args = parser.parse_args(argv)
    host.check_places(args)
    host.end_on_signals()
    try:
        if args.command == 'download':
            return subprocess.run(harbor('download', '--suite', str(Path(args.suite).resolve()), '--tasks-dir',
                                         str(Path(args.tasks_dir).expanduser().resolve()))).returncode
        if args.command == 'eval':
            return evaluate(Path(args.out).resolve(), args.include_failed)
        if args.command == 'report':
            report(Path(args.out).resolve(), args.prices)
            return 0
        host.pack_harness(args, host.pack_setup(args.skill_config or PACK))
        if args.command == 'suite':
            return suite(args)
        task, = find_tasks(args)
        if args.command == 'image':
            build_images(args, task)
            return 0
        out = run_attempt(args, task, args.workers, Path(args.out) if args.out else None)
        return 0 if read(out / 'attempt.json').get('state') == 'exported' else 1
    except KeyboardInterrupt as error:
        log(f'interrupted ({error or "Ctrl-C"})')
        return 130
    except host.Interrupted as error:
        log(f'given up: {error}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
