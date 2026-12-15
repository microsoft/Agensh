"""DeepSWE's skill pack: the task's side of the skills its runs use.

The skills are task-agnostic (skills/library/, one per file). What is DeepSWE's is here and beside
this file: its parts of the skills' texts (tasks/deepswe/prompts/worker/ and tester/) and its briefs,
the skills' default parameters, and the tester's DeepSWE part: the containers its testers and its
checks run in, and how a suite of task-derived cases is run on `main` and reviewed
(tasks/deepswe/tester/).

- `deadline`: pinned 15m landing and 5m final reminders on the board.
- `publish_nudge`: reminds a worker to write to the board after a silent turn.
- `silence_watchdog` / `idle_watchdog`: optional (disabled by default): the first ends a turn that has
  been silent too long and tells its worker, the second nudges an idle worker.
- `tester` (disabled by default): independent testers write task-derived cases against `/app` at base;
  on each release, the cases run on `main`, failing cases rerun on `main` and once on `base`, and
  workers receive the review and runnable suite under `/opt/skills/tester`.

Override any parameter or hook via `RunConfig.params` / `enabled` / `disabled`, or write a custom
Python config file that builds on this one (`from tasks.deepswe.skill_pack import config`).
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from typing import Any

from skills.infra.config import SkillConfig, minutes
from skills.infra.context import SkillContext
from skills.library import (
    register_adaptive_n_agent,
    register_deadline,
    register_idle_watchdog,
    register_publish_nudge,
    register_silence_watchdog,
    register_tester,
    register_worker,
)
from skills.infra.host import AGENT_UID, INPUT, OUTPUT, ROOT, Artifact, EnvSpec, SkillError
from tasks.deepswe.tester import review as review_mod


TASK_DIR = ROOT / 'tasks/deepswe'
# The task's own texts: they take the place of a skill's text of the same name (skills/library/) and fill
# the parts a skill's text leaves to the task (worker/, tester/).
PROMPT_DIRS = [TASK_DIR / 'prompts']
# The tester's case runner: mounted in its containers, and released to the workers with every suite.
TESTER_DIR = TASK_DIR / 'tester'
RUNNER_MOUNTS = (
    (TESTER_DIR / 'run_cases.py', '/opt/testing/run_cases.py'),
    (TESTER_DIR / 'run-cases', '/usr/local/bin/run-cases'),
)
RUNNER_MOUNT_SPECS = [(str(src), dst, 'ro') for src, dst in RUNNER_MOUNTS]
TOOLCHAIN_CACHES = ('.cache', '.cargo', '.rustup', '.npm', '.local', 'go', '.bun', '.pnpm-store')
LAB_ENTRYPOINT = (
    f'mkdir -p /opt/data/home {INPUT} {OUTPUT} && chown {AGENT_UID}:{AGENT_UID} /opt/data /opt/data/home {OUTPUT} '
    '&& exec bash /opt/agensh/deepswe_entrypoint.sh'
)


config = SkillConfig('deepswe', prompt_dirs=PROMPT_DIRS)

# ---------------------------------------------------------------------------
# The skills around the workers' loop (skills/library/), with DeepSWE's defaults for their parameters
# (`python3 -m skills describe --skill-config tasks/deepswe/skill_pack.py` lists them all)
# ---------------------------------------------------------------------------
# What a worker's session begins with: the skill's role, with DeepSWE's requirements, work cycle and
# delivery in it (prompts/worker/), and the skill's kickoff.
register_worker(config)
register_deadline(config, landing_left=minutes(15), final_left=minutes(5))
register_publish_nudge(config)
# Optional watchdogs (disabled by default)
register_silence_watchdog(config, enabled=False, check_every=minutes(10), after=minutes(30), repeat_after=None)
register_idle_watchdog(config, enabled=False, check_every=minutes(5), after=minutes(30), repeat_after=None,
                       dm_kind='idle', dm_prompt=True, log_pending=False)
# Off unless the run configuration names it: a worker whose CLAIM largely repeats another's is terminated, and its
# slot stays closed.
register_adaptive_n_agent(config, enabled=False)


# ---------------------------------------------------------------------------
# Environments (used by the tester skill)
# ---------------------------------------------------------------------------
def _base_commit(host) -> str:
    options = getattr(host, 'options', None)
    if options is None and hasattr(host, 'config'):
        options = getattr(host.config, 'options', None)
    commit = str((options or {}).get('base') or '')
    if not re.fullmatch(r'[0-9a-f]{40,64}', commit):
        raise SkillError(
            "DeepSWE's environments need the task's base commit: options.base in run.json"
        )
    return commit


def _task_env(host) -> dict[str, str]:
    options = getattr(host, 'options', None)
    if options is None and hasattr(host, 'config'):
        options = getattr(host.config, 'options', None)
    return {str(k): str(v) for k, v in dict((options or {}).get('environment') or {}).items()}


def _link_caches(env) -> None:
    links = ' '.join(f'[ ! -e /root/{name} ] || ln -s /root/{name} /tmp/home/{name};' for name in TOOLCHAIN_CACHES)
    env.run(links + f' chown -h {AGENT_UID}:{AGENT_UID} /tmp/home/* /tmp/home/.[!.]* 2>/dev/null; true', user='root')


def _checkout_main(host, env, commit: str) -> None:
    _link_caches(env)
    base = _base_commit(host)
    if commit != base:
        bundle = host.git('bundle', 'create', '-', 'refs/heads/main', '--not', base).stdout
        env.pipe(bundle, 'cat > /tmp/main.bundle && chmod 644 /tmp/main.bundle')
    fetch = '' if commit == base else 'git -C /app fetch -q /tmp/main.bundle main && '
    result = env.run(
        'rm -f /app/.git/index.lock && '
        + fetch
        + f'git -C /app checkout -q -f --detach {commit} && git -C /app clean -fdq',
        timeout=600,
    )
    if result['code']:
        raise SkillError('main could not be checked out in /app: ' + result['out'][-300:])


@config.env('lab')
def env_lab(host) -> EnvSpec:
    """Isolated tester environment: task image at /app base commit with model proxy and run-cases."""
    if not hasattr(host, 'agentic_env'):
        return EnvSpec('lab', agent=True, network='model', workdir=OUTPUT)
    mounts = RUNNER_MOUNT_SPECS + [
        (str(TASK_DIR / 'docker/deepswe_entrypoint.sh'), '/opt/agensh/deepswe_entrypoint.sh', 'ro'),
    ]
    environment = dict(
        _task_env(host),
        DEEPSWE_MODE='standalone',
        DEEPSWE_BASE_COMMIT=_base_commit(host),
        TEST_SUITE=OUTPUT,
        AGENT_SHUTDOWN_ARCHIVE_IGNORED='false',
    )
    return host.agentic_env(
        'lab',
        workdir=OUTPUT,
        mounts=mounts,
        environment=environment,
        entrypoint=['bash', '-c', LAB_ENTRYPOINT],
    )


@config.env('base')
def env_base(host) -> EnvSpec:
    """Offline task container at the base commit with cached toolchains and run_cases.py."""
    if not hasattr(host, 'shell_env'):
        return EnvSpec('base', network='none', workdir='/app', environment=_task_env(host))
    spec = host.shell_env(
        'base',
        workdir='/app',
        mounts=list(RUNNER_MOUNT_SPECS),
        environment=_task_env(host),
        cpus=host.agent_cpus,
        memory=host.agent_memory,
    )
    spec.setup = _link_caches
    return spec


@config.env('main')
def env_main(host, commit: str) -> EnvSpec:
    """Offline task container with team main at `commit` checked out in /app."""
    if not re.fullmatch(r'[0-9a-f]{40,64}', str(commit)):
        raise SkillError('environment main takes the commit of main, as ctx.repo_head() gives it')
    if not hasattr(host, 'shell_env'):
        return EnvSpec('main', network='none', workdir='/app', environment=_task_env(host), meta=dict(commit=str(commit)))
    spec = host.shell_env(
        'main',
        workdir='/app',
        mounts=list(RUNNER_MOUNT_SPECS),
        environment=_task_env(host),
        cpus=host.agent_cpus,
        memory=host.agent_memory,
    )
    spec.setup = lambda env: _checkout_main(host, env, str(commit))
    spec.meta['commit'] = str(commit)
    return spec


# ---------------------------------------------------------------------------
# The tester's DeepSWE part (the skill itself is skills/library/tester.py): a case is a command with its test
# files, written from the task statement; it passes when the command exits 0 on main.
# ---------------------------------------------------------------------------
config.param('tester_case_limit', minutes(3), description='Per-case timeout in seconds.')
config.param('tester_suite_limit', minutes(10), description='Total suite timeout in seconds.')


def _task_statement(ctx: SkillContext) -> str:
    statement = (ctx.run_config.options or {}).get('statement')
    if not statement:
        raise SkillError("DeepSWE's tester skill needs options.statement in run.json")
    path = Path(str(statement))
    if path.is_file():
        return path.read_text(encoding='utf-8').rstrip('\n')
    # Allow inline statement text in tests
    if '\n' in str(statement) or not str(statement).startswith('/'):
        return str(statement).rstrip('\n')
    raise SkillError(f"DeepSWE's tester skill statement file not found: {path}")


def _kit_artifact(ctx: SkillContext) -> Artifact:
    artifact = ctx.host.new_artifact('kit')
    shutil.copyfile(TESTER_DIR / 'run_cases.py', artifact.path / 'run_cases.py')
    shutil.copyfile(TESTER_DIR / 'run-cases', artifact.path / 'run-cases')
    (artifact.path / 'run-cases').chmod(0o755)
    return artifact


def _tester_variables(ctx: SkillContext, paths: dict[str, str]) -> dict[str, Any]:
    """What the testers' and the judge's prompts say about the task and the limits of a case."""
    return dict(
        TASK=_task_statement(ctx),
        CASE_SECONDS=int(float(ctx.params['tester_case_limit'])),
        SUITE_SECONDS=int(float(ctx.params['tester_suite_limit'])),
        CPUS=(ctx.run_config.agent or {}).get('cpus', 4),
    )


def _run_cases_in_box(ctx: SkillContext, box, name: str, budget: float, which: str = '') -> int:
    case_limit = float(ctx.params['tester_case_limit'])
    cmd = (
        f'mkdir -p /tmp/report && python3 /opt/testing/run_cases.py --suite /suite --repo /app --reset '
        f'--timeout {int(case_limit)} --budget {int(budget)} --json /tmp/report/{name}.json {which} '
        f'> /tmp/report/{name}.log 2>&1'
    )
    ran = box.run(cmd, timeout=budget + case_limit + 120)
    return int(ran['code'])


def _review_runs(cases_art: Artifact, runs_art: Artifact, commit: str) -> dict[str, Any]:
    def load_results(filename: str):
        path = runs_art.path / filename
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding='utf-8'))['cases']
        except (OSError, ValueError, KeyError, TypeError):
            return None

    main_res = load_results('main.json')
    if main_res is None:
        raise SkillError('the run on main left no results')
    return review_mod.review(
        cases_art.path,
        main_res,
        load_results('rerun.json'),
        load_results('base.json'),
        str(commit),
    )


def _prepare_release(ctx: SkillContext, suite: Artifact, number: int) -> dict[str, Any] | None:
    """A release is the suite with its runner; a suite without a case is not released."""
    if not any(name.endswith('/case.json') for name in suite.files()):
        return None
    return dict(shared=ctx.overlay(suite, _kit_artifact(ctx), label=f'release-{number}'))


def _check_main(ctx: SkillContext, _opened, commit: str, release: dict[str, Any]) -> dict[str, Any]:
    suite_limit = float(ctx.params['tester_suite_limit'])
    cases_art: Artifact = release['suite']
    head = (
        f'Test release {release["number"]}, main at {commit[:10]}. Suite and test files: {release["path"]}; '
        f'from your repository root, run `bash {release["path"]}/run-cases` to rerun them.'
    )
    with ctx.open_env('main', commit, label=f'main-{release["number"]}') as box:
        box.put(cases_art, '/suite')
        if _run_cases_in_box(ctx, box, 'main', suite_limit) == 1:
            _run_cases_in_box(ctx, box, 'rerun', suite_limit / 2, '--failed-in /tmp/report/main.json')
        runs = box.take('/tmp/report')

    report_name = f'report-{release["number"]}-{commit[:10]}'
    if not (runs.path / 'main.json').is_file():
        saved = ctx.publish(runs, report_name, namespace='tester')
        return dict(
            failing=False,
            text=(
                head
                + '\n\nThe cases did not run to their end on main. This is a testing error, '
                + f'not a result of main. Logs: {saved}.'
            ),
        )

    if (runs.path / 'rerun.json').is_file():
        with ctx.open_env('base', label=f'base-{release["number"]}') as box:
            box.put(cases_art, '/suite')
            box.put(runs, '/tmp/main')
            _run_cases_in_box(ctx, box, 'base', suite_limit / 2, '--failed-in /tmp/main/main.json')
            runs = ctx.overlay(runs, box.take('/tmp/report'), label=f'runs-{release["number"]}')

    result = _review_runs(cases_art, runs, commit)
    review_art = ctx.files({'REVIEW.md': result['text']}, label=f'review-{release["number"]}')
    saved = ctx.publish(ctx.overlay(runs, review_art, label=report_name), report_name, namespace='tester')
    return dict(
        failing=len(result['failed']) > 0,
        text=head + '\n\n' + result['text'] + f'\n\nThis review is saved at {saved}/REVIEW.md.',
    )


register_tester(
    config,
    enabled=False,
    interval=minutes(25),
    # No assignment and no release in the last minutes of a run.
    cutoff=minutes(10),
    angles=[
        'the behavior the task states, sentence by sentence',
        "the repository's existing behavior that the task must keep",
        'inputs at the edges of what the task covers: empty, minimal, malformed, combined',
    ],
    judge_limit=minutes(6),
    # A release is run on main at every interval, also when the testers added nothing to the suite.
    rerelease=True,
    # Quick retirement closes the slot of a worker that leaves early; main failing a release reopens it.
    reopen_on_fail=True,
    variables=_tester_variables,
    prepare=_prepare_release,
    check=_check_main,
)
