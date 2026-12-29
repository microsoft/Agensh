"""Read the team's token use from a sample of the model proxy's usage ledger (core/proxy/usage_meter.py),
in a run whose model calls pass one."""

from __future__ import annotations

import math
from typing import Any

# The label the model proxy gives the final evaluation's calls, which its token budget leaves out
# (core/proxy/usage_meter.py).
FINAL_EVALUATION = 'final-evaluation'


def _token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        return None
    return int(value)


def total_tokens(payload: Any) -> int | None:
    """The team's input and output tokens in a proxy usage sample, as the proxy's own budget counts
    them: without the final evaluation's."""
    if not isinstance(payload, dict):
        return None
    agents = payload.get('agents')
    if isinstance(agents, dict):
        if any(not isinstance(agent, dict) for agent in agents.values()):
            return None
        total = 0
        for name, agent in agents.items():
            if name == FINAL_EVALUATION:
                continue
            inp = _token_count(agent.get('input_tokens', 0))
            out = _token_count(agent.get('output_tokens', 0))
            if inp is None or out is None:
                return None
            total += inp + out
        return total
    return None
