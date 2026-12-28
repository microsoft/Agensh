#!/usr/bin/env python3
"""Run one DeepSWE task with a team, inside the task's team image (tasks/deepswe/docker/Dockerfile).

This is the image's entry point (tasks/common/entry.py says what every benchmark's does); what is DeepSWE's is here:

    1. the task's repository is the image's /app, at the task's base commit: the team's repository starts
       from its history, and every worker's checkout starts as a copy of /app itself, with what the task's
       image installed and built there (`agensh start --workspace-from /app`)
    2. the request is task_description.txt: the task's instruction, with the repository, the base commit and the budget;
       the team runs for the task's budget
    3. the team's `main` is frozen as /out/model.patch and /out/submission.json (the difference from the
       base commit, and the tree it must produce), with the run's result, logs and worker archives in
       /out/team; `runner.py` copies /out to the host when the container ends
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HOME = Path(os.environ.get('AGENSH_HOME') or '/opt/agensh')
sys.path.insert(0, str(HOME / 'app'))
from tasks.common import entry  # noqa: E402
from tasks.deepswe import submission  # noqa: E402
from tasks.common.entry import APP, OUT, log  # noqa: E402

CHECKOUT = Path('/app')
PACK = APP / 'tasks/deepswe/skill_pack.py'
# The run's task for agensh: its organization in Gitea, and what the workers' accounts are named after.
NAME = 'deepswe'
PLACEHOLDER = re.compile(r'\$\{([A-Z_]+)\}')


def render(template: str, values: dict[str, str]) -> str:
    """Put `values` in for ${NAME} in one pass, so that nothing the task's text holds is read as a template."""
    return PLACEHOLDER.sub(lambda match: values[match.group(1)], template)


def checkout_git(scratch: Path) -> tuple[list[str], dict[str, str]]:
    """Git on the image's checkout, which is root's: read as it is, by a Git that takes nothing from its
    configuration but how to read it."""
    settings = scratch / 'gitconfig'
    settings.write_text('[safe]\n\tdirectory = *\n[core]\n\thooksPath = /dev/null\n')
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return (['git', '--no-optional-locks', '-C', str(CHECKOUT)],
            dict(env, GIT_CONFIG_GLOBAL=str(settings), GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0'))


def seed_repository(base: str) -> Path:
    """A clone of the image's checkout at the base commit, for the team's repository to start from: the
    task's history as the image has it, and none of the checkout's own configuration."""
    seed = Path.home() / 'seed'
    shutil.rmtree(seed, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix='deepswe-seed-') as scratch:
        git, env = checkout_git(Path(scratch))
        head = subprocess.run([*git, 'rev-parse', 'HEAD'], env=env, capture_output=True, text=True, check=True)
        if head.stdout.strip() != base:
            raise SystemExit(f'the image\'s {CHECKOUT} is at {head.stdout.strip()}, not at the task\'s base commit {base}')
        changed = subprocess.run([*git, 'status', '--porcelain', '--untracked-files=no'], env=env,
                                 capture_output=True, text=True, check=True).stdout.strip()
        if changed:
            raise SystemExit(f'the image\'s {CHECKOUT} has changes to tracked files:\n{changed[:500]}')
        subprocess.run(['git', 'clone', '--quiet', '--no-hardlinks', str(CHECKOUT), str(seed)], env=env, check=True)
    return seed


def worker_settings() -> tuple[str, ...]:
    """What each worker gets of its own, as `agensh start` takes it: its checkout as a copy of the image's,
    and a Python user directory beside it. The workers share one home: a package that one of them installs
    for itself (`pip install --user`, which pip falls back to here, the image's packages being root's) would
    otherwise be every worker's, and a project installed so in development mode would take every worker's
    imports to that one's checkout. An image that has packages in the home's own user directory keeps it."""
    settings = ['--workspace-from', str(CHECKOUT)]
    if not any((Path.home() / '.local/lib').glob('python*/site-packages/*')):
        settings += ['--worker-env', 'PYTHONUSERBASE={workspace}.python']
    return tuple(settings)


def keep_tests(seed: Path, base: str, run_dir: Path | None) -> None:
    """The workers' own tests, which they keep on the branch new_test and not on main: beside the submission,
    as the difference from the base commit. They are no part of it."""
    try:
        from agensh import bootstrap
        from agensh.gitea import Gitea
        from agensh.run import Run
        gitea, spec = Gitea(), Run(run_dir.name).spec
        admin = gitea.admin()
        fetched = subprocess.run(
            ['git', '-C', str(seed), 'fetch', '--quiet', '--no-tags', '--no-recurse-submodules',
             bootstrap.repository_url(gitea.url, spec['org'], spec['repository']),
             '+refs/heads/new_test:refs/agensh-team/new_test'],
            env=bootstrap.git_environment(admin['username'], admin['token'], gitea.url), capture_output=True)
        if fetched.returncode:
            return                                  # nobody pushed one
        with (OUT / 'new_test.patch').open('wb') as output:
            subprocess.run(['git', '-C', str(seed), 'diff', '--binary', '--full-index', base, 'refs/agensh-team/new_test'],
                           stdout=output, check=True)
    except Exception as error:
        log(f'the workers\' new_test branch was not kept: {type(error).__name__}: {error}')


def main() -> int:
    config = entry.load_config()
    task, base, seconds = config['task'], config['base_commit'], float(config['seconds'])
    OUT.mkdir(parents=True, exist_ok=True)
    log(f'{task}: {config["workers"]} {config["harness"]} worker(s) for {seconds / 60:g} min, through {config["proxy"]}')

    seed = seed_repository(base)
    request = Path.home() / 'request.md'
    request.write_text(render((APP / 'tasks/deepswe/task_description.txt').read_text(), dict(
        TASK=task, REPOSITORY=config.get('repository') or '', BASE_COMMIT=base, BUDGET=config['budget'],
        INSTRUCTION=config['instruction'].rstrip('\n'))))
    code, run_dir = entry.run_team(config, name=NAME, request=request, repository=seed, pack=PACK,
                                   hours=seconds / 3600, extra=worker_settings())
    # Frozen before the run's records are kept: they are many and large, and none of them is worth the result.
    commit = entry.delivered(run_dir)
    record = failure = None
    try:
        if commit is None:
            raise submission.NotFrozen('the run delivered no commit of the team\'s main')
        record = submission.freeze(seed, base, commit, OUT)
    except (submission.NotFrozen, OSError, subprocess.CalledProcessError) as error:
        failure = error
    entry.keep(run_dir, OUT / 'team', NAME)
    if record is None:
        log(f'EXPORT FAILED: {failure}')
        (OUT / 'EXPORT_FAILED').write_text(f'{failure}\n')
        return 1
    log(f'submission: main at {record["head_commit"][:12]}, a patch of {record["patch_bytes"]} bytes')
    keep_tests(seed, base, run_dir)
    return 0 if code == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
