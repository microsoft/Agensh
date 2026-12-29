#!/usr/bin/env python3
"""Run and score DeepSWE tasks with an agensh team (from the repository root).

A run's team works in one container of the task's team image, beside the model proxy, as every benchmark's
does (tasks/common/host.py says how). What is DeepSWE's is here: the team image is the task's own image with the
skill and one harness's command in it; the team's repository starts from the task's /app at its base commit,
and every worker's checkout as a copy of /app, with what the task's image installed there; a run lasts the
task's budget, and its result is one patch, the team's `main` against the base commit, which the benchmark's
own verifier grades (Harbor, in the pinned environment beside this file).

    runner.py download [--suite <file>] [--tasks-dir <new directory>]
    runner.py image    --task <name> [--harness claude|codex|copilot|pi] [--harness-version <release>]
    runner.py run      --task <name> --upstream <gateway> [--workers n] [--budget seconds] [--model m] ...
    runner.py eval     --out <attempt or suite directory>
    runner.py report   --out <attempt or suite directory> [--prices ...]
    runner.py all      --task <name> --upstream <gateway> ...        image, run, eval and report
    runner.py suite    --upstream <gateway> --out <directory> [--task <name> ...] [--team-sizes 1 2 4]
                       [--trials k] [--jobs j] ...                   every task at every team size, then the report
                       [--chain n] [--gap s] [--max-workers w] [--graders g]   how the attempts follow one another

    --tasks-dir   where `download` put the suite's tasks (default .deepswe/tasks)
    --task        a task of it, by its name (datacurve/termenv-preserve-ansi-resets) or the name without its
                  organization; its image (task.toml: docker_image) is pulled when it is not on this host
    --upstream    the model gateway's address, without the API's own path (/v1/...); its credential is read
                  from the environment variable --upstream-token-env names (default UPSTREAM_AUTH_TOKEN) and
                  goes to the proxy alone, never into the team's container or onto a command line

`download` and `eval` make no model call. An attempt's directory holds model.patch and submission.json (the
team's main, frozen), attempt.json (how the run went, with its tokens), the run's own records in team/, the
proxy's token ledger in usage/, team.log and proxy.log, and once graded evaluation.json and harbor/
(report.py says how attempts are scored). `suite` keeps its attempts in <out>/<task>/n<N>/trial-<k>/, and
leaves alone the ones that are there already: run again, it goes on with the ones that are missing. An
attempt that was interrupted (its runner was stopped before the attempt was recorded) is run anew; what it
left is kept beside it as trial-<k>.interrupted-<time>, and its containers are removed (one that still
holds the attempt's output, because it could not be copied, gives it up first). A runner that is
interrupted (Ctrl-C, SIGTERM, a closed terminal) stops the team of every attempt under way, which exports
what it had merged, takes the output before it removes the containers, and starts no further attempt.

`suite` runs its attempts --jobs at a time, each graded before the next one begins: a team size after another,
and in it a trial after another, in the tasks' order. With `--chain n` it runs as many chains at a time, each a
team size's attempts at n tasks that follow one another in the suite, every trial's chains one task further on
than those of the trial before, so that the trials are at different tasks at a time (but for the time by which
their chains start apart; n is to be the number of trials at least). `--gap` is the seconds between two starts, `--max-workers` the workers at work at a time,
and `--graders` how many attempts are graded at a time beside the others, which then do not wait for it.
AGENSH_DOCKER names the docker command when it is not `docker`.

Exit status: 0 when the command did what it says. `run` and `all` end with 1 when the attempt failed; `eval`,
`all` and `suite` when a grading ended in an error; `suite` also when an attempt could not be run. An attempt
of a suite that was run and failed is an outcome like the others: the report counts it.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tasks.common import host  # noqa: E402
from tasks.deepswe import report as reporting  # noqa: E402
from tasks.deepswe.task import Task, TaskError, budget_text, find_task, find_tasks  # noqa: E402
from tasks.common.host import die, log  # noqa: E402

TASK_DIR = ROOT / 'tasks/deepswe'
SUITE = TASK_DIR / 'configs/deepswe-hard.yaml'
TASKS = ROOT / '.deepswe/tasks'
# What a team's services take beside its workers: the team's container gets this on top of the task's own
# allowance for each worker.
SERVICES_CPUS = 2
SERVICES_MEMORY_MB = 4096
# grading.py's exit status when an attempt had nothing to grade (no submission, or it did not finish).
NOT_GRADED = 3
# What the entry point leaves in the container's /out (host.save_output).
LEAVES = ('model.patch', 'submission.json', 'new_test.patch', 'EXPORT_FAILED', 'team')
# In a container of the team image, as the team's user and without a network: the user is not root and
# cannot become it, the checkout is the task's base commit, unchanged and not the team's to change, the
# skill is installed, and what the image installed in development mode follows a session's checkout.
PROBE = r'''set -e
test "$(id -u)" != 0 || { echo 'the team would run as root' >&2; exit 1; }
if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then echo 'the team can become root' >&2; exit 1; fi
test -d /app/.git || { echo 'no repository at /app' >&2; exit 1; }
if test -w /app; then echo '/app can be changed by the team' >&2; exit 1; fi
git="git --no-optional-locks -c safe.directory=/app -C /app"
head="$($git rev-parse HEAD)"
test "$head" = "$1" || { echo "/app is at $head, not at the task's base commit $1" >&2; exit 1; }
test -z "$($git status --porcelain --untracked-files=no)" || { echo '/app has changes to tracked files' >&2; exit 1; }
agensh doctor >/dev/null || { agensh doctor >&2; exit 1; }
/opt/agensh/opt/venv/bin/python /opt/agensh/app/tasks/deepswe/docker/workspace_python.py verify
'''


def harbor(*arguments: str) -> list[str]:
    """grading.py in the pinned Harbor environment beside it."""
    return ['uv', 'run', '--project', str(TASK_DIR), '--frozen', 'python', str(TASK_DIR / 'grading.py'), *arguments]


def read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def load_task(tasks_dir: str | Path, name: str) -> Task:
    directory = Path(tasks_dir).expanduser().resolve()
    if not directory.is_dir():
        die(f'{directory} is not there: fetch the tasks first (runner.py download), or name --tasks-dir')
    try:
        return find_task(directory, name)
    except TaskError as error:
        die(str(error))


def team_image(task: Task, harness: str, tag: str | None = None) -> str:
    return tag or f'agensh-deepswe:{task.id}-{harness}'


# ---- download

def download(args) -> int:
    return subprocess.run(harbor('download', '--suite', str(Path(args.suite).resolve()),
                                 '--tasks-dir', str(Path(args.tasks_dir).expanduser().resolve()))).returncode


# ---- image

def build_image(args, task: Task) -> str:
    """The task's team image: built once for a task and a harness, whatever the team's size."""
    if host.image_id(task.image) is None:
        log(f'pulling {task.image}')
        host.docker('pull', task.image)
    image = team_image(task, args.harness, args.tag)
    host.build_image(dockerfile=TASK_DIR / 'docker/Dockerfile', base=task.image, image=image, harness=args.harness,
                     version=host.harness_release(args.harness, args.harness_version))
    probe = host.probe(image, PROBE, task.base_commit)
    if probe.returncode:
        die(f'{image} is not usable:\n{(probe.stderr or probe.stdout).strip()[-800:]}')
    host.check_harness(image, args, args.skill_config or TASK_DIR / 'skill_pack.py', task.name)
    log(f'built {image}: {probe.stdout.strip().splitlines()[-1] if probe.stdout.strip() else "checked"}')
    return image


# ---- run

def write_attempt(out: Path, task: Task, config: dict, trial: int, code: int) -> dict:
    """How the attempt went (<out>/attempt.json). It is `exported` when its run came to its end and the team's
    main was frozen; anything else is `failed`, an error and not a zero, and so is an attempt whose model
    gateway had stopped serving it (host.gateway_lost)."""
    result = read(out / 'team/result.json')
    submitted = (out / 'submission.json').is_file()
    usage = host.usage_totals(out / 'usage/usage.jsonl')
    lost = host.gateway_lost(usage)
    exported = submitted and result.get('state') == 'done' and not lost
    attempt = dict(
        task=task.name, workers=config['workers'], trial=trial, harness=config['harness'], model=config.get('model'),
        effort=config.get('effort'), budget_seconds=config['seconds'], state='exported' if exported else 'failed',
        run_state=result.get('state'),
        reason=lost or result.get('reason') or f'the team\'s container ended with status {code}',
        started=result.get('started'), ended=result.get('ended'), partial_submission=submitted and not exported,
        merged=len((result.get('repository') or {}).get('merged') or []), usage=usage)
    (out / 'attempt.json').write_text(json.dumps(attempt, indent=2) + '\n')
    return attempt


@contextlib.contextmanager
def attempt_lock(out: Path):
    """An attempt's directory is one runner's at a time."""
    out.mkdir(parents=True, exist_ok=True)
    with (out / 'attempt.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            die(f'{out} is an attempt another runner is running')
        yield


def set_aside(directory: Path, leaves=LEAVES) -> Path | None:
    """What an attempt that was interrupted left (its runner was stopped before it wrote attempt.json): its
    containers and its network are removed, by the name the attempt recorded, and its directory is kept
    beside the place the attempt is run anew in. None when it left nothing.

    The team's container of such an attempt may be one the runner kept because it holds the only copy of
    the team's work (its output could not be copied when the run ended): what it holds is taken into the
    directory before it is removed, and when that cannot be done either, the attempt is left as it is."""
    if not directory.is_dir():
        return None
    with attempt_lock(directory):
        # Looked at with the directory held: another runner may have finished the attempt meanwhile.
        left = [entry.name for entry in directory.iterdir() if entry.name != 'attempt.lock']
        if not left or 'attempt.json' in left:
            return None
        name = str(read(directory / 'run.json').get('name') or '')
        if name.startswith('agensh-'):
            team = f'{name}-team'
            state = host.container_state(team)
            if state is not None and state[0] not in ('exited', 'dead', 'created'):
                log(f'the team of an interrupted attempt is still at work in {team}: it is stopped, and exports what '
                    f'it had merged (up to {host.STOP_SECONDS // 60} minutes)')
                host.docker('stop', '-t', str(host.STOP_SECONDS), team, check=False, capture=True)
                state = host.container_state(team)
            if state is None and not host.container_gone(team) or state is not None and state[0] not in ('exited', 'dead', 'created'):
                die(f'{directory} was left by an attempt whose container {team} may hold the team\'s work, and '
                    f'{"did not stop" if state else "Docker does not say what it is doing"}: run it again once it has ended')
            if state is not None and state[0] in ('exited', 'dead'):
                if not host.save_output(team, f'{name}-proxy', directory, False, leaves):
                    die(f'{directory} was left by an attempt whose output is still in the container {team} and '
                        f'cannot be copied from it: take it (`docker cp {team}:/out/. <directory>`) and remove the '
                        f'container (`docker rm -f {team}`), or make room, before the attempt is run again')
                log(f'the output of {team}, which was still in its container, is in {directory}')
            host.remove_run(name)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        aside, number = directory.with_name(f'{directory.name}.interrupted-{stamp}'), 1
        while aside.exists():
            number += 1
            aside = directory.with_name(f'{directory.name}.interrupted-{stamp}-{number}')
        directory.rename(aside)
    log(f'{directory.parent.parent.name}/{directory.parent.name}/{directory.name} was interrupted: what it left '
        f'is kept as {aside.name}')
    return aside


def run_attempt(args, task: Task, echo: bool = True) -> Path:
    pack = args.skill_config or TASK_DIR / 'skill_pack.py'
    setup = host.pack_setup(pack, task.name)
    if args.workers is not None and args.workers < 1:
        die('--workers is 1 at least')
    workers = int(args.workers if args.workers is not None else setup.get('workers') or 4)
    seconds = float(args.budget if args.budget is not None else task.budget)
    if not seconds >= 60:
        die('--budget is in seconds, and a run lasts a minute at least')
    image = team_image(task, args.harness, args.tag)
    name = host.run_name('deepswe', task.id[:32].strip('-_'))
    out = (Path(args.out) if args.out else ROOT / 'out/deepswe' / name).resolve()
    if any((out / entry).exists() for entry in ('attempt.json', 'submission.json')):
        die(f'{out} already holds an attempt: grade it (runner.py eval) or name another --out')
    if (out / 'config.json').exists():
        die(f'{out} holds what an attempt that was interrupted left: remove it or name another --out '
            '(`runner.py suite` sets it aside itself)')
    config = dict(task=task.name, repository=task.repository, base_commit=task.base_commit, seconds=seconds,
                  budget=budget_text(seconds), instruction=task.instruction, workers=workers,
                  **host.team_settings(args, setup, pack))
    # One container for the team: the task's own allowance for each worker (or the pack's), and the services' share.
    worker_memory = setup.get('worker_memory_mb') or task.memory_mb
    limits = host.container_limits(
        host.limit(args.memory, host.memory_limit(worker_memory * workers + SERVICES_MEMORY_MB)),
        host.limit(args.cpus, host.cpu_limit(task.cpus * workers + SERVICES_CPUS)), args.pids)
    log(f'{task.name}: {workers} {args.harness} worker(s) for {seconds / 60:g} min in {image}; output in {out}')
    with attempt_lock(out):
        code = host.run_team(args, image=image, name=name, out=out, config=config, seconds=seconds, leaves=LEAVES, limits=limits,
                             environment=task.environment, echo=echo,
                             record=dict(task_dir=str(task.path), task_image=task.image,
                                         task_image_id=host.image_id(task.image), trial=args.trial))
        attempt = write_attempt(out, task, config, args.trial, code)
    if attempt['state'] == 'exported':
        log(f'{task.name}: main is frozen in {out / "model.patch"} ({attempt["merged"]} pull request(s) merged)')
    else:
        log(f'{task.name}: the attempt failed ({attempt["reason"]}): see {out / "team.log"}')
    return out


# ---- eval and report

def attempt_task(out: Path, tasks_dir: str | Path) -> Task:
    """The task an attempt is at: the one it ran on, where its directory is still there."""
    recorded = read(out / 'run.json').get('task_dir')
    try:
        if recorded and (Path(recorded) / 'task.toml').is_file():
            return Task.load(Path(recorded))
        name = read(out / 'attempt.json').get('task') or read(out / 'config.json').get('task')
        if not name:
            die(f'{out} does not say which task it is an attempt at')
        return find_task(Path(tasks_dir).expanduser().resolve(), name)
    except TaskError as error:
        die(str(error))


def evaluate(args, out: Path) -> int:
    """Grade the attempt, or every attempt of a suite; 0 when all that could be graded were."""
    directories = reporting.attempts(out)
    if not directories:
        die(f'{out} holds no attempt')
    failed = 0
    for directory in directories:
        task = attempt_task(directory, args.tasks_dir)
        failed += host.run_group(harbor('grade', '--attempt', str(directory), '--task-dir', str(task.path),
                                        *(['--include-failed'] if args.include_failed else []))) not in (0, NOT_GRADED)
    return 1 if failed else 0


def given_prices(args) -> dict | None:
    try:
        return reporting.parse_prices(getattr(args, 'prices', None))
    except ValueError as error:
        die(str(error))


def report(args, out: Path) -> int:
    summary = reporting.summarize(out, given_prices(args))
    if not summary['attempts']:
        die(f'{out} holds no attempt')
    (out / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(reporting.markdown(summary), end='')
    return 0


# ---- a suite

def suite_tasks(args) -> list[Task]:
    """The suite's tasks: the ones named, or all that were downloaded, in the suite's order."""
    directory = Path(args.tasks_dir).expanduser().resolve()
    if not directory.is_dir():
        die(f'{directory} is not there: fetch the tasks first (runner.py download), or name --tasks-dir')
    try:
        if args.task:
            return [find_task(directory, name) for name in args.task]
        found = find_tasks(directory)
        listed = (read(directory / 'dataset-lock.json').get('dataset') or {}).get('task_names') or sorted(found)
        return [Task.load(found[name]) for name in listed if name in found]
    except TaskError as error:
        die(str(error))


def suite(args) -> int:
    tasks = suite_tasks(args)
    if not tasks:
        die(f'{args.tasks_dir} holds no task')
    sizes = args.team_sizes or [1, 2, 4]
    if len(set(sizes)) != len(sizes) or min(sizes) < 1:
        die('--team-sizes are distinct team sizes, of one worker at least')
    if args.tag:
        die('--tag names one image, and a suite has one for each task: leave it out')
    out = Path(args.out).resolve()
    given_prices(args)
    if args.max_workers and args.max_workers < max(sizes):
        die(f'--max-workers {args.max_workers} leaves no room for a team of {max(sizes)}')
    rounds = [(trial, size) for size in sizes
              for trial in range(1, (args.single_trials or args.trials if size == 1 else args.trials) + 1)]
    if args.chain:
        rounds.sort(key=lambda one: one[0])         # every team size's first trial, then every one's second
    length, chains = args.chain or 1, []
    for trial, size in rounds:
        for start in range(0, len(tasks), length):
            group = tasks[start:start + length]
            first = (trial - 1) % len(group)
            chains.append([(task, size, trial, out / task.id / f'n{size}' / f'trial-{trial:03d}')
                           for task in group[first:] + group[:first]])
    planned = sum(chains, [])
    chains = [missing for chain in chains if (missing := [item for item in chain if not (item[3] / 'attempt.json').is_file()])]
    pending = sum(chains, [])
    log(f'{len(planned)} attempt(s): {len(tasks)} task(s) at team sizes {sizes}; {len(planned) - len(pending)} '
        f'are there already; {args.jobs} {"chains " if args.chain else ""}at a time')
    if not args.skip_image:
        for task in {item[0].name: item[0] for item in pending}.values():
            build_image(args, task)
    failures, lock = [], threading.Lock()
    room, at_work, due = threading.Condition(), 0, 0.0
    graders = ThreadPoolExecutor(max_workers=args.graders) if args.graders else None

    def grade(task, directory) -> None:
        if not host.STOP.is_set():
            try:
                host.run_group(harbor('grade', '--attempt', str(directory), '--task-dir', str(task.path)))
            except KeyboardInterrupt:
                pass        # the next suite grades it

    def attempt(item) -> None:
        task, size, trial, directory = item
        if host.STOP.is_set():
            return
        mine = argparse.Namespace(**vars(args))
        mine.workers, mine.trial, mine.out, mine.tag = size, trial, str(directory), None
        try:
            set_aside(directory)
            if (directory / 'attempt.json').is_file():
                log(f'{task.name} n={size} trial {trial} is there already: another runner ran it meanwhile')
                return
            run_attempt(mine, task, echo=args.jobs == 1)
            # Told to end as the attempt ended, it is the next suite's to grade.
            graders.submit(grade, task, directory) if graders else grade(task, directory)
        except SystemExit as error:
            with lock:
                failures.append(f'{directory.relative_to(out)}: {error}')
            log(f'{task.name} n={size} trial {trial} was not run: {error}')
        except host.Interrupted as error:
            # Its team was stopped and its output taken; it is run anew by the next `suite` on this directory.
            with lock:
                failures.append(f'{directory.relative_to(out)}: interrupted ({error})')
            log(f'{task.name} n={size} trial {trial} was interrupted: {error}')
        except (OSError, subprocess.SubprocessError) as error:
            # A disk that is full, say: the other attempts go on.
            with lock:
                failures.append(f'{directory.relative_to(out)}: {error}')
            log(f'{task.name} n={size} trial {trial} came to nothing: {error}')

    def run_chain(chain) -> None:
        nonlocal at_work, due
        size = chain[0][1]
        with room:
            room.wait_for(lambda: host.STOP.is_set() or not args.max_workers or at_work + size <= args.max_workers)
            at_work += size
            begins = max(due, time.monotonic())
            due = begins + args.gap
        try:
            host.STOP.wait(max(0.0, begins - time.monotonic()))
            for item in chain:
                attempt(item)
        finally:
            with room:
                at_work -= size
                room.notify_all()

    pool = ThreadPoolExecutor(max_workers=args.jobs)
    futures = [pool.submit(run_chain, chain) for chain in chains]
    try:
        for running in futures:
            running.result()
    except BaseException as error:
        # No further attempt is started; the ones under way stop their team and take its output.
        host.STOP.set()
        with room:
            room.notify_all()
        log(f'interrupted ({error or "Ctrl-C"}): no further attempt is started, and the '
            f'{sum(running.running() for running in futures)} under way are being stopped')
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown()
    if graders:
        graders.shutdown()
    code = 1
    if reporting.attempts(out):
        # What an earlier pass left ungraded is graded now.
        mine = argparse.Namespace(**vars(args), include_failed=False)
        ungraded = evaluate(mine, out)
        code = report(args, out) or ungraded
    else:
        log(f'{out} holds no attempt: none was run')
    for failure in failures:
        log(f'not run: {failure}')
    return 1 if failures else code


# ---- the command line

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='runner.py', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)

    def tasks_options(command):
        command.add_argument('--tasks-dir', default=str(TASKS), help='the downloaded tasks (default .deepswe/tasks)')

    def image_options(command, task: bool = True):
        tasks_options(command)
        if task:
            command.add_argument('--task', required=True, help='the task\'s name, with or without its organization')
        host.image_options(command)

    def run_options(command, workers: bool = True):
        host.gateway_options(command)
        host.team_options(command, workers='the team\'s size (default: the pack\'s, 4)' if workers else None)
        command.add_argument('--budget', type=float, help='the run\'s length in seconds (default: the task\'s own)')
        own = 'default: the task\'s own for each worker, and the services\' share'
        host.container_options(command, memory=own, cpus=f' ({own}; 0: no limit)')

    downloading = commands.add_parser('download', help='fetch a suite\'s pinned tasks (no model call)')
    downloading.add_argument('--suite', default=str(SUITE), help='the suite (default configs/deepswe-hard.yaml)')
    tasks_options(downloading)
    image = commands.add_parser('image', help='build a task\'s team image')
    image_options(image)
    run = commands.add_parser('run', help='run a team on a task; leaves its frozen submission')
    image_options(run)
    run_options(run)
    run.add_argument('--out', help='the attempt\'s directory (default out/deepswe/<run>)')
    run.add_argument('--trial', type=int, default=1, help='which trial of the task this is, for the report')
    evaluation = commands.add_parser('eval', help='grade frozen submissions with the benchmark\'s verifier')
    evaluation.add_argument('--out', required=True, help='an attempt\'s directory, or a suite\'s')
    evaluation.add_argument('--include-failed', action='store_true',
                            help='also grade what an attempt that failed had merged (never a result)')
    tasks_options(evaluation)
    reporter = commands.add_parser('report', help='print the scores of attempts')
    reporter.add_argument('--out', required=True, help='an attempt\'s directory, or a suite\'s')
    reporter.add_argument('--prices', help='the model\'s prices in US dollars per million tokens: '
                          'input=..,cached_input=..,cache_write=..,output=..')
    everything = commands.add_parser('all', help='image, run, eval and report')
    image_options(everything)
    run_options(everything)
    everything.add_argument('--out', help='the attempt\'s directory (default out/deepswe/<run>)')
    everything.add_argument('--trial', type=int, default=1, help=argparse.SUPPRESS)
    everything.add_argument('--skip-image', action='store_true', help='the team image is built already')
    everything.add_argument('--prices', help='as for report')
    whole = commands.add_parser('suite', help='every task at every team size, graded, then the report')
    image_options(whole, task=False)
    whole.add_argument('--task', action='append', help='a task to run (repeatable; default: all in --tasks-dir)')
    run_options(whole, workers=False)
    whole.add_argument('--out', required=True, help='the suite\'s directory')
    whole.add_argument('--team-sizes', type=int, nargs='+', help='the team sizes to run (default 1 2 4)')
    whole.add_argument('--trials', type=int, default=1, help='attempts of every task at each team size (default 1)')
    whole.add_argument('--single-trials', type=int, help='attempts for the one-agent team (default: --trials)')
    whole.add_argument('--jobs', type=int, default=1, help='attempts, or chains, that run at a time (default 1)')
    whole.add_argument('--chain', type=int, help='run the attempts in chains of this many tasks, each trial\'s a task further on')
    whole.add_argument('--gap', type=float, default=0.0, help='seconds between the starts of two attempts, or chains (default 0)')
    whole.add_argument('--max-workers', type=int, help='workers at work at a time, over all teams (default: no limit)')
    whole.add_argument('--graders', type=int, help='grade this many attempts at a time, beside the ones that run '
                                                   '(default: each before the next one begins)')
    whole.add_argument('--skip-image', action='store_true', help='the team images are built already')
    whole.add_argument('--prices', help='as for report')

    args = parser.parse_args(argv)
    host.check_places(args)
    host.end_on_signals()
    try:
        return dispatch(args)
    except KeyboardInterrupt as error:
        log(f'interrupted ({error or "Ctrl-C"})')
        return 130
    except host.Interrupted as error:
        log(f'given up: {error}')
        return 1


def dispatch(args) -> int:
    if args.command == 'download':
        return download(args)
    if args.command == 'eval':
        return evaluate(args, Path(args.out).resolve())
    if args.command == 'report':
        return report(args, Path(args.out).resolve())
    pack = args.skill_config or TASK_DIR / 'skill_pack.py'
    if args.command == 'suite':
        if args.trials < 1 or args.jobs < 1 or (args.single_trials is not None and args.single_trials < 1):
            die('--trials, --single-trials and --jobs are 1 at least')
        if args.gap < 0 or any(value is not None and value < 1 for value in (args.chain, args.max_workers, args.graders)):
            die('--chain, --max-workers and --graders are 1 at least, and --gap is no less than 0')
        host.pack_harness(args, host.pack_setup(pack))
        return suite(args)
    task = load_task(args.tasks_dir, args.task)
    # The harness: the one named, else the pack's own (a run's pack; an image is built for a run's).
    host.pack_harness(args, host.pack_setup(pack, task.name))
    if args.command == 'image':
        build_image(args, task)
        return 0
    if args.command == 'run':
        return 0 if read(run_attempt(args, task) / 'attempt.json').get('state') == 'exported' else 1
    if not args.skip_image:
        build_image(args, task)
    out = run_attempt(args, task)
    host.told_to_end()
    args.include_failed = False
    ungraded = evaluate(args, out)
    code = report(args, out) or ungraded
    return code if read(out / 'attempt.json').get('state') == 'exported' else 1


if __name__ == '__main__':
    sys.exit(main())
