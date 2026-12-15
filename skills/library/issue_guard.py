"""The issue guard: issue #1 is the task's record, and closing it ends the run, when the right person closes it.

With a human owner (the parameter `human`), only the owner ends the run: an issue #1 that someone else closed
is reopened. In a fixed-length run without an owner, no close ends the run, and the issue is reopened.
Otherwise closing it asks the task's runner to finalize the run (a runner that does not act on stop requests
keeps going). Who closed it is read from the issue's timeline, every page of it.

The notes on a reopened issue are the prompts `issue_guard_owner` (${OWNER}) and `issue_guard_fixed`: the
skill's own texts are at the end of this file, and a task may have its own.
"""

from __future__ import annotations

from ..infra.config import SkillConfig
from ..infra.context import SkillContext


def register_issue_guard(
    config: SkillConfig,
    *,
    enabled: bool = True,
    check_every: float = 60.0,
    fixed_length: bool = False,
) -> None:
    """Register the hook that reopens an issue #1 closed by the wrong person, or finalizes the run. The owner is
    the run's parameter `human`.

    Prompts: `issue_guard_owner`, `issue_guard_fixed`."""
    config.prompt_defaults(PROMPTS)
    config.param('issue_guard_enabled', enabled, description='Guard issue #1: reopen a close that does not end the run, else finalize')
    config.param('issue_guard_every', check_every, description='Seconds between checks of issue #1')
    config.param('human', '', description='The human owner (empty = fully autonomous)')
    config.param('fixed_length', fixed_length, description='Without an owner, reopen issue #1 rather than end the run early')

    def closer(ctx: SkillContext) -> str | None:
        """Who closed issue #1 last ('' when its timeline has no close), or None when the timeline could not
        be read. It comes a page at a time, oldest first, and grows with every comment and every PR that
        mentions the goal, so the close is seldom on the first page."""
        timeline = ctx.gitea_list('/issues/1/timeline', pages=200)
        if timeline is None:
            return None
        closes = [event for event in timeline if isinstance(event, dict) and event.get('type') == 'close']
        return str((closes[-1].get('user') or {}).get('login') or '') if closes else ''

    def reopen(ctx: SkillContext, note: str) -> None:
        ctx.gitea('PATCH', '/issues/1', {'state': 'open'})
        ctx.gitea('POST', '/issues/1/comments', {'body': note})
        ctx.chat(note)

    @config.every(
        lambda cfg: cfg.get('issue_guard_every'),
        start=lambda cfg: cfg.get('issue_guard_every'),
        name='issue_guard',
        group='issue_guard',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('issue_guard_enabled')),
    )
    def _issue_guard(ctx: SkillContext) -> None:
        """Guard issue #1: enforce the owner-only or fixed-length rule, or finalize when it was rightly closed."""
        code, record = ctx.gitea('GET', '/issues/1')
        if code != 200 or not isinstance(record, dict) or record.get('state') != 'closed':
            return
        who = closer(ctx)
        if who is None:
            ctx.log('issue #1 is closed, but its timeline could not be read; looking again at the next check')
            return
        human = str(ctx.params.get('human') or '').strip()
        if human and who != human:
            ctx.log(f'issue #1 closed by {who or "unknown"}, not {human}; reopening')
            reopen(ctx, ctx.prompt('issue_guard_owner', OWNER=human).rstrip('\n'))
            return
        if bool(ctx.params.get('fixed_length')) and not human:
            ctx.log(f'issue #1 closed by {who or "unknown"} in fixed-length run; reopening')
            reopen(ctx, ctx.prompt('issue_guard_fixed').rstrip('\n'))
            return
        ctx.log(f'issue #1 closed by {who or "unknown"}; requesting finalize')
        ctx.request_stop(mode='finalize', reason='issue_closed')


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'issue_guard_owner': 'Reopened: only @${OWNER}, the product owner, ends the run by closing this issue.\n',
    'issue_guard_fixed': (
        'Reopened: this run has a fixed length and does not end when this issue is closed. '
        'Keep improving toward the goal until the run ends.\n'
    ),
}
