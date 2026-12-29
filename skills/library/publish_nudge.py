"""The publish nudge: a worker whose normal turn ended without a note on the board is asked, once, whether
it has something to publish.

The question is the prompt `publish_nudge`: its text is at the end of this file, unless the task has its own.
"""

from __future__ import annotations

from ..infra.config import SkillConfig
from ..infra.context import SkillContext


def register_publish_nudge(config: SkillConfig, *, enabled: bool = True) -> None:
    """Register session/turn hooks that DM a worker once after a silent normal turn.

    Prompt: `publish_nudge` (${BOARD})."""
    config.prompt_defaults(PROMPTS)
    config.param('publish_nudge_enabled', enabled, description='Ask a worker once when a turn ends without a board note')
    # account -> the newest board note seen, and whether the last turn was the nudge's own
    config.state('publish_last_note', {})
    config.state('publish_asked', {})

    @config.on(
        'session.begin',
        name='publish_nudge_session',
        group='publish_nudge',
        enabled=lambda cfg: bool(cfg.get('publish_nudge_enabled')),
    )
    def _publish_nudge_session(ctx: SkillContext) -> None:
        """Initialize board note baseline for a fresh worker generation."""
        worker = ctx.agent
        if worker is None:
            return
        account = ctx.event.get('account') or worker.account
        ctx.state['publish_last_note'][account] = ctx.board_newest(worker)
        ctx.state['publish_asked'][account] = False

    @config.on(
        'turn.begin',
        name='publish_nudge_mark',
        group='publish_nudge',
        enabled=lambda cfg: bool(cfg.get('publish_nudge_enabled')),
    )
    def _publish_nudge_mark(ctx: SkillContext) -> None:
        """Record the worker's newest board note when a turn begins."""
        worker = ctx.agent
        if worker is None:
            return
        account = ctx.event.get('account') or worker.account
        ctx.state['publish_last_note'][account] = ctx.board_newest(worker)

    @config.on(
        'turn.end',
        name='publish_nudge',
        group='publish_nudge',
        enabled=lambda cfg: bool(cfg.get('publish_nudge_enabled')),
    )
    def _publish_nudge(ctx: SkillContext) -> None:
        """Prompt a worker once if a completed turn ended without writing to the board."""
        worker = ctx.agent
        if worker is None:
            return
        # Only nudge on normal turn completions, never on interrupted/error/cancelled turns.
        stop = ctx.event.get('stop')
        if stop not in (None, 'end_turn'):
            return
        account = ctx.event.get('account') or worker.account
        asked = ctx.state['publish_asked']
        last_note = ctx.state['publish_last_note']
        newest = ctx.board_newest(worker)
        if asked.get(account, False):
            asked[account] = False
            last_note[account] = newest
            return
        if worker.in_turn or worker.pending > 0:
            return
        before = last_note.get(account, 0)
        last_note[account] = newest
        if newest > before:
            return
        asked[account] = True
        ctx.dm(worker, ctx.prompt('publish_nudge', BOARD=ctx.board_id) + '\n', prompt=True)


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'publish_nudge': '''\
==== SHARED CONTEXT: ANYTHING TO PUBLISH? ====
This turn produced no board entry. If you established something your peers can build on, publish it now; if you are still mid-task, refresh your `CLAIM` so peers can see the work is live.

`${MCP_BOARD}board_write` on board `${BOARD}`:
  FACT <objective discovery, <=100 chars>
  OBSERVED <what you ran and what it printed, <=100 chars>
  FAIL <hypothesis you falsified, so peers skip it, <=100 chars>
  CLAIM <what you are working on right now, <=100 chars>
  UPDATE_SUMMARY files=<paths> | idea=<one line> | evidence=<what verified it>
  SUGGESTION change=<a suggested improvement in an area owned by others> | evidence=<what shows it is needed> (<=300 chars)

Do NOT publish a placeholder. FACT, OBSERVED and FAIL carry only evidence — let peers draw their own conclusions.
==== END ====
''',
}
