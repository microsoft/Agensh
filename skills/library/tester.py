"""The tester skill: independent testers write a growing test suite for the team's work, and the workers
are told how `main` stands on it.

One implementation for every task. Each `tester_interval` the skill

1. starts the testers' next assignment: one tester agent, or `tester_racers` of them at once, each from
   an angle of its own, and a judge that makes one suite of their drafts;
2. releases the suite the last assignment left: the task prepares it (`prepare`), the release is
   published to the workers under `/opt/skills/tester/release-<n>`, `main` is run on it (`check`), and
   every worker gets the result by direct message.

A worker that starts later, and with `tester_on_push` the worker whose push moved `main`, gets how
`main` stands on the latest release (`tester_welcome`, `tester_pushed`).

The texts are the skill's, at the end of this file: `tester` (what a tester's session begins with: its
role), `tester_coverage` (its assignment), `tester_angle` (a racer's angle), `tester_judge` (what the
judge's session begins with) and `tester_brief` (what the workers are told about testing, for
${SKILL_BRIEFS}). A task may replace any of them with its own prompt of the same name.

What only the task knows is given by the task's skill pack (tasks/<task>/skill_pack.py):

- its parts of the texts: the tester's role, the judge's and the brief leave what differs from task to
  task to ${TESTER_<NAME>} (tasks/<task>/prompts/tester/<name>.txt): `role`, `suite`, `observations`,
  `cases` and `task` (the tester's), `judge_role`, `judge_suites`, `judge_rules` (the judge's) and `brief`;
- `tester_gaps`, if it gives the testers the team's build: their assignment then (the skill has no text
  of its own for it: without one the testers are not given the build, and get `tester_coverage`);
- the environment `lab` the testers and the judge work in, and whatever its checks need
  (`@config.env`);
- `prepare`, `check` and, if it has them, `open_main`, `build` and `variables` (see `register_tester`).
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any, Callable, ContextManager

from ..infra.config import SkillConfig, minutes
from ..infra.context import SkillContext
from ..infra.host import Artifact, SkillError

# Where the testers and the judge work: the task's environment of this name (`@config.env`).
ENV = 'lab'


def register_tester(
    config: SkillConfig,
    *,
    prepare: Callable[[SkillContext, Artifact, int], dict[str, Any] | None],
    check: Callable[[SkillContext, Any, str, dict[str, Any]], dict[str, Any]],
    open_main: Callable[[SkillContext, str], ContextManager[Any]] | None = None,
    build: Callable[[SkillContext, Any], Artifact | None] | None = None,
    variables: Callable[[SkillContext, dict[str, str]], dict[str, Any]] | None = None,
    enabled: bool = False,
    interval: float = minutes(30),
    cutoff: float = 0.0,
    racers: int = 1,
    angles: list[str] | tuple[str, ...] = (),
    judge_limit: float = minutes(8),
    margin: float = minutes(2),
    recheck: float = minutes(10),
    on_push: bool = False,
    announce_when_ready: bool = False,
    rerelease: bool = False,
    reopen_on_fail: bool = False,
) -> None:
    """Register the tester skill on `config`. The keyword values are the task's defaults for the
    skill's parameters (`tester_<name>`); the functions are the task's part of the skill:

    prepare(ctx, suite, number) -> dict | None
        Make release `number` of the testers' suite: what the workers get as `shared` (an artifact,
        usually the suite with what runs it), and whatever else `check` needs. None when the suite
        cannot be released yet (say why with `ctx.log`).
    check(ctx, opened, commit, release) -> {'failing': bool, 'text': str}
        Run the release on `main` at `commit` and report it for the workers. `release` holds `number`,
        `commit`, `path` (where the workers find it), `suite` and what `prepare` returned; `opened`
        is what `open_main` yielded.
    open_main(ctx, commit) -> context manager
        What a check of `main` keeps open, opened once for a release and the testers' build (for
        example a container with `main` built). Default: nothing.
    build(ctx, opened) -> Artifact | None
        The team's build of `main` for the testers to probe, mounted for them at `paths['build']`, with
        the task's `tester_gaps` assignment instead of `tester_coverage`. Only a task with a `tester_gaps`
        text gives its testers the build. Default: none.
    variables(ctx, paths) -> dict
        The task's values for the testers' and the judge's prompts, besides the skill's own
        (${SUITE}, ${MINUTES}, ${RELEASES}, ${ANGLE}, ${DRAFTS}). `paths` are the agent's directories:
        `out` (its suite) and its inputs.
    """
    config.prompt_defaults(PROMPTS, parts=dict.fromkeys(TEXTS_WITH_PARTS, 'TESTER'))
    config.param('tester_enabled', enabled, description='Run independent testers and release their suite to the workers')
    config.param('tester_interval', interval, description='Seconds between releases; an assignment lasts until the next')
    config.param('tester_cutoff', cutoff, description='Seconds before the end after which nothing is assigned or released')
    config.param('tester_racers', racers, description='Testers writing at the same time (more than one: a judge merges them)')
    config.param('tester_angles', list(angles), description='The angles given to testers that write at the same time')
    config.param('tester_judge_limit', judge_limit, description="Seconds of an assignment that are the judge's, with several testers")
    config.param('tester_margin', margin, description="Seconds between an assignment's end and the release it is for")
    config.param('tester_recheck', recheck, description='Seconds a report on main is reused for a new session after main moved')
    config.param('tester_on_push', on_push, description='Also run the latest release when main moves, for the author of the push')
    config.param('tester_announce_when_ready', announce_when_ready,
                 description='Release a suite as soon as the testers finish it instead of at the next interval')
    config.param('tester_rerelease', rerelease,
                 description='Release the current suite again at an interval at which the testers added nothing')
    config.param('tester_reopen_on_fail', reopen_on_fail,
                 description='Reopen the slots of workers that left early when main fails a release')
    config.state(
        tester_suite=None,              # Artifact: the testers' cases so far
        tester_suite_announced=False,   # whether tester_suite has been released
        tester_latest=None,             # the latest release: {number, commit, path, suite, ...}
        tester_standing=None,           # the latest report on main: {at, commit, release, text}
    )
    is_enabled = lambda cfg: bool(cfg.get('tester_enabled'))  # noqa: E731
    open_main = open_main or (lambda ctx, commit: nullcontext(None))

    def whole_minutes(seconds: float) -> int:
        return max(1, round(float(seconds) / 60))

    def schedule(cfg: SkillConfig) -> str:
        """When suites are released, as the prompts say it."""
        text = f'every {whole_minutes(cfg.get("tester_interval"))} minutes'
        if float(cfg.get('tester_cutoff')) > 0:
            text += f' until {whole_minutes(cfg.get("tester_cutoff"))} minutes before the end'
        return text

    @config.worker_brief(name='tester', when=is_enabled)
    def tester_brief(cfg: SkillConfig) -> str:
        releases = schedule(cfg)
        # Partial: the workers' own values (${MCP_BOARD}, say) are filled in when a worker starts.
        return cfg.render_prompt('tester_brief', dict(RELEASES=releases[0].upper() + releases[1:]), partial=True)

    # ---- the testers' assignment
    def values(ctx: SkillContext, paths: dict[str, str], **own: Any) -> dict[str, Any]:
        return dict(variables(ctx, paths) if variables is not None else {}, SUITE=paths['out'], **own)

    def assignment(ctx: SkillContext, paths: dict[str, str], angle: str | None, seconds: float) -> str:
        given = values(ctx, paths, MINUTES=whole_minutes(seconds), RELEASES=schedule(ctx.config))
        # With the team's build, the task's own assignment for probing it (the skill has none).
        parts = [ctx.prompt('tester', **given), ctx.prompt('tester_gaps' if 'build' in paths else 'tester_coverage', **given)]
        if angle is not None:
            parts.append(ctx.prompt('tester_angle', ANGLE=angle, **given))
        return '\n\n'.join(parts)

    def write_suite(ctx: SkillContext, built: Artifact | None, until: float) -> Artifact | None:
        """One assignment: a tester, or several at once and a judge, until `until`."""
        suite: Artifact | None = ctx.state.get('tester_suite')
        count = int(ctx.params['tester_racers'])
        judge_seconds = float(ctx.params['tester_judge_limit'])

        def write(angle: str | None, deadline: float, label: str) -> Artifact | None:
            budget = max(60.0, deadline - ctx.now)
            return ctx.run_agent(
                lambda paths: assignment(ctx, paths, angle, budget),
                env=ENV,
                inputs={'build': built} if built is not None else {},
                seed=suite,
                timeout=budget,
                label=label,
            ).out

        if count <= 1:
            return write(None, until, 'tester')
        # Without angles the testers write freely and the judge still merges their drafts.
        own = list(ctx.params['tester_angles']) or [None]

        def race(index: int) -> Artifact | None:
            # One racer that fails takes no other's draft with it.
            try:
                return write(own[index % len(own)], until - judge_seconds, f'tester-{index + 1}')
            except SkillError as error:
                ctx.log(f'tester-{index + 1} wrote no draft: {error}')
                return None

        drafts = [draft for draft in ctx.parallel([(lambda index=index: race(index)) for index in range(count)])
                  if draft is not None]
        if len(drafts) < 2:
            return drafts[0] if drafts else None
        merged = ctx.overlay(*drafts, label='drafts-merged')
        names = [f'draft-{index + 1}' for index in range(len(drafts))]
        judged = ctx.run_agent(
            lambda paths: ctx.prompt('tester_judge', **values(
                ctx, paths, DRAFTS='\n'.join(f'- `{paths[name]}`' for name in names),
                MINUTES=whole_minutes(judge_seconds))),
            env=ENV,
            inputs=dict(zip(names, drafts)),
            seed=merged,
            timeout=judge_seconds,
            label='judge',
        )
        return judged.out or merged

    # ---- releases
    def release(ctx: SkillContext, opened: Any, commit: str, suite: Artifact) -> None:
        previous = ctx.state.get('tester_latest')
        number = int(previous['number']) + 1 if previous else 1
        prepared = prepare(ctx, suite, number)
        if prepared is None:
            return
        path = ctx.publish(prepared['shared'], f'release-{number}', namespace='tester')
        latest = dict(prepared, number=number, commit=commit, path=path, suite=suite)
        checked = check(ctx, opened, commit, latest)
        ctx.state['tester_latest'] = latest
        ctx.state['tester_standing'] = dict(at=ctx.now, commit=commit, release=number, text=checked['text'])
        ctx.state['tester_suite_announced'] = True
        ctx.save_state()
        ctx.dm_all(checked['text'])
        if checked['failing'] and ctx.params['tester_reopen_on_fail']:
            reopened = ctx.reopen_workers()
            if reopened:
                ctx.log(f'release {number}: reopened {", ".join(reopened)}')

    @config.every(
        lambda cfg: cfg.get('tester_interval'),
        start=0.0,
        until=lambda cfg, end: end - float(cfg.get('tester_cutoff')),
        name='tester_release',
        group='tester',
        serial=True,
        enabled=is_enabled,
    )
    def tester_release(ctx: SkillContext) -> None:
        """Release the growing suite on main and start the testers' next assignment."""
        every = float(ctx.params['tester_interval'])
        due = (int(ctx.now / every) + 1) * every
        # Cases are written only for a release that will happen.
        assign = due < ctx.end - float(ctx.params['tester_cutoff'])
        until = due - float(ctx.params['tester_margin'])
        suite = ctx.state.get('tester_suite')
        releasing = suite is not None and (ctx.params['tester_rerelease'] or not ctx.state.get('tester_suite_announced'))
        writers = None
        try:
            commit = ctx.repo_head()
            # What a check keeps open (a container with main built, say) is closed again before the wait
            # for the testers, who write until shortly before the next release.
            with open_main(ctx, commit) as opened:
                if assign:
                    # The build is the testers' only with an assignment to probe it: without the task's
                    # `tester_gaps` they write from the task (`tester_coverage`) and are not given it.
                    probing = build is not None and ctx.config.has_prompt('tester_gaps')
                    writers = ctx.submit(write_suite, ctx, build(ctx, opened) if probing else None, until)
                if releasing:
                    release(ctx, opened, commit, suite)
        except Exception as error:
            ctx.log(f'this release failed ({error}); the testers go on')
        if assign and writers is None:
            # Main could not be looked at: the testers write without its build.
            writers = ctx.submit(write_suite, ctx, None, until)
        if writers is None:
            return
        written = writers.result()
        if written is None:
            return
        ctx.state['tester_suite'] = written
        ctx.state['tester_suite_announced'] = False
        ctx.save_state()
        if ctx.params['tester_announce_when_ready'] and ctx.now < ctx.end:
            try:
                commit = ctx.repo_head()
                with open_main(ctx, commit) as opened:
                    release(ctx, opened, commit, written)
            except Exception as error:
                ctx.log(f'immediate release failed ({error}); will retry on next tick')

    # ---- how main stands on the latest release, for one worker
    def standing(ctx: SkillContext, commit: str, exact: bool) -> str:
        """The report on `main` at `commit`: the one kept in state `tester_standing` while main has not
        moved, and for a new session also while it is younger than `tester_recheck`."""
        latest = ctx.state['tester_latest']
        report = ctx.state.get('tester_standing')
        stale = report is None or report['release'] != latest['number']
        if stale or (report['commit'] != commit
                     and (exact or (ctx.now - float(report['at'])) > float(ctx.params['tester_recheck']))):
            with open_main(ctx, commit) as opened:
                checked = check(ctx, opened, commit, latest)
            report = dict(at=ctx.now, commit=commit, release=latest['number'], text=checked['text'])
            ctx.state['tester_standing'] = report
            ctx.save_state()
        return report['text']

    @config.on('session.begin', name='tester_welcome', group='tester', serial=True, enabled=is_enabled)
    def tester_welcome(ctx: SkillContext) -> None:
        """Tell a newly started worker how main stands on the latest test release."""
        if ctx.state.get('tester_latest') is None or ctx.agent is None:
            return
        text = standing(ctx, ctx.repo_head(), exact=False)
        if ctx.agent.session != ctx.event.get('session'):
            return
        ctx.dm(ctx.agent, text)

    @config.on(
        'repo.push',
        when=lambda ctx: bool(ctx.params['tester_on_push']) and ctx.agent is not None,
        name='tester_pushed',
        group='tester',
        serial=True,
        enabled=lambda cfg: is_enabled(cfg) and bool(cfg.get('tester_on_push')),
    )
    def tester_pushed(ctx: SkillContext) -> None:
        """When tester_on_push=True, tell the worker whose push moved main how main stands."""
        if ctx.state.get('tester_latest') is None or ctx.agent is None:
            return
        ctx.dm(ctx.agent, standing(ctx, ctx.repo_head(), exact=True))


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one. These leave parts to the task (${TESTER_<NAME>}, tester/<name>.txt).
TEXTS_WITH_PARTS = ('tester', 'tester_judge', 'tester_brief')

PROMPTS = {
    'tester': '''\
# Your role: independent tester

${TESTER_ROLE}
Work autonomously using the installed tools and local dependencies; internet access
is unavailable.

## Suite and deliverable

Your suite is the directory `${SUITE}`, where you start. ${TESTER_SUITE}
Finish each case before you start the next, so that the suite is complete whenever
the assignment ends.

${TESTER_OBSERVATIONS}

## Case format and resource limits

${TESTER_CASES}

${TESTER_TASK}
''',
    'tester_coverage': '''\
# This assignment: establish task coverage

The workers' implementation is not available to you; `/app` is the repository
at the base commit.

In the next ${MINUTES} minutes, establish broad coverage of the behavior the task
describes: its functions, options, formats, normal and unusual outputs, and
errors. Your suite keeps the cases of the earlier assignments, if any:
keep its useful cases and add what it does not cover yet. Write representative
cases, including empty/minimal inputs, boundaries, malformed
data, and option ordering/interactions. Vary test shapes rather than using
one fixed pattern. Add corner and bounded stress cases for the functions the
task describes.

Write cases and their test files, and exercise them with `run-cases` (new behavior should fail on the base commit).
The system releases your suite ${RELEASES}; at the next release it takes the
suite as it is and this assignment ends. Keep inputs and workloads bounded and
the suite ready for every release.
''',
    'tester_angle': '''\
# Your angle

Other testers write for this release at the same time, each from an angle of
its own, and a judge then keeps the better cases of all. Yours:

${ANGLE}

Start there and stay there while it yields cases; leave the rest to the others.
''',
    'tester_judge': '''\
# Your role: judge of the testers' suites

${TESTER_JUDGE_ROLE} Your job in the next ${MINUTES} minutes is to make one suite of theirs: the one
that is released to the workers. Work autonomously using the installed tools and local dependencies;
internet access is unavailable.

## What you have

The testers' suites, one directory each:

${DRAFTS}

The directory `${SUITE}`, where you start, holds all of them laid over one
another. ${TESTER_JUDGE_SUITES}

## What to do

Edit `${SUITE}` until it is the suite worth releasing.

${TESTER_JUDGE_RULES}

Whatever `${SUITE}` holds when your time ends is released, so remove and rename
in small steps that each leave a complete suite. Do not write new cases.

End with one paragraph: how many cases each tester contributed, how many you
kept, and what you removed and why.

${TESTER_TASK}
''',
    'tester_brief': '''\
**Testing.** ${RELEASES}, the system snapshots the repository's `main` branch and runs
the independent testers' growing test suite against it; a release is skipped while the testers
have no cases. Testcases and results arrive mid-turn.
Read-only suites, results and logs: `/opt/skills/tester`. To rerun a released suite locally, run
`bash <suite>/run-cases` from your repository root.
${TESTER_BRIEF}
Treat these tests as guidance: prioritize understanding failure patterns across
cases over making individual tests pass.
''',
}
