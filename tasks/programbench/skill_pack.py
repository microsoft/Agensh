"""ProgramBench's skill pack: the task's side of the skills its runs use.

The skills are task-agnostic (skills/library/, one per file). What is ProgramBench's is here and
beside this file: the run's setup, the texts (tasks/programbench/prompts/: its own versions of the
skills' texts and its parts of them), the skills' default parameters, and the tester's ProgramBench part:
the containers its testers and its checks run in, how the reference program's results are recorded for
a suite, and how the team's `main` is built and compared with them (tasks/programbench/tester/).

Steer a run from this one Python file, or point SKILL_CONFIG at a file of your own that builds on it
(`from tasks.programbench.skill_pack import config`) or defines `config = SkillConfig(...)` or
`configure(config)`.

A run's skills (each can be tuned with parameters or switched off with SKILLS / SKILL_DISABLE):
  - deadline          Pinned board reminders at T-15m and T-5m
  - idle_watchdog     Nudge idle workers with no pending events after 10m
  - publish_nudge     Prompt a worker once when a turn finishes without a board note
In the pack and off by default (a run has one when SKILLS names it, or with
SKILL_PARAMS=<skill>_enabled=true beside the defaults):
  - silence_watchdog  Interrupt and notify a worker whose turn is silent for 20m
  - tester            Independent testers write reference-derived tests every 30m, record
                      reference outputs, compare main, publish suites, and welcome new workers
                      (plus optional `tester_pushed` gated by `tester_on_push=True`)
  - token_budget      Warn at a share of the token limit and finalize the run when it is spent
                      (acts only with a limit: max_model_tokens, or the model proxy's own)
  - adaptive_n_agent  Terminate a worker whose CLAIM largely repeats another's
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from skills.infra.config import SkillConfig, minutes
from skills.infra.context import SkillContext, clip, parse_json
from skills.library import (
    register_adaptive_n_agent,
    register_deadline,
    register_idle_watchdog,
    register_publish_nudge,
    register_silence_watchdog,
    register_tester,
    register_token_budget,
    register_worker,
)
from skills.infra.host import OUTPUT, ROOT, Artifact, EnvSpec, SkillError


TASK_DIR = ROOT / 'tasks/programbench'
# The task's own texts: they take the place of a skill's text of the same name (skills/library/) and fill
# the parts a skill's text leaves to the task (worker/, tester/).
PROMPT_DIRS = [TASK_DIR / 'prompts']
# Tools mounted read-only into reference/build containers for recording and comparing suites.
TESTER_TOOLS = (
    (TASK_DIR / 'tester/pbench_test_runner.py', '/opt/tester/kit/.pbench/runner.py'),
    (TASK_DIR / 'tester/run.sh', '/opt/tester/kit/tests/run.sh'),
    # What a worker reruns a released suite with: bash <suite>/run-cases.
    (TASK_DIR / 'tester/run-cases', '/opt/tester/kit/run-cases'),
    (TASK_DIR / 'tester/pbench_compiled_main.py', '/opt/tester/package.py'),
)
TOOL_MOUNTS = [(str(source), target, 'ro') for source, target in TESTER_TOOLS]
# Where the system records and runs a suite. Its path in a recorded output reads <SUITE_ROOT>, as a worker's copy
# does in a rerun; a path no program prints by chance, so that only the suite's own is taken for it.
SUITE_DIR = '/opt/agensh-suite'
SCORING_ENV = dict(CANDIDATE='/workspace/executable', SUITE_ROOT=SUITE_DIR, JOBS='8')
SCORING_LIMITS = dict(cpus=4, memory='8g', pids=512)


config = SkillConfig('programbench', prompt_dirs=PROMPT_DIRS)

# The setup fields of ProgramBench's own launch scripts (tasks/programbench/scripts/), besides the
# ones every task has (SETUP_ENV_MAP in skills/infra/config.py).
config.setup_key('repo', 'PBENCH_REPO')
config.setup_key('cleanroom_tag', 'PBENCH_CLEANROOM_TAG')
config.setup_key('eval_slots', 'PBENCH_EVAL_SLOTS', 'count')
config.setup_key('bringup_settle_s', 'PBENCH_BRINGUP_SETTLE_S', 'count')
config.setup_key('staggered_bringup', 'PBENCH_STAGGERED_BRINGUP', 'flag')

# ---------------------------------------------------------------------------
# Task / team / harness setup (optional; leave None to inherit harness.json & script defaults)
#
# Set any of these here (or in your own SKILL_CONFIG file) to drive profile generation,
# image building, and launching from one file:
#   tasks/programbench/scripts/pbench_gen_env.sh --skill-config path/to/my_task.py
#   tasks/programbench/scripts/launch_single_node.sh --skill-config path/to/my_task.py
# Per-task overrides: config.for_task('jgm__pandoc.5caad90', workers=4, hours='2h')
# ---------------------------------------------------------------------------

config.setup(
    # Run & task selection
    tasks=None,                      # e.g. ['jgm__pandoc.5caad90', 'gromacs__gromacs.665ea4c']
    hours=None,                      # e.g. 6 or '6h' or '90m'
    mode='single-node',
    profile_suffix=None,             # e.g. 'exp1'
    repo='main',
    cleanroom_tag='task_cleanroom_v6',
    port_base=None,                  # default: 22000
    subnet_octet=None,               # default: 216
    eval_slots=None,                 # e.g. 2 (0 = unlimited)
    skip_eval=None,                  # True/False
    # Team & wake bring-up
    workers=None,                    # default: 8
    wake_schedule=None,              # seconds apart by minute of the ramp; default {30: [None, 60], 3: [61, None]}
    bringup_settle_s=None,           # default: 20
    staggered_bringup=None,          # default: True
    # Harness, model, limits & provider flags (None inherits core/agent/config/harness.json)
    harness=None,                    # 'copilot' | 'pi' | 'codex' | 'claude'
    harness_version=None,            # an exact release such as '1.0.122'; None: the latest
    harness_config=None,             # path to alternate harness.json
    model=None,                      # e.g. 'gpt-5.6-sol'
    reasoning_effort=None,           # e.g. 'high' | 'xhigh'
    prompt_tokens=None,              # e.g. 272000
    output_tokens=None,              # e.g. 32768
    tool_output_bytes=None,          # e.g. 1048576
    compact_fraction=None,           # e.g. 0.8
    code_mode_output_tokens=None,    # 0 = derive tool_output_bytes // 4
    upstream_auth_style=None,        # 'bearer' | 'api-key' | 'x-api-key'
    upstream_anthropic_model=None,
    messages_max_tokens=None,
    copilot_provider_type=None,      # 'openai' | 'anthropic'
    copilot_provider_wire_model=None,
    copilot_effort_flag=None,
    copilot_no_remote_flag_enabled=None,
    agent_disable_web_search=None,
    agent_explicit_model=None,
    agent_shutdown_archive_ignored=None,
    # Images & skill filters
    agent_image_tag=None,            # default: 'pbench'
    mini_router_image=None,
    board_image=None,
    bootstrap_image=None,
    secret_service_image=None,
    skills=None,                     # None = all enabled hooks; 'none'/[] = workers only
    disable_skills=None,             # e.g. ['publish_nudge']
    extra_env={},                    # arbitrary extra KEY=VALUE pairs persisted into .env.<profile>
)

# ---------------------------------------------------------------------------
# The skills around the workers' loop (skills/library/), with ProgramBench's defaults for their
# parameters: override them in a file of your own or via SKILL_PARAMS="key=val,...";
# `python3 -m skills describe --skill-config tasks/programbench/skill_pack.py` lists them all.
# Any prompt can be overridden inline with `config.prompt("name", ...)` or changed with
# `@config.prompt_transform("name")`.
# ---------------------------------------------------------------------------

# What a worker's session begins with: ProgramBench's own version of the role (prompts/agents.txt) and the
# skill's kickoff.
register_worker(config)
register_deadline(config, landing_left=minutes(15), final_left=minutes(5))
register_idle_watchdog(config, check_every=minutes(1), after=minutes(10), repeat_after=minutes(10))
register_publish_nudge(config)
# Off unless named (SKILLS, or SKILL_PARAMS=silence_watchdog_enabled=true): a turn that has been silent for 20
# minutes is interrupted, and its worker is told.
register_silence_watchdog(config, enabled=False, check_every=minutes(1), after=minutes(20), repeat_after=minutes(5))
# Off unless named (SKILLS, or SKILL_PARAMS=adaptive_n_agent_enabled=true): a worker whose CLAIM largely repeats
# another's is terminated, and its slot stays closed.
register_adaptive_n_agent(config, enabled=False)
# Off unless named (SKILLS, or SKILL_PARAMS=token_budget_enabled=true), and then only with a token budget (the
# setup field max_model_tokens): when it is spent, the run is exported and evaluated.
register_token_budget(config, enabled=False, stop='finalize')


# ---------------------------------------------------------------------------
# Environments (used by tester workflows; host provides shell_env/agentic_env)
# ---------------------------------------------------------------------------

def _reference_path(host) -> str:
    path = getattr(host, 'options', {}).get('reference')
    if not path or not Path(path).exists():
        raise SkillError(
            'ProgramBench environments require the staged reference program: '
            'options.reference in run.json'
        )
    return str(path)


@config.env('lab')
def env_lab(host) -> EnvSpec:
    """Isolated tester container: reference binary at /opt/pbench/executable, task docs in /workspace."""
    if hasattr(host, 'agentic_env'):
        return host.agentic_env(
            'lab',
            workdir=OUTPUT,
            mounts=[(_reference_path(host), '/opt/pbench/executable', 'ro')],
        )
    return EnvSpec('lab', agent=True, network='model', workdir=OUTPUT)


@config.env('reference')
def env_reference(host) -> EnvSpec:
    """Offline container with the reference binary at /workspace/executable to record expected outputs."""
    if hasattr(host, 'shell_env'):
        return host.shell_env(
            'reference',
            environment=dict(SCORING_ENV),
            mounts=[(_reference_path(host), '/workspace/executable', 'ro'), *TOOL_MOUNTS],
            **SCORING_LIMITS,
        )
    return EnvSpec('reference', network='none', workdir='/workspace', environment=dict(SCORING_ENV))


# The evaluator's Git repository of a submission: a fixed identity and dates, so a build that embeds the commit
# is the same build every time.
SEED_GIT = (
    "GIT_AUTHOR_DATE='2000-01-01T00:00:00Z' GIT_COMMITTER_DATE='2000-01-01T00:00:00Z' "
    "git -c init.defaultBranch=gold init -q && "
    "git -c user.email=gold@local -c user.name=gold -c commit.gpgsign=false add -A && "
    "GIT_AUTHOR_DATE='2000-01-01T00:00:00Z' GIT_COMMITTER_DATE='2000-01-01T00:00:00Z' "
    "git -c user.email=gold@local -c user.name=gold -c commit.gpgsign=false commit -q --allow-empty -m gold"
)


@config.env('build')
def env_build(host, commit: str | None = None) -> EnvSpec:
    """Offline container holding main at `commit` (with the image's reference executable removed)."""
    if hasattr(host, 'shell_env'):
        spec = host.shell_env('build', environment=dict(SCORING_ENV), mounts=list(TOOL_MOUNTS), **SCORING_LIMITS)

        def checkout(env):
            # As the evaluator prepares the workspace: emptied, main unpacked, no ./executable, and a Git
            # repository of it (ProgramBench's eval.py, _compile_executable).
            archive = host.git('archive', '--format=tar', commit or 'refs/heads/main').stdout
            env.pipe(
                archive,
                'rm -rf /workspace/* /workspace/.[!.]* && tar -C /workspace -xf - && rm -f /workspace/executable'
                ' && cd /workspace && ' + SEED_GIT + ' && chown -R 10000:10000 /workspace',
            )

        spec.setup = checkout
        spec.meta['commit'] = commit
        return spec
    return EnvSpec('build', network='none', workdir='/workspace', environment=dict(SCORING_ENV), meta=dict(commit=commit))


# ---------------------------------------------------------------------------
# The tester's ProgramBench part (the skill itself is skills/library/tester.py): a case is an invocation of
# the program, its expected result is what the reference program does, and main is compared with it.
# ---------------------------------------------------------------------------

config.param('tester_build_limit', minutes(15), description='Max seconds for ./compile.sh')
config.param('tester_suite_limit', minutes(4), description='Max seconds for recording or comparing one suite')


def _compile_main(ctx: SkillContext, box) -> dict:
    # As the evaluator runs it: by its own interpreter line, not as a bash script.
    res = box.run('chmod +x ./compile.sh && ./compile.sh && test -x ./executable',
                  timeout=ctx.params['tester_build_limit'])
    return dict(ok=(res['code'] == 0), log=res['out'])


def _package_build(ctx: SkillContext, box) -> Artifact | None:
    packed = box.run('python3 /opt/tester/package.py /workspace /tmp/program', timeout=minutes(3))
    if packed['code'] != 0:
        ctx.log(f'the build could not be packaged for the testers: {packed["out"][-300:]}')
        return None
    try:
        return box.take('/tmp/program')
    except SkillError as error:
        # Too large to hand over, for instance: the testers work from the task alone, as without a build.
        ctx.log(f'the packaged build could not be taken for the testers: {error}')
        return None


def _record_reference(ctx: SkillContext, cases: Artifact) -> dict:
    with ctx.open_env('reference') as box:
        box.put(cases, SUITE_DIR)
        ran = box.run(
            'cp -r /opt/tester/kit /tmp/kit && python3 /tmp/kit/.pbench/runner.py record '
            '--output /tmp/kit/.pbench/reference.json --summary /tmp/summary.json',
            timeout=ctx.params['tester_suite_limit'],
        )
        if ran['code'] != 0:
            return dict(error=ran['out'][-400:])
        summary = parse_json(box.read('/tmp/summary.json'))
        if not isinstance(summary, dict):
            return dict(error='invalid summary.json from reference recorder')
        return dict(
            kit=box.take('/tmp/kit'),
            cases=int(summary.get('cases', 0)),
            left_out=list(summary.get('invalid') or []),
        )


def _compare_main(ctx: SkillContext, box, shared: Artifact) -> dict:
    box.put(shared, SUITE_DIR)
    ran = box.run(
        f'mkdir -p /tmp/report && bash {SUITE_DIR}/tests/run.sh --output /tmp/report/result.json '
        '> /tmp/report/main.log 2>&1',
        timeout=ctx.params['tester_suite_limit'],
    )
    result = parse_json(box.read('/tmp/report/result.json')) if ran['code'] == 0 else None
    if not isinstance(result, dict):
        result = dict(error='the suite did not run to its end on main')
    result['logs'] = box.take('/tmp/report')
    return result


@contextmanager
def _open_main(ctx: SkillContext, commit: str):
    """Main at `commit`, compiled, in the `build` container (4 CPU / 8 GiB). The skill closes it as soon as
    the build is packaged for the testers and compared: it is NEVER held open while the testers write."""
    with ctx.open_env('build', commit) as box:
        yield box, _compile_main(ctx, box)


def _tester_build(ctx: SkillContext, opened) -> Artifact | None:
    """The workers' build for the testers to probe beside the reference; none while main does not build."""
    box, built = opened
    return _package_build(ctx, box) if built['ok'] else None


def _tester_variables(ctx: SkillContext, paths: dict[str, str]) -> dict:
    return {'PROGRAM': f'{paths["build"]}/executable'} if 'build' in paths else {}


def _prepare_release(ctx: SkillContext, suite: Artifact, number: int) -> dict | None:
    """A release is the suite with the reference program's results for it, and the runner that compares."""
    recorded = _record_reference(ctx, suite)
    if recorded.get('error') is not None:
        ctx.log(f"no release: the reference's results could not be recorded: {recorded['error']}")
        return None
    if recorded['cases'] == 0:
        ctx.log('no release: no case of the suite has reference results that can be reproduced')
        return None
    return dict(
        shared=ctx.overlay(suite, recorded['kit'], label=f'release-{number}'),
        cases=recorded['cases'],
        left_out=len(recorded['left_out']),
    )


def _check_main(ctx: SkillContext, opened, commit: str, release: dict) -> dict:
    box, built = opened
    head = f'Test release {release["number"]}, main at {commit[:10]}: '
    rerun = (
        f' Suite and fixtures: {release["path"]}. From your built repository root, run '
        f'`bash {release["path"]}/run-cases` to rerun it.'
    )
    report_name = f'report-{release["number"]}-{commit[:10]}'
    if not built['ok']:
        logs = ctx.publish(ctx.files({'compile.log': built['log']}, label='compile-log'), report_name, namespace='tester')
        return dict(
            failing=True,
            text=head + f'main did not build ./executable, so none of the {release["cases"]} cases passes. '
                        f"The build's output: {logs}/compile.log." + rerun,
        )
    result = _compare_main(ctx, box, release['shared'])
    logs = ctx.publish(
        ctx.overlay(result['logs'], ctx.files({'compile.log': built['log']}, label='compile-log')),
        report_name,
        namespace='tester',
    )
    if result.get('error') is not None:
        return dict(
            failing=False,
            text=head + f'{result["error"]}. This is a testing error, not a result of main. Logs: {logs}.' + rerun,
        )
    failed = list(result.get('failed') or [])
    text = head + f'{result["passed"]} of {result["total"]} cases pass.'
    if failed:
        text += f' Failed cases: {clip(", ".join(failed), 6000)}.'
    if release['left_out'] > 0:
        text += (f" {release['left_out']} more cases are left out: the reference program's results for them could not"
                 " be recorded (they varied between two runs, or the case failed or ran out of time).")
    return dict(failing=len(failed) > 0, text=text + f' Full results and logs: {logs}.' + rerun)


# Off unless named (SKILLS, or SKILL_PARAMS=tester_enabled=true).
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
    open_main=_open_main,
    build=_tester_build,
    variables=_tester_variables,
    prepare=_prepare_release,
    check=_check_main,
)
