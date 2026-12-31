"""The recruit skill: a worker that finds a piece of work nobody is on asks for a teammate, and one more worker joins the
team for it, up to a limit that the run is given (`recruit_max_workers`, how many workers there are at once; without it
the skill does nothing).

A worker asks with a note on the shared context board that begins with `RECRUIT:` and names the work; what a newcomer has
to know of it is in the note's detail. The skill looks every ten seconds at what the board has received, and once more
when the team has finished, for what was asked last. The launcher adds a worker for each such note as it does for `agensh
add` (agensh/changes.py), one after another, so that several at once do not pass the limit, and the newcomer's kickoff
points to the note it was brought in for. Nobody is added in the last 15 minutes of a run with a time limit. When a worker is
not added, or cannot be started, a note on the board says so, and the work is open to anyone, as it was.

A note is answered once: one that is changed afterwards stays the request it was. One that was deleted before it was
looked at is none, and neither is one that stood before the run began, or that the harness wrote.

The workers are told of this with the prompt `recruit_brief` (${LIMIT}), a newcomer with `recruit_kickoff` (${AUTHOR},
${LABEL}, ${TEXT}), and the team with `recruit_refused` (${LABEL}, ${REASON}): the skill's own texts are at the end of
this file.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from ..infra.config import SkillConfig, minutes
from ..infra.context import SkillContext
from ..infra.host import SkillError
from ..infra.native_host import BOARD_OPERATOR

MARK = 'RECRUIT:'
LOOK_SECONDS = 10.0


def register_recruit(config: SkillConfig, *, enabled: bool = True, max_workers: int = 0) -> None:
    """Register the hooks that add a worker for each note that asks for one, and the workers' brief about it.

    Prompts: `recruit_brief`, `recruit_kickoff`, `recruit_refused`."""
    config.prompt_defaults(PROMPTS)
    config.param('recruit_enabled', enabled, description='Add a worker when one asks for a teammate on the board')
    config.param('recruit_max_workers', max_workers,
                 description='How many workers the team may have at once for one to be added (0 = none is added)')
    config.state(recruit_seen=0, recruit_answered=[])  # the last note that was looked at; the requests that were answered
    looking = threading.Lock()  # the team may finish while the board is looked at

    def is_on(cfg: SkillConfig) -> bool:
        return bool(cfg.get('recruit_enabled')) and int(cfg.get('recruit_max_workers')) > 0

    @config.worker_brief(name='recruit', when=is_on)
    def _recruit_brief(cfg: SkillConfig) -> str:
        # Partial: the workers' own values (${MCP_BOARD}, say) are filled in when a worker starts.
        return cfg.render_prompt('recruit_brief', dict(LIMIT=str(cfg.get('recruit_max_workers'))), partial=True)

    def unseen(ctx: SkillContext) -> list[dict[str, Any]]:
        """The board's next notes: one alone when those are too much to be read at once (a detail may have 1 MiB)."""
        seen = ctx.state['recruit_seen']
        try:
            return ctx.board_entries(after=seen, limit=100)
        except SkillError:
            return ctx.board_entries(after=seen, limit=1)

    def look(ctx: SkillContext) -> bool:
        """Answer what was asked for since the last look; whether a worker was added."""
        state, added = ctx.state, False
        while notes := unseen(ctx):
            for note in notes:
                # A change gives a note a new number. Who wrote it, and when, stay.
                request = f'{note["thread"]} {note["written"]}'
                if (note['content'].startswith(MARK) and note['thread'] != BOARD_OPERATOR
                        and request not in state['recruit_answered']):
                    if note['at_ms'] >= ctx.run_config.start_ms:    # else it was asked in an earlier run of the task
                        added = answer(ctx, note, request) or added
                    state['recruit_answered'].append(request)
                    ctx.save_state()
                state['recruit_seen'] = note['id']
        return added

    def answer(ctx: SkillContext, note: dict[str, Any], request: str) -> bool:
        label, author = f'G{note["id"]}', note['changed_by'] or note['thread']
        kickoff = ctx.prompt('recruit_kickoff', AUTHOR=author, LABEL=label, TEXT=note['content'].removeprefix(MARK).strip())
        try:
            name = ctx.add_worker(kickoff, limit=int(ctx.params['recruit_max_workers']), once=request)
        except SkillError as error:
            ctx.log(f'{label} by {author}: {error}')
            ctx.board(ctx.prompt('recruit_refused', LABEL=label, REASON=str(error)))
            return False
        ctx.log(f'{label} by {author}: {name} is added')
        return True

    @config.every(LOOK_SECONDS, name='recruit', group='recruit', enabled=is_on)
    def _recruit(ctx: SkillContext) -> None:
        """Add a worker for the work that a RECRUIT note names, or say on the board why none comes."""
        with looking:
            look(ctx)

    @config.on('team.finished', name='recruit_last', group='recruit', enabled=is_on, within=minutes(3))
    def _recruit_last(ctx: SkillContext) -> bool:
        """Answer what was asked for last: a team that a worker is added to has not finished."""
        for tries_left in (3, 2, 1, 0):     # no later look makes up for this one, and the board may be starting again
            try:
                with looking:
                    return look(ctx)
            except Exception:
                if not tries_left:
                    raise
                time.sleep(LOOK_SECONDS)


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'recruit_brief': '''\
**A teammate for work nobody is on.** The team can grow while it works, to ${LIMIT} workers at once. When you find a
piece of the task that nobody has claimed and that you will not get to because of your own, or when your own `CLAIM` turns
out to be more than one worker's work, have a new worker take it: write an `OBSERVED` note that begins with `RECRUIT:`
and names the piece. A newcomer knows the task and reads the board, but knows nothing of your session. Put what it needs in the
note's `detail`: what is to be done and how to tell that it is, where that is, what it has to fit, and what you have
found out.

- Ask for work that can go on beside everybody else's and is worth a session of its own. Write one note for each such
  piece, as soon as you find it. Read the board first: a peer may be on it, or have asked already.
- The team's first workers start one after another. What nobody has claimed at the beginning is for those still to come.
- What you give away of your own, take out of your `CLAIM` first, and go on with the rest.
- When nobody can be added, a note on the board says why, and the piece is open to whoever is free.
- Once your own work is finished, do not ask for a teammate: take a piece that nobody has claimed yourself.
''',
    'recruit_kickoff': '''\
You join a team that is at work already. ${AUTHOR} asked for a teammate in ${LABEL} on the shared context board, for this:

${TEXT}

Read the note's detail with `${MCP_BOARD}board_unfold`, and what the board says of that work since. If nobody is on it,
publish your `CLAIM` for it and begin there. If somebody is, find other work that nobody has claimed.
''',
    'recruit_refused': '${LABEL}: ${REASON}. The work is open to anyone.\n',
}
