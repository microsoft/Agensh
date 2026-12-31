"""The CI gate: `main` keeps passing its full suite.

A run names the commands (`main_checks`, `pr_checks`), whatever tells for its files that they are in order: tests, a
build, a linter, a script that looks at documents or data. The skill runs them itself, each time on a fresh checkout,
as the user, and reports them as commit statuses: `pr_checks` on every open pull request (`agensh / pr`), and
`main_checks`, the full suite, on `main` after it moved (`agensh / main`). When
main fails, the author of the breaking merge is told first and the whole team after `team_alert_after`; until
main passes, only fix-main PRs (titled `[fix-main] ...`) can merge, through the status
`agensh/main-health` the skill posts on every open PR. After `lift_after` the restriction is lifted, so the
team is not stalled. The launcher has the repository's merge rules require `required_checks`, and with
`require_latest_main` the latest `main` too: two pull requests can each pass their checks and break `main` together.
A run does not end before the suite has run on the `main` its team has left.

The messages are the prompts `ci_gate_broken` (to the worker whose merge broke main), `ci_gate_broken_unknown`
(to every worker, when no worker's merge is known to have), `ci_gate_team`, `ci_gate_lifted` and `ci_gate_recovered`
(${SHA}, ${CHANGE}, ${MINUTES}, ${LOG}), and what the workers are told from the start is `ci_gate_brief` (${PULLS},
${MAIN}): the skill's own texts are at the end of this file, and a task may have its own.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import threading

from ..infra.config import SkillConfig, minutes
from ..infra.context import SkillContext
from ..infra.host import EnvSpec, SkillError

PR_CHECK = 'agensh / pr'
MAIN_CHECK = 'agensh / main'
HEALTH_CHECK = 'agensh/main-health'
FIX_TITLE = '[fix-main]'
TEAM_ALERT_AFTER = 15 * 60
LIFT_AFTER = 60 * 60
# The gate's newest actions kept in its state.
HISTORY = 50
# How many pull requests are checked at the same time.
PULLS_AT_ONCE = 4


def required_checks(config: SkillConfig) -> list[str]:
    """The commit statuses that a pull request needs before it merges."""
    return [HEALTH_CHECK, *([PR_CHECK] if config.get('pr_checks') else [])]


def is_fix_pr(pull):
    return str(pull.get('title', '')).lower().startswith(FIX_TITLE)


@dataclass
class HealthGate:
    """Decides alerts and per-PR statuses from the full suite's result on main.

    observe() takes the main check's state for the current main head and returns the
    actions to take, so the timing rules stay testable without Gitea.
    """
    checked: bool = False       # whether the suite has run to its end on any main yet
    red_since: float = None
    broken_sha: str = ''
    team_alerted: bool = False
    lifted: bool = False
    history: list = field(default_factory=list)

    @property
    def red(self):
        return self.red_since is not None

    def observe(self, state, sha, now, *, team_alert_after=TEAM_ALERT_AFTER, lift_after=LIFT_AFTER):
        actions = []
        # A suite that cannot be run holds the pull requests up no longer than one that fails.
        self.checked = self.checked or state in ('success', 'failure', 'error') or now >= lift_after
        if state in ('failure', 'error'):
            if not self.red:
                self.red_since, self.broken_sha = now, sha
                self.team_alerted = self.lifted = False
                actions.append('broken')
            elif not self.team_alerted and now - self.red_since >= team_alert_after:
                self.team_alerted = True
                actions.append('alert_team')
            if not self.lifted and now - self.red_since >= lift_after:
                self.lifted = True
                actions.append('lift')
        elif state == 'success' and self.red:
            actions.append('recovered')
            self.red_since, self.broken_sha = None, ''
            self.team_alerted = self.lifted = False
        for action in actions:
            self.history.append({'at': now, 'action': action, 'sha': sha})
        del self.history[:-HISTORY]
        return actions

    def pr_status(self, pull, lift_after=LIFT_AFTER):
        """The main-health status a PR head should carry: (state, description)."""
        if not self.checked:
            return 'pending', 'main has not been checked yet'
        if not self.red:
            return 'success', 'main passes its full suite'
        if self.lifted:
            return 'success', f'main is still failing; the fix-main restriction lifted after {round(lift_after / 60)} minutes'
        if is_fix_pr(pull):
            return 'success', 'fix-main PR: may merge while main is failing'
        return 'pending', 'main is failing; only fix-main PRs merge until it passes'


def check_state(statuses, context):
    """The latest state of one status context, from Gitea's combined status list."""
    matching = [s for s in statuses or [] if s.get('context') == context]
    if not matching:
        return None
    latest = max(matching, key=lambda s: (s.get('updated_at') or s.get('created_at') or '', s.get('id', 0)))
    return latest.get('status') or latest.get('state')


def main_check(ctx: SkillContext) -> tuple[str, str | None]:
    """main's head and the state of its full suite there (None when it has not run, or cannot be read); the
    head is '' when main cannot be read."""
    code, branch = ctx.gitea('GET', '/branches/main')
    if code != 200 or not isinstance(branch, dict):
        return '', None
    sha = (branch.get('commit') or {}).get('id', '')
    if not sha:
        return '', None
    code, combined = ctx.gitea('GET', f'/commits/{sha}/status')
    return sha, check_state((combined or {}).get('statuses'), MAIN_CHECK) if code == 200 else None


def register_ci_gate(
    config: SkillConfig,
    *,
    enabled: bool = True,
    main_checks: list[str] | tuple[str, ...] = (),
    pr_checks: list[str] | tuple[str, ...] = (),
    require_latest_main: bool = False,
    check_timeout: float = minutes(15),
    check_every: float = 15.0,
    team_alert_after: float = float(TEAM_ALERT_AFTER),
    lift_after: float = float(LIFT_AFTER),
) -> None:
    """Register the hooks that run the checks, post `agensh/main-health` on the open PRs and alert the workers, and
    the workers' brief about it. Without `main_checks` there is no gate.

    Prompts: `ci_gate_brief`, `ci_gate_broken`, `ci_gate_broken_unknown`, `ci_gate_team`, `ci_gate_lifted`,
    `ci_gate_recovered`."""
    config.prompt_defaults(PROMPTS)
    config.param('ci_gate_enabled', enabled, description="Watch main's full suite and let only fix-main PRs merge while it fails")
    config.param('ci_gate_every', check_every, description="Seconds between looks at main, at the open PRs and at main's full suite")
    config.param('main_checks', list(main_checks), description='The full suite: commands run on main, from the top of the repository')
    config.param('pr_checks', list(pr_checks), description='Commands run on every pull request, which it needs to pass to merge')
    config.param('require_latest_main', require_latest_main, description='Whether a pull request needs the latest main in it to merge, for pr_checks to have passed on what main becomes')
    config.param('check_timeout', check_timeout, description='Seconds each command of the checks has')
    config.param('team_alert_after', team_alert_after, description='Seconds main fails before every worker is alerted')
    config.param('lift_after', lift_after, description='Seconds main fails before the fix-main restriction is lifted')
    config.state(
        ci_gate={},    # the gate (HealthGate's fields) and the change that broke main
        ci_main={},    # main's commit that was checked last, the last one that passed, and where the log is
        ci_last='',    # main as the team left it, when it had finished and was told that main fails
        ci_pulls={},   # head sha -> how its checks ended
    )

    def is_enabled(cfg: SkillConfig) -> bool:
        enabled = bool(cfg.get('ci_gate_enabled')) and bool(cfg.get('main_checks'))
        if enabled and cfg.get('require_latest_main') and not cfg.get('pr_checks'):
            raise SkillError('require_latest_main needs pr_checks: without them nothing is checked on the latest main')
        return enabled

    @config.worker_brief(name='ci_gate', when=is_enabled)
    def _ci_gate_brief(cfg: SkillConfig) -> str:
        def listed(name: str) -> str:
            return ', '.join(f'`{command}`' for command in cfg.get(name))
        pulls = (f'A pull request merges once its checks have passed (`{PR_CHECK}`): {listed("pr_checks")}. '
                 if cfg.get('pr_checks') else '')
        if cfg.get('require_latest_main'):
            pulls += ('It needs the latest `main` in it: when `main` has moved, the merge is refused (the tool may say '
                      'only `405 Method Not Allowed`). Merge `main` into your branch and push, and the checks run again. A '
                      'scheduled merge (`merge_when_checks_succeed`) waits for this too, and nothing tells you. ')
        return cfg.render_prompt('ci_gate_brief', dict(PULLS=pulls, MAIN=listed('main_checks')), partial=True)

    # ---- the checks
    checking, gating = threading.Lock(), threading.Lock()

    @config.env('ci_gate')
    def _checkout(_host, commit: str) -> EnvSpec:
        """The repository at a commit, for the checks."""
        return EnvSpec('ci_gate', environment=dict(CI='true'), setup=lambda env: env.checkout(commit))

    def report(ctx: SkillContext, sha: str, context: str, state: str, description: str) -> None:
        code, answer = ctx.gitea('POST', f'/statuses/{sha}', dict(state=state, context=context, description=description[:250]))
        if not 200 <= code < 300:
            raise SkillError(f'the status {context} of {sha[:12]} was not posted (HTTP {code}): {str(answer)[:200]}')

    def run_checks(ctx: SkillContext, sha: str, context: str, commands: list[str]) -> tuple[str, str, str]:
        """Run the commands on the repository at `sha`, up to the first that fails. Returns the state, what is to be
        said of it, and where the log is."""
        report(ctx, sha, context, 'pending', 'the checks are running')
        kind = context.rsplit(' ', 1)[-1]
        state, said, log = 'success', 'every check passed', []
        with ctx.open_env('ci_gate', sha, label=f'{kind}-{sha[:8]}') as box:
            for command in commands:
                ran = box.run(f'cd repository && {{ {command}\n}}', timeout=float(ctx.params['check_timeout']))
                # The run is ending, and took the checkout away under the command: that says nothing of the commit.
                ctx.check_cancelled()
                log.append(f'$ {command}\n{ran["out"].rstrip()}\n[exit {ran["code"]}, {ran["seconds"]:g} s]\n')
                if ran['code']:
                    state, said = 'failure', f'{"timed out" if ran["timed_out"] else "failed"}: {command}'
                    break
        kept = ctx.files({'log.txt': '\n'.join(log)}, label=f'{kind}-log')
        path = ctx.publish(kept, f'{kind}-{sha[:12]}', namespace='ci') + '/log.txt'
        return state, f'{said[:120]} (log: {path})', path

    @config.every(
        lambda cfg: cfg.get('ci_gate_every'), name='ci_main', group='ci_gate', serial=True, enabled=is_enabled)
    def _ci_main(ctx: SkillContext) -> None:
        """Run the full suite on main when it has moved."""
        with checking:
            sha, last = ctx.repo_head(), ctx.state.setdefault('ci_main', {})
            if sha != last.get('commit'):
                state, said, log = run_checks(ctx, sha, MAIN_CHECK, list(ctx.params['main_checks']))
                # What the gate tells the workers is known before the status that it acts on.
                ctx.state['ci_main'] = dict(commit=last.get('commit'), passed=last.get('passed'), log=log)
                report(ctx, sha, MAIN_CHECK, state, said)
                ctx.state['ci_main'].update(commit=sha, **(dict(passed=sha) if state == 'success' else {}))
                ctx.save_state()

    @config.every(
        lambda cfg: cfg.get('ci_gate_every'), name='ci_pulls', group='ci_gate', serial=True,
        enabled=lambda cfg: is_enabled(cfg) and bool(cfg.get('pr_checks')))
    def _ci_pulls(ctx: SkillContext) -> None:
        """Run the pull requests' checks on every open one whose head has not had them."""
        pulls = ctx.open_pulls()
        if pulls is None:
            return
        done: dict[str, str] = ctx.state.setdefault('ci_pulls', {})
        heads = list(dict.fromkeys(pull['head']['sha'] for pull in pulls if (pull.get('head') or {}).get('sha')))
        for sha in [sha for sha in done if sha not in heads]:
            del done[sha]

        def check(sha: str) -> None:
            try:
                state, said, _ = run_checks(ctx, sha, PR_CHECK, list(ctx.params['pr_checks']))
                report(ctx, sha, PR_CHECK, state, said)
                done[sha] = state
            except SkillError as error:
                ctx.log(f'WARN: the checks of {sha[:12]} did not run, and are run again: {error}')
        ctx.parallel([lambda sha=sha: check(sha) for sha in heads if sha not in done], max_workers=PULLS_AT_ONCE)
        ctx.save_state()

    # ---- the gate
    def breaking_change(ctx: SkillContext, sha: str) -> tuple[str, str]:
        """The merge that made `sha` main, and the account that merged it ('' when that is not known)."""
        passed = (ctx.state.get('ci_main') or {}).get('passed')
        code, commit = ctx.gitea('GET', f'/git/commits/{sha}')
        parents = [parent.get('sha') for parent in commit.get('parents') or []] if code == 200 and isinstance(commit, dict) else []
        if passed and parents and parents[0] != passed:
            return f'one of the merges since {passed[:12]}, which passed', ''
        pulls = ctx.gitea_list('/pulls?state=closed&sort=recentupdate', pages=3, partial=True)
        if pulls is None:
            return 'a change Gitea did not name (its merged PRs could not be listed)', ''
        for pull in pulls:
            if pull.get('merged') and pull.get('merge_commit_sha') == sha:
                return f'PR #{pull["number"]}', (pull.get('merged_by') or pull.get('user') or {}).get('login', '')
        return 'a direct push or an older merge', ''

    def notify(ctx: SkillContext, action: str, gate: HealthGate, sha: str, change: str, author: str) -> None:
        minutes = int((ctx.now - gate.red_since) / 60) if gate.red_since is not None else 0
        values = dict(SHA=(gate.broken_sha or sha)[:12], CHANGE=change, MINUTES=str(minutes),
                      LOG=(ctx.state.get('ci_main') or {}).get('log') or 'not there yet')
        if action == 'broken':
            ctx.log(f'main fails at {sha[:12]} after {change}; only fix-main PRs merge')
            ctx.board(f'main fails its full suite at {sha[:8]} ({change}); only fix-main PRs merge', kind='FAIL')
            # The worker whose account merged it, when it is still there; else every worker.
            merger = [worker for worker in ctx.workers if author and worker.account == author and not worker.retired]
            if merger:
                ctx.dm(merger, ctx.prompt('ci_gate_broken', **values), kind='urgent')
            else:
                ctx.dm(ctx.workers, ctx.prompt('ci_gate_broken_unknown', **values), kind='urgent')
        elif action == 'alert_team':
            ctx.log(f'main still failing after {minutes}m; alerting every worker')
            ctx.dm_all(ctx.prompt('ci_gate_team', **values), kind='urgent')
        elif action == 'lift':
            ctx.log(f'main failed for {minutes}m; fix-main restriction lifted')
            ctx.chat(ctx.prompt('ci_gate_lifted', **values))
        elif action == 'recovered':
            ctx.log(f'main passes again at {sha[:12]}')
            ctx.board(f'main passes its full suite again at {sha[:8]}', kind='FACT')
            ctx.chat(ctx.prompt('ci_gate_recovered', **values))

    @config.every(
        lambda cfg: cfg.get('ci_gate_every'),
        start=lambda cfg: cfg.get('ci_gate_every'),
        name='ci_gate',
        group='ci_gate',
        serial=True,
        enabled=is_enabled,
    )
    def _ci_gate(ctx: SkillContext) -> None:
        """Watch main's full suite, post `agensh/main-health` on open PRs, and alert the workers."""
        with gating:
            gate_main(ctx)

    def last_seconds(cfg: SkillConfig, _end: float) -> float:
        # A suite that is under way, and one more on the last main.
        return 2 * len(cfg.get('main_checks')) * float(cfg.get('check_timeout')) + minutes(5)

    @config.on('team.finished', name='ci_gate_last', group='ci_gate', serial=True, enabled=is_enabled, within=last_seconds)
    def _ci_gate_last(ctx: SkillContext) -> bool:
        """Run the full suite on main as the team left it; whether its failure gave a worker that is still there more to do."""
        _ci_main(ctx)
        with gating:
            gate_main(ctx)
        sha = (ctx.state.get('ci_main') or {}).get('commit')
        passes = (ctx.state.get('ci_gate') or {}).get('red_since') is None
        if passes or ctx.state.get('ci_last') == sha:
            return False
        ctx.state['ci_last'] = sha
        ctx.save_state()
        return not ctx.event.get('final') and any(worker.session and not worker.retired for worker in ctx.workers)

    def gate_main(ctx: SkillContext) -> None:
        sha, state = main_check(ctx)
        if not sha:
            return
        record = ctx.state.setdefault('ci_gate', {})
        gate = HealthGate(**{f.name: record[f.name] for f in fields(HealthGate) if f.name in record})
        red_since = gate.red_since
        actions = gate.observe(state, sha, ctx.now, team_alert_after=float(ctx.params['team_alert_after']),
                               lift_after=float(ctx.params['lift_after']))
        author = ''
        if 'broken' in actions:
            record['change'], author = breaking_change(ctx, sha)
        # Kept before anyone is told: a notice that fails is not given again at every check.
        record.update(asdict(gate))
        ctx.save_state()
        pulls = ctx.open_pulls()
        if pulls is not None:
            ctx.commit_statuses(HEALTH_CHECK, {pull['head']['sha']: gate.pr_status(pull, float(ctx.params['lift_after']))
                                               for pull in pulls if (pull.get('head') or {}).get('sha')})
        for action in actions:
            try:
                # A recovery is told with the time main had been failing.
                notify(ctx, action, gate if action != 'recovered' else HealthGate(red_since=red_since), sha,
                       record.get('change', ''), author)
            except SkillError as error:
                ctx.log(f'WARN: the {action} notice was not given: {error}')


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'ci_gate_brief': (
        '**Checks.** ${PULLS}After each merge the full suite runs on `main`: ${MAIN}. While `main` fails it, only pull '
        'requests whose title starts with `[fix-main]` merge. Run these yourself before you open a pull request.\n'
    ),
    'ci_gate_broken': (
        'URGENT: `main` fails its full suite (`agensh / main`) at ${SHA}, the merge of ${CHANGE}. '
        'You merged it, so you fix it: find the failure in the log (${LOG}), then open '
        'a PR whose title starts with `[fix-main]`. Until `main` passes, '
        'only fix-main PRs can merge. Tell the team in the channel what you found.\n'
    ),
    'ci_gate_broken_unknown': (
        'URGENT: `main` fails its full suite (`agensh / main`) at ${SHA}, after ${CHANGE}; no worker who '
        'is still here is known to have broken it. The failure is in the log (${LOG}); one of you takes it '
        '(settle who by direct message) and opens a PR whose title starts with `[fix-main]`. '
        'Until `main` passes, only fix-main PRs can merge.\n'
    ),
    'ci_gate_team': (
        'URGENT: `main` has failed its full suite (`agensh / main`) for ${MINUTES} minutes, since '
        '${SHA} (${CHANGE}). Only PRs titled `[fix-main] ...` can merge until '
        'it passes. The log is ${LOG}. Check the channel and the board for who is fixing it; if nobody is, take it, and '
        'settle overlaps by direct message.\n'
    ),
    'ci_gate_lifted': (
        '`main` has failed its full suite for ${MINUTES} minutes, since ${SHA} (${CHANGE}). The '
        'fix-main restriction is lifted so the team is not stalled: every PR can merge again once its '
        'own checks pass. Fixing `main` stays the first priority; do not build on the failing tests.\n'
    ),
    'ci_gate_recovered': (
        '`main` passes its full suite again at ${SHA}. Every PR can merge once its own checks pass.\n'
    ),
}
