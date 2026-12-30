"""The tester skill: independent testers write a growing test suite for the team's work, and the workers
are told how `main` stands on it.

Each `tester_interval` the skill

1. starts the testers' next assignment: one tester agent, or `tester_racers` of them at once, each from
   an angle of its own, and a judge that makes one suite of their drafts;
2. releases the suite the last assignment left: it is published where the workers can read it, `main` is run
   on it, and every worker gets the result by direct message.

A worker that starts later, and with `tester_on_push` the worker whose push moved `main`, gets how
`main` stands on the latest release.

A team that has finished is let go once the testers' last suite was run on `main` as the team left it: an
assignment that is under way goes on for `tester_last_limit` at most, its suite is released, and a note on the board
says how `main` stands (so the run's result says it). When cases fail, the workers that are still there get them, and with
`tester_reopen_on_fail` a release that fails also brings back as many workers as have left. Both happen once for a
commit of `main`, and REVIVALS times in a run at most.

A tester is a session of the run's harness beside the team, with no account in it. It gets the user's request and
a checkout of `main`, and writes cases: a case is a command that checks something of the repository, with
the files it needs and its grounds, and passes when the command exits 0 (cases/run_cases.py). So it can be a unit
test, a script that looks at a document or at data, or whatever else shows that what was asked for is there.
A release is run on a fresh checkout of `main`, the failing cases twice, and once on the commit the task started from
(where it started from a repository), so that a regression can be told from something that was never there. The
workers get each failing case with its grounds and its output (cases/review.py).

The texts are the skill's, at the end of this file: `tester` (what a tester's session begins with: its
role), `tester_coverage` (its assignment), `tester_angle` (a racer's angle), `tester_judge` (what the
judge's session begins with) and `tester_brief` (what the workers are told about testing, for
${SKILL_BRIEFS}), with their parts `tester/<name>`. A task may replace any of them with its own prompt of the
same name (tasks/<task>/prompts/tester/<name>.txt for a part), and give the skill, in its skill pack:

- the environment `lab` the testers and the judge work in (`@config.env`; without one they work in a directory of
  their own with the checkout of `main` in it);
- `prepare`, `check`, `open_main`, `build` and `variables` (see `register_tester`), for cases of its own kind;
- `tester_gaps`, if it gives the testers the team's build: their assignment then (the skill has no text
  of its own for it: without one the testers are not given the build, and get `tester_coverage`).
"""

from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
import shlex
import sys
import threading
from typing import Any, Callable, ContextManager

from ..infra.config import SkillConfig, minutes
from ..infra.context import SkillContext
from ..infra.host import Artifact, EnvSpec, SkillError
from .cases import review as cases_review, run_cases

# Where the testers and the judge work: the environment of this name (`@config.env`), the task's or the skill's own.
ENV = 'lab'
# What a release is run in: opened with the commit, main's or the one the task started from.
MAIN_ENV = 'tester_main'
RUNNER = Path(__file__).resolve().parent / 'cases/run_cases.py'
# How often a run's failing cases may give a team that has finished more to do, or bring workers back.
REVIVALS = 3


def register_tester(
    config: SkillConfig,
    *,
    prepare: Callable[[SkillContext, Artifact, int], dict[str, Any] | None] | None = None,
    check: Callable[[SkillContext, Any, str, dict[str, Any]], dict[str, Any]] | None = None,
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
    last_limit: float = minutes(10),
    case_limit: float = minutes(3),
    suite_limit: float = minutes(10),
) -> None:
    """Register the tester skill on `config`. The keyword values are the task's defaults for the
    skill's parameters (`tester_<name>`); the functions are for a task whose cases are of another kind
    (`prepare` and `check` go together):

    prepare(ctx, suite, number) -> dict | None
        Make release `number` of the testers' suite: what the workers get as `shared` (an artifact,
        usually the suite with what runs it), and whatever else `check` needs. None when the suite
        cannot be released yet (say why with `ctx.log`).
    check(ctx, opened, commit, release) -> {'failing': bool | None, 'text': str}
        Run the release on `main` at `commit` and report it for the workers (None: the cases did not run). `release` holds `number`,
        `commit`, `path` (where the workers find it), `suite` and what `prepare` returned; `opened`
        is what `open_main` yielded. A check may also return a short `summary` for the final board note.
    open_main(ctx, commit) -> context manager
        What a check of `main` keeps open, opened once for a release and the testers' build (for
        example a container with `main` built). Default: nothing.
    build(ctx, opened) -> Artifact | None
        The team's build of `main` for the testers to probe, mounted for them at `paths['build']`, with
        the task's `tester_gaps` assignment instead of `tester_coverage`. Only a task with a `tester_gaps`
        text gives its testers the build. Default: none.
    variables(ctx, paths) -> dict
        The task's values for the testers' and the judge's prompts, besides the skill's own
        (${SUITE}, ${MINUTES}, ${RELEASES}, ${ANGLE}, ${DRAFTS}, and those of `own_variables`). `paths` are the
        agent's directories: `out` (its suite) and its inputs.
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
                 description='Bring back as many workers as have left when main fails a release')
    config.param('tester_last_limit', last_limit,
                 description='Seconds the testers may still write once the team has finished, before their last suite is run')
    config.param('tester_case_limit', case_limit, description='Seconds one case has')
    config.param('tester_suite_limit', suite_limit, description='Seconds a run of the whole suite has')
    config.state(
        tester_suite=None,              # Artifact: the testers' cases so far
        tester_suite_announced=False,   # whether tester_suite has been released
        tester_latest=None,             # the latest release: {number, commit, path, suite, ...}
        tester_standing=None,           # the latest report on main: {at, commit, release, text, failing, summary, told}
        tester_noted=None,              # the commit and the release of the last note on the board
        tester_revived=[],              # the commits of main whose failing cases gave a finished team more to do
    )
    is_enabled = lambda cfg: bool(cfg.get('tester_enabled'))  # noqa: E731
    open_main = open_main or (lambda ctx, commit: nullcontext(None))
    if (prepare is None) != (check is None):
        raise SkillError('the tester skill takes prepare and check together: they are of one kind of case')
    prepare, check = prepare or prepare_cases, check or check_cases
    if ENV not in config.envs:
        config.env(ENV)(lambda host: EnvSpec(ENV, agent=True, setup=lambda env: env.checkout(host.head(), 'repository')))
    if MAIN_ENV not in config.envs:
        config.env(MAIN_ENV)(lambda _host, commit: EnvSpec(MAIN_ENV, setup=lambda env: env.checkout(commit, 'repository')))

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

    # Held by a release with its assignment, and by the last one: the team has finished only once in `last` until when
    # the testers may write.
    working = threading.Lock()
    last: dict[str, float] = {}

    def last_seconds(cfg: SkillConfig) -> float:
        """How long the run's end waits for the testers at most: the assignment, and the release that is under way
        and the last one, each with its runs on main, again and on the base commit."""
        judge = float(cfg.get('tester_judge_limit')) if int(cfg.get('tester_racers')) > 1 else 0.0
        suite, case = float(cfg.get('tester_suite_limit')), float(cfg.get('tester_case_limit'))
        return float(cfg.get('tester_last_limit')) + judge + 2 * (2 * suite + 3 * case + minutes(6)) + minutes(5)

    # ---- the testers' assignment
    def values(ctx: SkillContext, paths: dict[str, str], **own: Any) -> dict[str, Any]:
        return dict(own_variables(ctx, paths), **(variables(ctx, paths) if variables is not None else {}),
                    SUITE=paths['out'], **own)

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
            deadline = ctx.now + budget
            ran = ctx.run_agent(
                lambda paths: assignment(ctx, paths, angle, budget),
                env=ENV,
                inputs={'build': built} if built is not None else {},
                seed=suite,
                timeout=lambda: min(deadline, last.get('until', deadline)) - ctx.now,
                label=label,
            )
            if not ran.ok:
                ctx.log(f'{label} did not come to its end: {ran.error or ran.stop}')
            return ran.out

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
        judge_seconds = min(judge_seconds, max(60.0, until - ctx.now))
        try:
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
        except SkillError as error:
            ctx.log(f'the judge failed, and the drafts are taken as they are: {error}')
            return merged
        return judged.out or merged

    # ---- releases
    def revive(ctx: SkillContext, commit: str, there: list, text: str) -> bool:
        """What failing cases bring about once workers have finished: the ones in `there` get them, and with
        `tester_reopen_on_fail` as many are brought in as have left. False when that gives nobody more to do."""
        revived = ctx.state['tester_revived']
        if commit in revived or len(revived) >= REVIVALS:
            return False
        ctx.dm(there, text)
        names = []
        if ctx.params['tester_reopen_on_fail']:
            try:
                names = ctx.reopen_workers()
            except SkillError as error:
                ctx.log(str(error))
        if names:
            ctx.log(f'main fails; brought in for the workers that have left: {", ".join(names)}')
        if there or names:
            revived.append(commit)
        return bool(there or names)

    def release(ctx: SkillContext, opened: Any, commit: str, suite: Artifact, tell: bool = True) -> None:
        previous = ctx.state.get('tester_latest')
        number = int(previous['number']) + 1 if previous else 1
        prepared = prepare(ctx, suite, number)
        if prepared is None:
            return
        path = ctx.publish(prepared['shared'], f'release-{number}', namespace='tester')
        latest = dict(prepared, number=number, commit=commit, path=path, suite=suite)
        checked = check(ctx, opened, commit, latest)
        ctx.state['tester_latest'] = latest
        ctx.state['tester_standing'] = dict(at=ctx.now, commit=commit, release=number, **checked)
        ctx.state['tester_suite_announced'] = True
        ctx.save_state()
        if tell:
            ctx.dm_all(checked['text'])
            ctx.state['tester_standing']['told'] = True
            ctx.save_state()
            if checked['failing']:
                revive(ctx, commit, [], '')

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
        with working:
            if 'until' not in last:
                release_and_assign(ctx)

    def release_and_assign(ctx: SkillContext) -> None:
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
        # A suite to which nothing was added has been released (`tester_rerelease` has it released again all the same).
        latest = ctx.state.get('tester_latest')
        known = latest is not None and run_cases.digest(Path(latest['suite'].path)) == run_cases.digest(Path(written.path))
        ctx.state['tester_suite'] = written
        ctx.state['tester_suite_announced'] = known
        ctx.save_state()
        if ctx.params['tester_announce_when_ready'] and not known and ctx.now < ctx.end and 'until' not in last:
            try:
                commit = ctx.repo_head()
                with open_main(ctx, commit) as opened:
                    release(ctx, opened, commit, written)
            except Exception as error:
                ctx.log(f'immediate release failed ({error}); will retry on next tick')

    # ---- the end of a run whose team has finished
    @config.on('team.finished', name='tester_last', group='tester', serial=True, enabled=is_enabled, within=last_seconds)
    def tester_last(ctx: SkillContext) -> bool:
        """Run the testers' last suite on main as the team left it; whether its failing cases gave the team more to do."""
        # In a run with a time limit, half of what is left of it at most: the suite is still to be run.
        last['until'] = ctx.now + min(float(ctx.params['tester_last_limit']), ctx.remaining / 2)
        try:
            with working:
                return last_release(ctx, bool(ctx.event.get('final')))
        finally:
            last.clear()

    def last_release(ctx: SkillContext, final: bool) -> bool:
        suite, commit = ctx.state.get('tester_suite'), ctx.repo_head()
        if suite is not None and not ctx.state.get('tester_suite_announced'):
            with open_main(ctx, commit) as opened:
                release(ctx, opened, commit, suite, tell=False)
        if ctx.state.get('tester_latest') is None:
            ctx.log('the team has finished, and the testers left no case to run')
            return False
        standing(ctx, commit, exact=True)
        report = ctx.state['tester_standing']
        if ctx.state.get('tester_noted') != [commit, report['release']]:
            found = report.get('summary')
            if not found:
                found = {None: 'the cases did not run to their end', False: 'no case fails'}.get(report['failing'], 'cases fail')
            ctx.board(report['text'], kind='FAIL' if report['failing'] else 'FACT',
                      headline=f'Test release {report["release"]}, main at {commit[:10]}: {found}')
            ctx.state['tester_noted'] = [commit, report['release']]
        if final or not report['failing']:
            return False
        # A report that every worker was told: the ones that are still there left it so.
        there = [] if report.get('told') else [worker for worker in ctx.workers if worker.session and not worker.retired]
        return revive(ctx, commit, there, report['text'])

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
            report = dict(at=ctx.now, commit=commit, release=latest['number'], **checked)
            if ctx.state['tester_latest']['number'] == latest['number']:    # else a newer release has its own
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


# ---- the skill's own kind of case (cases/run_cases.py)
def own_variables(ctx: SkillContext, paths: dict[str, str]) -> dict[str, Any]:
    """What the testers' and the judge's texts say of the request, of the cases' limits and of how to run them."""
    repository = str(Path(paths['out']).parent / 'repository')
    limits = {name: int(float(ctx.params[f'tester_{name}_limit'])) for name in ('case', 'suite')}
    return dict(REQUEST=ctx.request, REPOSITORY=repository, CASE_SECONDS=limits['case'], SUITE_SECONDS=limits['suite'],
                RUN_CASES=shlex.join([sys.executable, '-E', str(RUNNER), '--suite', paths['out'], '--repo', repository,
                                      '--timeout', str(limits['case']), '--budget', str(limits['suite'])]))


def prepare_cases(ctx: SkillContext, suite: Artifact, number: int) -> dict[str, Any] | None:
    """A release is the suite with its runner, which a worker runs from its own checkout; a suite without a case is
    not released."""
    if not run_cases.cases(suite.path):
        return None
    runner = ctx.files({
        'run_cases.py': RUNNER.read_text(encoding='utf-8'),
        'run-cases': f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -E "$(dirname "$0")/run_cases.py" "$@"\n'}, label='runner')
    return dict(shared=ctx.overlay(suite, runner, label=f'release-{number}'))


def check_cases(ctx: SkillContext, _opened: Any, commit: str, release: dict[str, Any]) -> dict[str, Any]:
    """Run a release on `main` at `commit`, its failing cases a second time and on the commit the task started from,
    and review them for the workers."""
    number, path, seconds = release['number'], release['path'], float(ctx.params['tester_suite_limit'])
    head = (f'Test release {number}, main at {commit[:10]}. The suite: {path}; from the top of your checkout, '
            f'`sh {shlex.quote(f"{path}/run-cases")}` runs it (`-v` shows the output, `<area>/<name>` runs one case).\n\n')

    def run(box, name: str, budget: float, more: str = '') -> dict[str, Any] | None:
        limit = int(float(ctx.params['tester_case_limit']))
        ran = box.run(shlex.join([sys.executable, '-E', str(RUNNER), '--suite', 'suite', '--repo', 'repository', '--reset',
                                  '--timeout', str(limit), '--budget', str(int(budget)), '--json', f'report/{name}.json'])
                      + f' {more} > report/{name}.log 2>&1', timeout=budget + limit + 120)
        try:
            return json.loads(box.read(f'report/{name}.json', limit=1 << 28))['cases'] if ran['code'] in (0, 1) else None
        except (SkillError, ValueError):
            return None         # the runner itself failed, which it says in the log, with the exit status of a failing case

    with ctx.open_env(MAIN_ENV, commit, label=f'release-{number}') as box:
        box.put(release['suite'], 'suite')
        box.put('', 'report/main.log')
        cases = run(box, 'main', seconds)
        failing = cases is not None and any(result['status'] == 'FAIL' for result in cases.values())
        again = run(box, 'again', seconds / 2, '--failed-in report/main.json') if failing else None
        logs = box.take('report')
    base, before = ctx.run_config.base, None
    if failing and base and base != commit:
        try:
            with ctx.open_env(MAIN_ENV, base, label=f'base-{number}') as box:
                box.put(release['suite'], 'suite')
                box.put(logs, 'report')
                before = run(box, 'base', seconds / 2, '--failed-in report/main.json') or {}
                logs = box.take('report')
        except SkillError as error:
            ctx.log(f'the failing cases were not run on the base commit {base[:10]}: {error}')
            before = {}
    name = f'report-{number}-{commit[:10]}'
    if cases is None:
        saved = ctx.publish(logs, name, namespace='tester')
        return dict(failing=None, text=head + 'The cases did not run to their end on main. This is an error of the '
                                                f'testing, not a result of main. Logs: {saved}.')
    result = cases_review.review(release['suite'].path, cases, again, before, str(commit))
    review = ctx.files({'REVIEW.md': result['text']}, label='review')
    saved = ctx.publish(ctx.overlay(logs, review, label=name), name, namespace='tester')
    summary = f'{result["passed"]} passed' if result['ran'] else '0 checked'
    if result['failed']:
        summary += f', {len(result["failed"])} failed'
    if result['invalid']:
        summary += f', {result["invalid"]} invalid'
    if result['skipped']:
        summary += f', {result["skipped"]} skipped'
    return dict(failing=bool(result['failed']), summary=summary,
                text=f'{head}{result["text"]}\n\nThis review is saved at {saved}/REVIEW.md.')


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one. These have parts (${TESTER_<NAME>}, tester/<name>), each replaced in the same way.
TEXTS_WITH_PARTS = ('tester', 'tester_judge', 'tester_brief')

PROMPTS = {
    'tester': '''\
# Your role: independent tester

${TESTER_ROLE}
Work autonomously: nobody answers questions.

## Suite and deliverable

Your suite is the directory `${SUITE}`. ${TESTER_SUITE}
Finish each case before you start the next, so that the suite is complete whenever
the assignment ends.

${TESTER_OBSERVATIONS}

## Case format and limits

${TESTER_CASES}

${TESTER_TASK}
''',
    'tester_coverage': '''\
# This assignment

In the next ${MINUTES} minutes, cover what the request asks for: each thing it names, normal and unusual
cases of it, and errors. Your suite keeps the cases of the earlier assignments, if any: keep the useful ones,
remove those that no longer say anything, and add what is not covered yet, above all what the team has added since.
Include empty and minimal inputs, boundaries, malformed data, and combinations. Vary the shape of the cases
rather than using one fixed pattern.

Write cases and their files, and run them. The suite is released ${RELEASES}; the next release takes the
suite as it is then, and this assignment ends. Keep it ready for that at every moment.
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
that is released to the workers. Work autonomously: nobody answers questions.

## What you have

The testers' suites, one directory each:

${DRAFTS}

The directory `${SUITE}` holds all of them laid over one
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
**Testing.** ${RELEASES}, independent testers' growing suite is run on `main`, and you get every failing case by
direct message, in the middle of your turn too, with where the suite and the logs are; there is no release while the
testers have no cases.
${TESTER_BRIEF}
Treat the cases as guidance: understand what a failure has in common with others
rather than making single cases pass.
''',
    # The parts, for cases of the skill's own kind.
    'tester/role': '''\
A team of workers is doing what the request below asks for, in one repository. Your job in each assignment is to
write useful cases for their work: reveal what is missing, expose mistakes and regressions, and give failures that
can be reproduced. Your deliverable is the cases and their files in your suite. You take no part in the work
itself: change nothing in the team's repository.
''',
    'tester/suite': '''\
It keeps the suite of the earlier assignments, if any.
At each release the suite is run on the team's `main`, and the workers get every failing case with its grounds
and its output. Keep cases that guard against regressions.
''',
    'tester/observations': '''\
## What a case may expect

The request is the specification. `${REPOSITORY}` is the team's `main` as it is now: read it to see how things are
named, built and used, and what was there before. What the team wrote is what you test, not what you
expect from it: ground every expected value in the request, or in what the repository had to keep.

- Where the request allows more than one reading, check only what holds under all of them.
- What the team has not begun yet will fail. That is useful once, as one case for each thing that is missing.
- No case may depend on timing, on order or on the network, or change anything outside its own files.
''',
    'tester/cases': '''\
A case is a directory `cases/<area>/<name>/`: a `case.json` with the command that runs
the case from the top of the repository and its grounds (the sentence of the request it checks,
or what it keeps), and the files it needs under `files/`, at their paths in the repository. For example, with
`files/tests/test_widths.py`:

```json
{"command": "python -m pytest -q tests/test_widths.py", "grounds": "..."}
```

The case's files are put in place, its command is run, and they are removed
again; they must not replace a file the repository has. A case passes when its
command exits 0. Any command will do that tells whether what was asked for is there: a test, a build, a script that
looks at a document or at data. This runs your cases as a release does (`-v` shows their output, and
`<area>/<name>` at the end runs one):

```bash
${RUN_CASES}
```

Keep cases small. Each has ${CASE_SECONDS} seconds, and the whole suite ${SUITE_SECONDS}.
''',
    'tester/judge_role': '''\
A team of workers is doing what the request below asks for. Several independent testers have just written cases for
their work, each starting from the same earlier suite.
''',
    'tester/judge_suites': '''\
Where two testers wrote a case of the same name, it holds the later tester's files, mixed with the other's where
their file names differ.

${TESTER_CASES}

`${REPOSITORY}` is the team's `main` as it is now.
''',
    'tester/judge_rules': '''\
- Where two testers wrote a case of the same name, restore one tester's whole
  case from its directory, or keep both under different names if they check
  different things.
- Remove cases that check the same as another case, and cases whose expected value rests on neither the request
  nor what the repository had to keep.
- Where two cases rest on readings of the request that exclude each other, keep
  the one whose grounds quote the request more exactly, and remove the other.
- Remove cases that are reported as invalid, and cases that depend on timing, order or the network.
- If the suite does not finish in its time, remove the slowest cases that add the least.
''',
    'tester/task': '''\
## The request

${REQUEST}
''',
    'tester/brief': '''\
Nobody has reviewed the cases: each is its tester's reading of the request, and its grounds say what that rests on.
''',
}
