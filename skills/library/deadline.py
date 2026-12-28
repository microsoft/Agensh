"""The deadline skill: a landing reminder and a final one as the end of the run nears, each a message to every
worker as the user's own is (`agensh tell`): it interrupts them. With `deadline_on_board` they are pinned on the
board instead, where a worker finds them with its next call of a team tool. Each states the time that is actually
left when it is sent, and when the run ends (`tell_time`), which holds whenever it is read.

The texts are the prompts `deadline_15m` and `deadline_5m`: the skill's own are at the end of this file, and a
task may have its own. When the reminders come is the task's, as the defaults of `landing_left` and
`final_left`; a reminder with no time before the end (0), or more than the whole run, is not given. A landing
reminder given before worker sessions stop being refreshed (REFRESH_CUTOFF before the end) leaves out the
sentence that says they are not.
"""

from __future__ import annotations

import time

from ..infra.config import SkillConfig, minutes
from ..infra.context import SkillContext

# Worker sessions are not refreshed in the last this many seconds of a run (core/common/run_control.py).
REFRESH_CUTOFF = 900
NO_REFRESH = 'No worker session will be refreshed from now on.'


def register_deadline(
    config: SkillConfig,
    *,
    enabled: bool = True,
    landing_left: float = minutes(15),
    final_left: float = minutes(5),
    on_board: bool = False,
) -> None:
    """Register the landing and final deadline reminders on `config`.

    Prompts: `deadline_15m` and `deadline_5m` (${MINUTES}, ${UNTIL})."""
    config.prompt_defaults(PROMPTS)
    config.param('deadline_enabled', enabled, description='Remind the workers as the end of the run nears')
    config.param('deadline_on_board', on_board, description='Pin the reminders on the board, which interrupts nobody, instead of '
                                                            'telling every worker')
    # Durations whatever number they are given as, so that a run may set them as `20m`.
    config.param('landing_left', float(landing_left), description='Seconds before the end of the run for the landing reminder (0: none)')
    config.param('final_left', float(final_left), description='Seconds before the end of the run for the final reminder (0: none)')

    def whole_minutes(seconds: float) -> int:
        return max(1, round(seconds / 60))

    def given(param: str):
        """Whether the reminder `param` names is given at all: it has a time before the end."""
        return lambda cfg: bool(cfg.get('deadline_enabled')) and float(cfg.get(param)) > 0

    def within(ctx: SkillContext, param: str) -> bool:
        """Whether the run is longer than the reminder's time before its end (else it is not given)."""
        return ctx.end > float(ctx.params[param])

    def until(ctx: SkillContext) -> str:
        """When the run ends, as a reminder says it after the time that is left."""
        if not ctx.params.get('tell_time'):
            return ''
        return time.strftime(', until %H:%M %Z', time.localtime(time.time() + ctx.remaining))

    def remind(ctx: SkillContext, text: str, title: str) -> None:
        if ctx.params.get('deadline_on_board'):
            ctx.board(text, pinned=True, title=title)
        else:
            ctx.tell(text)

    @config.at(
        lambda cfg, end: max(0.0, end - float(cfg.get('landing_left'))),
        name='deadline_landing',
        group='deadline',
        enabled=given('landing_left'),
    )
    def _deadline_landing(ctx: SkillContext) -> None:
        """Stop starting new work and land written changes."""
        if not within(ctx, 'landing_left'):
            return
        # The notice states how long is left (${MINUTES}).
        text = ctx.prompt('deadline_15m', MINUTES=whole_minutes(ctx.remaining), UNTIL=until(ctx))
        if ctx.remaining > REFRESH_CUTOFF:
            text = text.replace(' ' + NO_REFRESH, '').replace(NO_REFRESH, '')
        remind(ctx, text, 'landing')

    @config.at(
        lambda cfg, end: max(0.0, end - float(cfg.get('final_left'))),
        name='deadline_final',
        group='deadline',
        enabled=given('final_left'),
    )
    def _deadline_final(ctx: SkillContext) -> None:
        """Finalize and verify ready work before run end."""
        if not within(ctx, 'final_left'):
            return
        remind(ctx, ctx.prompt('deadline_5m', MINUTES=whole_minutes(ctx.remaining), UNTIL=until(ctx)), 'final')


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'deadline_15m': '''\
@all **${MINUTES} minutes left${UNTIL}.** Stop dispatching new features. From here the goal is that everything already written is merged to `main` and matches the task. Land the open PRs; work that is not merged does not count. If a PR cannot be merged, say so and move on. Then re-read the task statement and check `main` against each of its requirements; fix any mismatch in a small PR and merge it. After every update to `main`, sync with it and run your local tests. No worker session will be refreshed from now on. Retiring ends your participation in this run.
''',
    'deadline_5m': '''\
@all **${MINUTES} minutes left${UNTIL}.** Merge anything that is ready right now, then stop. Confirm the code still works on `main` and post the final state.
''',
}
