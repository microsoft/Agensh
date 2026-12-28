"""The backlog sync: Gitea issues say what is to be done, the board's claims say who is doing it.

A live `CLAIM` that cites an issue as `#<number>` makes its author (the account that holds the claim's slot) an
assignee of that issue; when the claim stands no more, the assignment it made is removed. Closed issues keep their
assignees, as the record of who did the work. The sync is one-way, the board being the source of truth, and it
never removes an assignee it did not add.

What the workers are told is the prompt `backlog_sync_brief`: its text is at the end of this file, unless the
task has its own.
"""

from __future__ import annotations

import re
import time

from ..infra.config import SkillConfig
from ..infra.context import SkillContext
from ..infra.host import SkillError

ISSUE_REFERENCE = re.compile(r'(?<![\w/])#(\d+)\b')


def live_claims(entries, workers, now):
    """{issue number: {worker slot, ...}} for the CLAIM entries that stand, by the team's workers (`workers`, slots)."""
    claims = {}
    for entry in entries or []:
        if entry.get('type') != 'CLAIM' or entry.get('thread_id') not in workers:
            continue
        expires = entry.get('_expires_at')
        if expires is not None and float(expires) <= now:
            continue
        for number in ISSUE_REFERENCE.findall(str(entry.get('content', ''))):
            claims.setdefault(int(number), set()).add(entry['thread_id'])
    return claims


def assignees(wanted, current, added):
    """For one open issue: the assignees it should have (None: leave it as it is) and those the sync has added
    then. `wanted` are the accounts with a live claim of it, `current` its assignees, `added` those the sync
    added before: only those are ever removed, so an assignment someone made by hand stays."""
    current, ours = set(current), set(added) & set(current)
    new, gone = set(wanted) - current, ours - set(wanted)
    desired = (current - gone) | new
    return (sorted(desired) if desired != current else None), (ours - gone) | new


def register_backlog_sync(config: SkillConfig, *, enabled: bool = True, check_every: float = 30.0) -> None:
    """Register the hook that keeps Gitea issue assignees in step with the board's live claims, and the
    workers' brief about it.

    Prompt: `backlog_sync_brief`."""
    config.prompt_defaults(PROMPTS)
    config.param('backlog_sync_enabled', enabled, description='Sync live board CLAIM #<n> entries to Gitea issue assignees')
    config.param('backlog_sync_every', check_every, description='Seconds between syncs of claims to assignees')
    config.state(backlog_managed={})  # issue number -> the assignees the sync added

    @config.worker_brief(name='backlog_sync', when=lambda cfg: bool(cfg.get('backlog_sync_enabled')))
    def _backlog_sync_brief(cfg: SkillConfig) -> str:
        # Partial: the workers' own values (${MCP_BOARD}, say) are filled in when a worker starts.
        return cfg.render_prompt('backlog_sync_brief', partial=True)

    @config.every(
        lambda cfg: cfg.get('backlog_sync_every'),
        start=lambda cfg: cfg.get('backlog_sync_every'),
        name='backlog_sync',
        group='backlog_sync',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('backlog_sync_enabled')),
    )
    def _backlog_sync(ctx: SkillContext) -> None:
        """Sync the board's CLAIM #<n> entries that stand to Gitea issue assignees without removing manual ones."""
        try:
            entries = ctx.board_entries()
        except SkillError as error:
            # Not knowing the claims is not the same as there being none: nobody is unassigned over it.
            ctx.log(f'WARN: backlog: {error}; assignees left as they are')
            return
        # The board names a claim's slot; the issue is assigned to the account that holds it now.
        accounts = {worker.name: worker.account for worker in ctx.workers if not worker.retired}
        now_epoch = time.time()
        claims = {number: {accounts[slot] for slot in slots}
                  for number, slots in live_claims(entries, set(accounts), now_epoch).items()}
        managed: dict[str, list[str]] = ctx.state.setdefault('backlog_managed', {})
        for number in sorted(set(claims) | {int(key) for key in managed}):
            key = str(number)
            code, issue = ctx.gitea('GET', f'/issues/{number}')
            if code == 404:
                managed.pop(key, None)
                continue
            if code != 200 or not isinstance(issue, dict):
                continue  # looked at again next time, with what the sync added still known
            if issue.get('state') == 'closed':
                # A closed issue keeps its assignees, the record of who did the work.
                managed.pop(key, None)
                continue
            current = [u['login'] for u in (issue.get('assignees') or []) if isinstance(u, dict) and u.get('login')]
            desired, ours = assignees(claims.get(number, set()), current, managed.get(key, []))
            if desired is not None:
                patch_code, _ = ctx.gitea('PATCH', f'/issues/{number}', {'assignees': desired})
                if not 200 <= patch_code < 300:
                    ctx.log(f'WARN: backlog: could not assign #{number} (HTTP {patch_code})')
                    continue
                ctx.log(f'backlog: #{number} assignees {current or "none"} -> {desired or "none"}')
            if ours:
                managed[key] = sorted(ours)
            else:
                managed.pop(key, None)


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'backlog_sync_brief': (
        '**Claims and issues.** A `CLAIM` on the board that cites an issue as `#<n>` (for example '
        '`CLAIM #7: add the --json flag`) assigns that issue to you while the claim lives, so peers can see '
        'who is on it. When you claim something else or retire, the assignment goes too: name every issue you are on in '
        'one claim.\n'
    ),
}
