#!/usr/bin/env python3
"""Run one ProgramBench task with a team, inside the task's team image (tasks/programbench/docker/Dockerfile).

This is the image's entry point (tasks/common/entry.py says what every benchmark's does); what is ProgramBench's is
here:

    1. the team's repository starts from the cleanroom's workspace (documentation and the compile.sh
       template; the reference program is at /opt/pbench/executable, not in it)
    2. the request is task_description.txt; the team runs for the run's hours at most
    3. the team's `main` is exported as /out/<task>/submission.tar.gz, with the run's result, logs and
       worker archives beside it; `runner.py` copies /out to the host when the container ends. A run that
       failed (its team could not go on) is no result: what its main held is exported all the same, beside
       /out/<task>/RUN_FAILED, which says why, and this exits with status 2
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

HOME = Path(os.environ.get('AGENSH_HOME') or '/opt/agensh')
sys.path.insert(0, str(HOME / 'app'))
from tasks.common import entry  # noqa: E402
from tasks.common.entry import APP, OUT, log  # noqa: E402
from tasks.programbench import submission  # noqa: E402

WORKSPACE = Path('/workspace')
PACK = APP / 'tasks/programbench/skill_pack.py'


def short_name(task: str) -> str:
    """The run's task name for agensh: the project's name in the task id (jgm__pandoc.5caad90 -> pandoc)."""
    name = re.sub(r'[^a-z0-9-]+', '-', task.split('__')[-1].split('.')[0].lower()).strip('-')
    return (name or 'pbench')[:15]


def seed_repository(task: str) -> Path:
    """The cleanroom's workspace as a git repository, for the team's repository to start from."""
    seed = Path.home() / 'seed'
    shutil.rmtree(seed, ignore_errors=True)
    shutil.copytree(WORKSPACE, seed, symlinks=True, ignore=shutil.ignore_patterns('.git'))
    (seed / 'executable').unlink(missing_ok=True)
    git = ['git', '-C', str(seed), '-c', 'user.name=agensh', '-c', 'user.email=agensh@agensh.local',
           '-c', 'commit.gpgsign=false']
    # On the seed itself, whatever the container's environment names for Git.
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    subprocess.run(['git', 'init', '--quiet', '--initial-branch=main', str(seed)], env=env, check=True)
    subprocess.run([*git, 'add', '--all'], env=env, check=True)
    subprocess.run([*git, 'commit', '--quiet', '--allow-empty', '-m', f'pbench: seed cleanroom workspace ({task})'],
                   env=env, check=True)
    return seed


def main() -> int:
    config = entry.load_config()
    task, name = config['task'], short_name(config['task'])
    task_out = OUT / task
    task_out.mkdir(parents=True, exist_ok=True)
    log(f'{task}: {config["workers"]} {config["harness"]} worker(s) for {config["hours"]} h, through {config["proxy"]}')

    seed = seed_repository(task)
    request = Path.home() / 'request.md'
    request.write_text((APP / 'tasks/programbench/task_description.txt').read_text().replace('${TASK}', task))
    _, run_dir = entry.run_team(config, name=name, request=request, repository=seed, pack=PACK,
                                hours=config['hours'])
    state, reason = entry.outcome(run_dir)
    # Exported before the run's records are kept: they are many and large, and none of them is worth the result.
    commit = entry.delivered(run_dir)
    failure = None
    try:
        if commit is None:
            raise RuntimeError('the run delivered no commit of the team\'s main')
        submission.export(seed, task, OUT, ref=commit)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        failure = error
    # What says that this is no result is written before the records are kept too: a container that is ended
    # meanwhile leaves no submission that would be taken for one.
    if failure is not None:
        log(f'EXPORT FAILED: {failure}')
        (task_out / 'EXPORT_FAILED').write_text(f'{failure}\n')
    elif state not in ('done', 'stopped'):
        log(f'RUN FAILED: {reason}')
        (task_out / 'RUN_FAILED').write_text(f'{reason}\n')
    entry.keep(run_dir, task_out, name)
    if failure is not None:
        return 1
    if state not in ('done', 'stopped'):
        return 2
    if state == 'stopped':
        log(f'the run was stopped ({reason}): its main is exported as it was then')
    return 0


if __name__ == '__main__':
    sys.exit(main())
