"""The silence watchdog: a turn that has shown no activity for too long is interrupted, and its worker is
told why.

The notice is the prompt `silence_notice`: its text is at the end of this file, unless the task has its own.
"""

from __future__ import annotations

from typing import Callable

from ..infra.config import SkillConfig, minutes
from ..infra.context import SkillContext, format_duration
from ..infra.host import SkillError


def register_silence_watchdog(
    config: SkillConfig,
    *,
    enabled: bool = True,
    check_every: float = minutes(1),
    after: float = minutes(20),
    repeat_after: float | None = minutes(5),
    notice: str | Callable[[SkillContext, float], str] = 'silence_notice',
    log_interrupt: bool = False,
) -> None:
    """Register periodic silent-turn interrupt hook. With `repeat_after=None` an account is interrupted
    again after the silence threshold itself.

    Prompt: `notice` (${SECONDS}), unless it is a function of the context and the seconds of silence."""
    config.prompt_defaults(PROMPTS)
    config.param('silence_watchdog_enabled', enabled, description='Interrupt a turn that has been silent too long and tell its worker')
    config.param('silence_check_every', check_every, description='How often to check for silent turns')
    config.param('silent_after', after, description='Seconds without activity inside a turn before it is interrupted')
    if repeat_after is not None:
        config.param('silence_repeat_after', repeat_after, description='Seconds before the same account is interrupted again')
    config.state(silence_interrupted={})  # account -> when it was last interrupted

    @config.every(
        lambda cfg: cfg.get('silence_check_every'),
        start=lambda cfg: cfg.get('silence_check_every'),
        name='silence_watchdog',
        group='silence_watchdog',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('silence_watchdog_enabled')),
    )
    def _silence_watchdog(ctx: SkillContext) -> None:
        """Interrupt any worker turn silent beyond threshold and notify it."""
        silent_after = float(ctx.params['silent_after'])
        repeat = float(ctx.params['silence_repeat_after']) if repeat_after is not None else silent_after
        interrupted: dict[str, float] = ctx.state.setdefault('silence_interrupted', {})
        for worker in ctx.workers:
            # One worker that cannot be looked at, interrupted or told is passed over: the others are still checked.
            try:
                if worker.retired or not worker.in_turn or worker.idle < silent_after:
                    continue
                last = float(interrupted.get(worker.account, -repeat))
                if ctx.now - last < repeat:
                    continue
                interrupted[worker.account] = ctx.now
                idle = worker.idle
                if log_interrupt:
                    ctx.log(f'{worker.name} silent for {format_duration(idle)} inside a turn; interrupting')
                if ctx.interrupt(worker):
                    body = notice(ctx, idle) if callable(notice) else ctx.prompt(notice, SECONDS=round(idle))
                    ctx.dm(worker, body)
            except SkillError as error:
                ctx.log(f'WARN: {worker.name} was not checked: {error}')


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'silence_notice': '''\
[system] Your turn was interrupted: it showed no activity for ${SECONDS}s. Files in your workspace are as you left them. For long-running tools (tests, large bash scripts), run them in the background with & or nohup so you stay responsive to events.
''',
}
