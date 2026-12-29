"""The token budget: the team's model tokens are counted against a limit. At `token_warn_fraction` of it every
worker is told to wrap up; when it is spent, the skill asks the launcher to end the run (`stop`: with
`finalize` the run ends as done, with its result, as one that reached its time limit does; with `pause` it
ends as stopped).

The tokens are those a model proxy counted for the team (its usage ledger: every input token, cached ones
included, and every output token), the final evaluation's left out. Only a run whose model calls pass such a
proxy has them: a benchmark's, whose workers reach the model through core/proxy/model_proxy.py. In a run whose
workers use the user's own harness directly there is no ledger, and the skill does nothing. The limit is
`max_model_tokens`, else the proxy's own (at which it refuses model requests). The warning is the prompt
`budget_warning` (${PERCENT}, ${USED}, ${LIMIT}): the skill's own text is at the end of this file, and a task
may have its own.
"""

from __future__ import annotations

from ..infra.config import SkillConfig
from ..infra.context import SkillContext
from ..infra.token_usage import total_tokens


def register_token_budget(
    config: SkillConfig,
    *,
    enabled: bool = True,
    check_every: float = 30.0,
    limit: int = 0,
    warn_fraction: float = 0.9,
    stop: str = 'pause',
) -> None:
    """Register the hook that warns the workers near the token limit and asks for a stop (`stop`: `pause` or
    `finalize`) at it. Without a limit of its own (0) it takes the proxy's; with neither it does nothing.

    Prompt: `budget_warning`."""
    config.prompt_defaults(PROMPTS)
    config.param('token_budget_enabled', enabled, description='Warn the workers near the token budget and stop the run when it is spent')
    config.param('token_budget_every', check_every, description='Seconds between token-budget checks')
    config.param('max_model_tokens', limit, description="Total input+output token cap before the run stops (0 = the model proxy's)")
    config.param('token_warn_fraction', warn_fraction, description='Fraction of max_model_tokens at which to warn the workers')
    if stop not in ('pause', 'finalize'):
        raise ValueError(f'token budget stop must be pause or finalize, not {stop!r}')
    config.state(token_warned=False, token_proxy_limit=None)

    @config.every(
        lambda cfg: cfg.get('token_budget_every'),
        start=lambda cfg: cfg.get('token_budget_every'),
        name='token_budget',
        group='token_budget',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('token_budget_enabled')),
    )
    def _token_budget(ctx: SkillContext) -> None:
        """Warn workers at `token_warn_fraction` of the limit; request a clean stop once it is spent."""
        own = int(ctx.params['max_model_tokens'] or 0)
        # The proxy keeps the limit it started with: once it is known to have none, it is not asked again.
        if own <= 0 and ctx.state.get('token_proxy_limit') == 0:
            return
        usage = ctx.usage()
        used = total_tokens(usage)
        if used is None:
            return
        cap = own
        if cap <= 0:
            proxy_limit = usage.get('limit')
            if not isinstance(proxy_limit, int) or isinstance(proxy_limit, bool):
                return
            ctx.state['token_proxy_limit'] = proxy_limit
            ctx.save_state()
            cap = proxy_limit
        if cap <= 0:
            return
        if used >= cap:
            ctx.log(f'token budget spent: {used} of {cap}; requesting {stop}')
            ctx.request_stop(mode=stop, reason=f'its token budget is spent ({used} of {cap} tokens)')
            return
        if not ctx.state.get('token_warned') and used >= float(ctx.params['token_warn_fraction']) * cap:
            ctx.state['token_warned'] = True
            ctx.save_state()
            percent = str(100 * used // cap)
            ctx.log(f'token budget at {percent}% ({used} of {cap}); warning every worker')
            ctx.dm_all(ctx.prompt('budget_warning', PERCENT=percent, USED=str(used), LIMIT=str(cap)))


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'budget_warning': (
        'The team has used ${PERCENT}% of its model token budget (${USED} of ${LIMIT} tokens). Wrap '
        'up: finish and merge the work you are on, push anything worth keeping to a branch, and record '
        'open threads as issues or board entries. Do not start new large pieces: when the budget is '
        'spent, the run stops.\n'
    ),
}
