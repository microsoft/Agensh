"""The progress digest: a periodic summary in the task channel, which mentions the run's human owner when it
has one (the parameter `human`): the PRs merged since the last digest (the run's first: since the run began),
the open issues and PRs, the board's new entries, the model tokens used, and any lines the task adds (its CI's
verdict on main, say). Each digest is also kept in the run's skills directory (`digests/`).

The message is the prompt `progress_digest` (${MENTION}, ${OWNER}, ${TIME}, ${LINES}): the skill's own text is
at the end of this file, and a task may have its own. ${MENTION} is `@<owner> `, or nothing for a run without
an owner.
"""

from __future__ import annotations

import datetime
import time
from typing import Any, Callable

from ..infra.config import SkillConfig, hours
from ..infra.context import SkillContext
from ..infra.host import SkillError
from ..infra.token_usage import total_tokens


# Open issues or PRs counted at most, 50 a page.
COUNT_PAGES = 20


def register_progress_digest(
    config: SkillConfig,
    *,
    enabled: bool = True,
    every: float = hours(1),
    lines: Callable[[SkillContext], list[str]] | None = None,
) -> None:
    """Register the periodic digest, which mentions the human owner when the run has one (its parameter
    `human`). `lines` gives the task's own lines of a digest.

    Prompt: `progress_digest`."""
    config.prompt_defaults(PROMPTS)
    config.param('progress_digest_enabled', enabled, description='Post periodic progress digests in the task channel')
    config.param('progress_digest_every', every, description='Seconds between progress digests (0 disables)')
    config.param('human', '', description='The human owner (empty = fully autonomous)')
    config.state(progress_digest_since=0.0)

    def count(ctx: SkillContext, path: str) -> str:
        listed = ctx.gitea_list(path, pages=COUNT_PAGES, partial=True)
        if listed is None:
            return 'unknown'
        return f'{len(listed)}+' if len(listed) >= COUNT_PAGES * 50 else str(len(listed))

    def digest_lines(ctx: SkillContext, since_ts: float) -> list[str]:
        def after(stamp: Any) -> bool:
            try:
                return datetime.datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp() > since_ts
            except ValueError:
                return False

        closed = ctx.gitea_list('/pulls?state=closed&sort=recentupdate', pages=2, partial=True)
        if closed is None:
            out = ['- Merged since the last digest: not available (Gitea did not answer)']
        else:
            merged = [p for p in closed if isinstance(p, dict) and p.get('merged') and after(p.get('merged_at'))]
            out = [f'- Merged since the last digest: {len(merged)} PR(s)' + ''.join(
                f'\n  - #{p["number"]} {p["title"]} ({(p.get("user") or {}).get("login", "?")})' for p in merged[:15])]
        out.append(f'- Open: {count(ctx, "/issues?state=open&type=issues")} issue(s), '
                   f'{count(ctx, "/pulls?state=open")} PR(s)')
        if lines is not None:
            out.extend(lines(ctx))
        try:
            entries = ctx.board_entries()
        except SkillError as error:
            out.append(f'- Board: not available ({error})')
        else:
            recent = [e for e in entries if float(e.get('ts') or (e.get('at_ms', 0) / 1000.0)) > since_ts]
            counts = {kind: sum(1 for e in recent if e.get('type') == kind) for kind in ('UPDATE_SUMMARY', 'FAIL', 'FACT')}
            out.append('- Board: ' + ', '.join(f'{n} {kind}' for kind, n in counts.items()))
        used = total_tokens(ctx.usage())
        # The token budget's limit, when the run has one (the token_budget skill's max_model_tokens).
        cap = int(ctx.params.get('max_model_tokens') or 0)
        if used is not None:
            out.append(f'- Model tokens used: {used}' + (f' of {cap} ({100 * used // cap}%)' if cap else ''))
        return out

    @config.every(
        lambda cfg: cfg.get('progress_digest_every'),
        start=lambda cfg: cfg.get('progress_digest_every'),
        name='progress_digest',
        group='progress_digest',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('progress_digest_enabled')) and float(cfg.get('progress_digest_every') or 0) > 0,
    )
    def _progress_digest(ctx: SkillContext) -> None:
        """Post a progress digest to the task channel, mentioning the human owner if there is one, and keep a copy."""
        human = str(ctx.params.get('human') or '').strip()
        # A run's first digest begins at the run's start: what the task's earlier runs merged and noted is
        # not new.
        since_ts = float(ctx.state.get('progress_digest_since') or ctx.run_config.start_ms / 1000.0)
        text = ctx.prompt('progress_digest', MENTION=f'@{human} ' if human else '', OWNER=human,
                          TIME=time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()),
                          LINES='\n'.join(digest_lines(ctx, since_ts))).rstrip('\n')
        ctx.state['progress_digest_since'] = time.time()
        ctx.save_state()
        try:
            directory = ctx.run_config.directory / 'digests'
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f'digest-{time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())}.md').write_text(text + '\n', encoding='utf-8')
        except OSError:
            pass
        ctx.chat(text)


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'progress_digest': '${MENTION}**Progress digest** (${TIME})\n${LINES}\n',
}
