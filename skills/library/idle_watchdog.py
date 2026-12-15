"""The idle watchdog: a worker that has been idle, with no event waiting for it, is nudged to take up
work again.

The nudge is the prompt `idle` (or another the task names, or chooses from the context): the skill's own
text is at the end of this file, and a task may have its own.
"""

from __future__ import annotations

from typing import Callable

from ..infra.config import SkillConfig, minutes
from ..infra.context import SkillContext, format_duration
from ..infra.host import SkillError


def register_idle_watchdog(
    config: SkillConfig,
    *,
    enabled: bool = True,
    check_every: float = minutes(1),
    after: float = minutes(10),
    repeat_after: float | None = minutes(10),
    prompt_name: str | Callable[[SkillContext], str] = 'idle',
    dm_kind: str = 'message',
    dm_prompt: bool = False,
    log_pending: bool = True,
) -> None:
    """Register periodic idle-worker nudge hook. With `repeat_after=None` a worker is nudged again after the
    idle threshold itself. `prompt_name` may choose the prompt from the context; a nudge is a direct message of
    `dm_kind`, which with `dm_prompt` is the worker's next prompt; without `log_pending` a worker with events
    waiting is passed over silently.

    Prompt: `prompt_name`."""
    config.prompt_defaults(PROMPTS)
    config.param('idle_watchdog_enabled', enabled, description='Nudge idle workers that have no pending events')
    config.param('idle_check_every', check_every, description='How often to check for idle workers')
    config.param('idle_after', after, description='Seconds idle before a worker is nudged')
    if repeat_after is not None:
        config.param('idle_repeat_after', repeat_after, description='Seconds before the same worker account is nudged again')
    config.state(idle_nudged={})  # account -> when it was last nudged

    @config.every(
        lambda cfg: cfg.get('idle_check_every'),
        start=lambda cfg: cfg.get('idle_check_every'),
        name='idle_watchdog',
        group='idle_watchdog',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('idle_watchdog_enabled')),
    )
    def _idle_watchdog(ctx: SkillContext) -> None:
        """Nudge idle workers that have no pending events."""
        idle_after = float(ctx.params['idle_after'])
        repeat = float(ctx.params['idle_repeat_after']) if repeat_after is not None else idle_after
        nudged: dict[str, float] = ctx.state.setdefault('idle_nudged', {})
        chosen_prompt = prompt_name(ctx) if callable(prompt_name) else prompt_name
        for worker in ctx.workers:
            # One worker that cannot be looked at or told is passed over: the others are still checked.
            try:
                if worker.retired or worker.in_turn or worker.idle < idle_after:
                    continue
                if not log_pending and worker.pending > 0:
                    continue
                last = float(nudged.get(worker.account, -repeat))
                if ctx.now - last < repeat:
                    continue
                nudged[worker.account] = ctx.now
                if worker.pending > 0:
                    ctx.log(
                        f'{worker.name} has been idle for {format_duration(worker.idle)} '
                        f'with {worker.pending} event(s) waiting'
                    )
                    continue
                ctx.dm(worker, ctx.prompt(chosen_prompt), kind=dm_kind, prompt=dm_prompt)
            except SkillError as error:
                ctx.log(f'WARN: {worker.name} was not checked: {error}')


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'idle': '''\
There is always new work — do not be bounded by the previous CLAIMs' scope: re-read the task statement, check the team's `main` against each of its requirements with the repository's tests, and close the gap.
''',
}
