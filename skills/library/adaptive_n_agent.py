"""The adaptive team size: a worker that claims work another worker already claimed is stopped, and nobody takes
its place, so the team shrinks to the work there is.

The skill keeps a record of the accepted claims: each worker's CLAIM on the board that it let stand. A new CLAIM
is compared, by a one-shot checker agent, with the accepted claims of the other workers (a worker's own earlier
claims are not shown: renewing a claim is not repeating one), and the checker gives a verdict: `none`,
`marginal`, `large` or `complete` overlap. On `large` or `complete` the claimer is terminated, unless it had a claim
accepted before the one its new claim repeats (then the new one renews its own work, which the other claim came
to share, and is recorded): its session ends at
once, with a RETIRE on the board, and its account is retired without a replacement, so the slot stays closed for
the rest of the run, unlike a worker's own retirement, which brings a replacement. Its claim is not recorded.
Every other claim is recorded, and an accepted claim keeps counting when its author leaves: finished work is
not to be done again.

A claim is attributed to the account that held the slot when it was posted. It is not checked when that account
has left the slot since, when its author has posted a newer CLAIM by the time it is checked, or when the team is
down to `adaptive_n_agent_min_workers` live workers; nobody is terminated then either. A verdict that names no
claim that was shown, or none at all, changes nothing. The checker works in the environment
`adaptive_n_agent` (a plain agent container, which a task may replace with its own of that name).

The checker's prompt is `adaptive_n_agent_check` (${CLAIM}, ${AUTHOR}, ${TEXT}, ${CLAIMS}) and the RETIRE
`adaptive_n_agent_retire` (${ACCOUNT}, ${CLAIM}, ${OVERLAPS}, ${VERDICT}): the skill's own texts are at the end
of this file, and a task may have its own.
"""

from __future__ import annotations

import re
from typing import Any

from ..infra.config import SkillConfig, minutes
from ..infra.context import AgentHandle, SkillContext
from ..infra.host import OUTPUT, EnvSpec, SkillError

ENV = 'adaptive_n_agent'
TERMINATE_ON = ('large', 'complete')
# The label is on the verdict's own line: one on the next line belongs to whatever follows.
VERDICT_RE = re.compile(r'^\W*VERDICT\W*(none|marginal|large|complete)\b[^\w\n]*(G\d+)?', re.I | re.M)
# The newest accepted claims kept and shown to the checker, and the newest checks kept for inspection.
RECORDED = 200
HISTORY = 50


def label_number(entry: dict[str, Any]) -> int:
    """The board's number of an entry (G<n>), or 0 when it has none."""
    label = str(entry.get('_label') or entry.get('label') or '')
    return int(label[1:]) if re.fullmatch(r'G\d+', label) else int(entry.get('id') or 0)


def read_verdict(text: str) -> tuple[str, str | None] | None:
    """The checker's last `VERDICT: <verdict> <label>` line, or None when its reply has none."""
    found = VERDICT_RE.findall(text or '')
    if not found:
        return None
    verdict, label = found[-1]
    return verdict.lower(), (label.upper() or None)


def register_adaptive_n_agent(
    config: SkillConfig,
    *,
    enabled: bool = True,
    min_workers: int = 1,
    checker_timeout: float = minutes(5),
) -> None:
    """Register the hook that checks every worker's CLAIM with a one-shot agent against the accepted claims of
    the others, and terminates, without a replacement, a worker whose claim largely or completely repeats one.

    Prompts: `adaptive_n_agent_check`, `adaptive_n_agent_retire`."""
    config.prompt_defaults(PROMPTS)
    config.param('adaptive_n_agent_enabled', enabled, description='Check every CLAIM with a one-shot agent, and '
                 'terminate without a replacement a worker whose claim largely repeats an accepted one')
    config.param('adaptive_n_agent_min_workers', min_workers, description='Live workers below which nobody is terminated')
    config.param('adaptive_n_agent_timeout', checker_timeout, description='Seconds the checker may take for one CLAIM')
    # The accepted claims ({label, worker, account, text}), and the newest checks with what came of them.
    config.state(adaptive_n_agent_claims=[], adaptive_n_agent_history=[])
    if ENV not in config.envs:
        @config.env(ENV)
        def _checker_env(host) -> EnvSpec:
            """Where the checker works: a plain agent container (it answers from its prompt alone)."""
            if hasattr(host, 'agentic_env'):
                return host.agentic_env(ENV, workdir=OUTPUT)
            return EnvSpec(ENV, agent=True, network='model', workdir=OUTPUT)

    def blocked(ctx: SkillContext, claimer: AgentHandle, account: str, number: int) -> tuple[str, bool] | None:
        """Why the claim is not to be judged or acted on, and whether it is still to be recorded; None if it is."""
        if claimer.retired or claimer.account != account:
            return 'its author has left the slot', False
        newer = [label_number(entry) for entry in ctx.board_entries() if entry.get('type') == 'CLAIM'
                 and entry.get('thread_id') == claimer.name and label_number(entry) > number]
        if newer:
            return f'its author has claimed G{max(newer)} since', False
        live = [worker for worker in ctx.workers if not worker.retired]
        if len(live) <= int(ctx.params['adaptive_n_agent_min_workers']):
            return f'the team is down to {len(live)} live worker(s)', True
        return None

    @config.on(
        'board.entry',
        when=lambda ctx: ctx.event.get('type') == 'CLAIM' and ctx.agent is not None,
        name='adaptive_n_agent',
        group='adaptive_n_agent',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('adaptive_n_agent_enabled')),
    )
    def _adaptive_n_agent(ctx: SkillContext) -> None:
        """Check a worker's new CLAIM against the accepted claims of the others; terminate it on a large overlap."""
        event, claimer = ctx.event, ctx.agent
        number = label_number(event)
        claim, text = f'G{number}', str(event.get('text') or '')
        # The account that posted it: the slot's account when it was posted, which a check queued behind
        # others may find replaced.
        at = event.get('at')
        account = claimer.account_at(float(at) if isinstance(at, (int, float)) else ctx.now)
        accepted: list[dict[str, Any]] = ctx.state.setdefault('adaptive_n_agent_claims', [])
        shown = [entry for entry in accepted if entry['worker'] != claimer.name]
        verdict, keep, outcome = None, True, 'recorded'
        try:
            reason = blocked(ctx, claimer, account, number)
            if reason is not None:
                outcome, keep = f'not judged: {reason[0]}', reason[1]
            elif not shown:
                outcome = 'recorded: no other claim to compare it with'
            else:
                live = {worker.name: worker.account for worker in ctx.workers if not worker.retired}
                lines = '\n'.join(f'- {entry["label"]} by {entry["worker"]}'
                                  + ('' if live.get(entry['worker']) == entry['account'] else ' (left)')
                                  + f': {entry["text"]}' for entry in shown)
                result = ctx.run_agent(ctx.prompt('adaptive_n_agent_check', CLAIM=claim, AUTHOR=claimer.name,
                                                  TEXT=text, CLAIMS=lines),
                                       env=ENV, timeout=float(ctx.params['adaptive_n_agent_timeout']),
                                       label=f'check-{claim}')
                verdict = read_verdict(result.text) if result.ok else None
                if verdict is None:
                    outcome = 'recorded: the checker gave no verdict'
                elif verdict[0] in TERMINATE_ON:
                    own = [int(entry['label'][1:]) for entry in accepted
                           if entry['worker'] == claimer.name and entry['account'] == account]
                    if verdict[1] not in {entry['label'] for entry in shown}:
                        outcome = f'recorded: {verdict[1] or "no claim"} was not among the claims shown'
                    elif own and min(own) < int(verdict[1][1:]):
                        # Its author claimed before the claim it repeats was made: that claim came to share its
                        # work, and this one renews it.
                        outcome = f'recorded: its author claimed G{min(own)} before {verdict[1]}'
                    # The checker took a while: the claimer, the team and the board may have moved on meanwhile.
                    elif (reason := blocked(ctx, claimer, account, number)) is not None:
                        outcome, keep = f'not terminated: {reason[0]}', reason[1]
                    elif ctx.terminate(claimer, ctx.prompt('adaptive_n_agent_retire', ACCOUNT=account, CLAIM=claim,
                                                           OVERLAPS=verdict[1], VERDICT=verdict[0]).strip(),
                                       account=account):
                        outcome, keep = 'terminated', False
                    else:
                        outcome, keep = 'not terminated: its author has left the slot', False
        except SkillError as error:
            # The board, the checker or the termination failed: the claim stands, and its author goes on.
            outcome = f'recorded: {"not terminated" if verdict else "not judged"} ({error})'
        if keep:
            accepted.append(dict(label=claim, worker=claimer.name, account=account, text=text))
            del accepted[:-RECORDED]
        ctx.log(f'{claim} by {claimer.name}: {outcome}'
                + (f' (verdict: {" ".join(part for part in verdict if part)})' if verdict else ''))
        history = ctx.state.setdefault('adaptive_n_agent_history', [])
        history.append(dict(claim=claim, worker=claimer.name, account=account, verdict=verdict and verdict[0],
                            overlaps=verdict and verdict[1], outcome=outcome, at=round(ctx.now, 1)))
        del history[:-HISTORY]


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'adaptive_n_agent_check': '''\
# Your role: claim checker

You do not write code. The coders of a team announce each piece of work they take as a CLAIM on a shared
board. Judge whether a new CLAIM repeats work that another coder claimed before it.

## The new CLAIM

${CLAIM} by ${AUTHOR}: ${TEXT}

## The claims before it, by other coders

${CLAIMS}

A claim whose author has left (marked so) still counts: finished work is not to be done again.

## Your verdict

Compare the new CLAIM with every claim above, and pick the one it overlaps most:

- `none`: no claim above covers any of the same work.
- `marginal`: a small part of the new CLAIM is the same work as one claim above.
- `large`: most of the new CLAIM is the same work as one claim above.
- `complete`: the new CLAIM is entirely covered by one claim above.

Same work means the same behaviour in the same code. Adjacent or complementary areas, a small shared
dependency, and review or fixes of finished work are not overlap. Answer from the text above, without tools,
and end your reply with one line:

    VERDICT: <none|marginal|large|complete> <the label of that claim, such as G12; nothing for none>
''',
    'adaptive_n_agent_retire': 'Account @${ACCOUNT} stopped: CLAIM ${CLAIM} repeats ${OVERLAPS} (${VERDICT} overlap).\n',
}
