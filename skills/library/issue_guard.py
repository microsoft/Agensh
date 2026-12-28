"""The issue guard: the team's goal is an issue, and closing it ends the run, when the right person closes it.

As the run starts the skill opens the issue, `Goal: ...` with the user's request in it, so that what is said about
the goal has a place of its own in the repository. A run that goes on with a task closes the goal that an earlier run
left open: there is one open goal at a time. A worker closes it when all of it is done. With a human owner
(the parameter `human`: an account of the task's Gitea, the user's own is `agensh-admin`) only the owner ends the
run: a goal that someone else closed is reopened. With `fixed_length` no close ends a run without an owner, which
goes on to its time limit, and the issue is reopened. Who closed it is read from the issue's timeline, every page of it.

What the workers are told is the prompt `issue_guard_brief` (${CLOSING}), one of `issue_guard_brief_team`,
`issue_guard_brief_owner` and `issue_guard_brief_fixed` in it; the notes on a reopened issue are `issue_guard_owner`
(${OWNER}) and `issue_guard_fixed`, the one on an earlier run's goal `issue_guard_continued`. The skill's own texts are at
the end of this file, and a task may have its own.
"""

from __future__ import annotations

from ..infra.config import SkillConfig
from ..infra.context import SkillContext, clip
from ..infra.host import SkillError

TITLE = 'Goal: '


def register_issue_guard(
    config: SkillConfig,
    *,
    enabled: bool = True,
    check_every: float = 30.0,
    fixed_length: bool = False,
) -> None:
    """Register the hook that opens the goal's issue, reopens it when the wrong person closed it, and else ends
    the run, and the workers' brief about it. The owner is the run's parameter `human`.

    Prompts: `issue_guard_brief` and its three parts, `issue_guard_owner`, `issue_guard_fixed`, `issue_guard_continued`."""
    config.prompt_defaults(PROMPTS)
    config.param('issue_guard_enabled', enabled, description="Keep the goal as an issue: closing it ends the run")
    config.param('issue_guard_every', check_every, description="Seconds between checks of the goal's issue")
    config.param('human', '', description='The human owner (empty = fully autonomous)')
    config.param('fixed_length', fixed_length, description='Without an owner, reopen the goal rather than end the run early')
    config.state(goal_issue=None, goal_closed=False)  # the number of the goal's issue, and whether it was rightly closed

    @config.worker_brief(name='issue_guard', when=lambda cfg: bool(cfg.get('issue_guard_enabled')))
    def _issue_guard_brief(cfg: SkillConfig) -> str:
        human = str(cfg.get('human') or '').strip()
        kind = 'owner' if human else 'fixed' if cfg.get('fixed_length') else 'team'
        closing = cfg.render_prompt(f'issue_guard_brief_{kind}', dict(OWNER=human), partial=True)
        goal = 'issue #1' if cfg.resolve_setup().get('task_issue') else 'the one titled `Goal: ...`'
        return cfg.render_prompt('issue_guard_brief', dict(GOAL=goal, CLOSING=closing.rstrip('\n')), partial=True)

    def close_earlier(ctx: SkillContext, but: int | None = None) -> None:
        """Close the goals that earlier runs of the task left open: the skill's own issues, not a worker's of such a title,
        `but` the one that is this run's."""
        code, me = ctx.gitea('GET', '/user')
        issues = ctx.gitea_list(f'/issues?state=open&type=issues&created_by={me["login"]}') if code == 200 else None
        if issues is None:
            raise SkillError('the goals of earlier runs could not be looked for; trying again at the next check')
        for number in [issue['number'] for issue in issues if str(issue.get('title')).startswith(TITLE) and issue['number'] != but]:
            ctx.gitea('POST', f'/issues/{number}/comments', {'body': ctx.prompt('issue_guard_continued').rstrip('\n')})
            code, _ = ctx.gitea('PATCH', f'/issues/{number}', {'state': 'closed'})
            if not 200 <= code < 300:
                raise SkillError(f'the earlier goal, issue #{number}, was not closed (HTTP {code}); trying again at the next check')
            ctx.log(f'issue #{number}, the goal of an earlier run, is closed')

    def open_goal(ctx: SkillContext) -> None:
        if config.resolve_setup().get('task_issue'):
            number = 1      # the launcher has opened it (`task_issue`)
            close_earlier(ctx, but=number)
        else:
            close_earlier(ctx)
            request = ctx.request
            first = next((line.strip(' #*') for line in request.splitlines() if line.strip(' #*')), ctx.run_config.task)
            code, issue = ctx.gitea('POST', '/issues', dict(title=TITLE + clip(first, 100), body=request))
            if code != 201 or not isinstance(issue, dict):
                raise SkillError(f"the goal's issue was not opened (HTTP {code}); trying again at the next check")
            number = issue['number']
        ctx.state['goal_issue'] = number
        ctx.save_state()
        ctx.log(f'the goal is issue #{number}')

    def closer(ctx: SkillContext, number: int) -> str | None:
        """Who closed the issue last ('' when its timeline has no close), or None when the timeline could not
        be read. It comes a page at a time, oldest first, and grows with every comment and every PR that
        mentions the goal, so the close is seldom on the first page."""
        timeline = ctx.gitea_list(f'/issues/{number}/timeline', pages=200)
        if timeline is None:
            return None
        closes = [event for event in timeline if isinstance(event, dict) and event.get('type') == 'close']
        return str((closes[-1].get('user') or {}).get('login') or '') if closes else ''

    def reopen(ctx: SkillContext, number: int, note: str) -> None:
        code, _ = ctx.gitea('PATCH', f'/issues/{number}', {'state': 'open'})
        if not 200 <= code < 300:
            raise SkillError(f'issue #{number} was not reopened (HTTP {code}); trying again at the next check')
        ctx.gitea('POST', f'/issues/{number}/comments', {'body': note})
        ctx.chat(f'Issue #{number}: {note}')

    @config.every(
        lambda cfg: cfg.get('issue_guard_every'),
        name='issue_guard',
        group='issue_guard',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('issue_guard_enabled')),
    )
    def _issue_guard(ctx: SkillContext) -> None:
        """Open the goal's issue; enforce the owner-only or fixed-length rule, or end the run when it was rightly closed."""
        number = ctx.state.get('goal_issue')
        if ctx.state.get('goal_closed'):
            return
        if number is None:
            open_goal(ctx)
            return
        code, record = ctx.gitea('GET', f'/issues/{number}')
        if code != 200 or not isinstance(record, dict) or record.get('state') != 'closed':
            return
        who = closer(ctx, number)
        if who is None:
            ctx.log(f'issue #{number} is closed, but its timeline could not be read; looking again at the next check')
            return
        human = str(ctx.params.get('human') or '').strip()
        if human and who.lower() != human.lower():      # (as Gitea takes a name)
            ctx.log(f'issue #{number} closed by {who or "unknown"}, not {human}; reopening')
            reopen(ctx, number, ctx.prompt('issue_guard_owner', OWNER=human).rstrip('\n'))
            return
        if bool(ctx.params.get('fixed_length')) and not human:
            ctx.log(f'issue #{number} closed by {who or "unknown"} in a run of a fixed length; reopening')
            reopen(ctx, number, ctx.prompt('issue_guard_fixed').rstrip('\n'))
            return
        ctx.log(f'issue #{number} closed by {who or "unknown"}; ending the run')
        ctx.request_stop(mode='finalize', reason=f'{who or "somebody"} closed the goal, issue #{number}', finished=True)
        ctx.state['goal_closed'] = True


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'issue_guard_brief': (
        '**The goal.** The request is also an issue of the repository, ${GOAL}: keep what concerns '
        'the goal as a whole there. ${CLOSING}\n'
    ),
    'issue_guard_brief_team': (
        'Closing it ends the run for everybody: close it only when all that it asks for is done, merged and checked, and '
        'nobody is still at work.\n'
    ),
    'issue_guard_brief_owner': (
        'Only @${OWNER}, who owns the goal, closes it, which ends the run: when you find that all of it is done, say so '
        'in a comment on it.\n'
    ),
    'issue_guard_brief_fixed': 'Leave it open: this run has a fixed length, and there is more to improve until it ends.\n',
    'issue_guard_continued': 'Closed: the task goes on with another request, which has a goal of its own.\n',
    'issue_guard_owner': 'Reopened: only @${OWNER}, who owns the goal, ends the run by closing this issue.\n',
    'issue_guard_fixed': (
        'Reopened: this run has a fixed length and does not end when this issue is closed. '
        'Keep improving toward the goal until the run ends.\n'
    ),
}
