"""The adaptive team size (experimental): the team goes on with a fresh worker for every one that retires, and a
worker that claims work another worker already claimed is stopped, and nobody takes its place. So the team is as
large as there is different work to claim, up to the size it started with.

A run that has this skill also replaces a worker that retires with nothing left to do: a fresh worker may see
what it did not. A slot closes when its worker is stopped for a repeated claim; when a replacement names nothing
left to do within ten minutes of its kickoff; and, the last one that is open, when its worker names nothing left
to do, which ends the run (core/secret-service/identities.py). Give such a run a time limit (`agensh start
--hours`): without one it can go on for long.

A new CLAIM is compared, by a one-shot checker agent, with the accepted claims of the other workers that still
count. On `large` or `complete` overlap the claimer is terminated: its session ends at once, with a RETIRE on the
board, and its slot stays closed. Every other claim is recorded as accepted.

An accepted claim counts while its author is on it: it is the author's newest claim, the author still holds its
slot, and the claim still stands on the board. It counts for good once its author has finished something under
it (an UPDATE_SUMMARY before the author's next claim). Work that was given up unfinished is free.

A worker's own claim before is not held against it: a CLAIM that repeats it word for word is recorded without a
check, and otherwise the checker is shown it, and says whether the new one goes on with it. What an earlier
holder of the slot finished counts like any other finished work.

A claim is attributed to the account that held the slot when it was posted. It is not checked, and nobody is
terminated, when that account has left the slot, when its author has posted a newer CLAIM by then, or when the
team is down to `adaptive_n_agent_min_workers` live workers. Claims are checked one after another, so a claim's
turn can come after its author has finished the work and moved on: it is then recorded all the same. A verdict
that names no claim that was shown changes nothing.

The checker is one session of the run's harness in the environment `adaptive_n_agent` (a directory of its own; a
task may have another of that name), without an account in the team. Its prompt is `adaptive_n_agent_check`
(${CLAIM}, ${AUTHOR}, ${TEXT}, ${OWN}, ${CLAIMS}), the RETIRE `adaptive_n_agent_retire` (${ACCOUNT}, ${CLAIM},
${OVERLAPS}, ${VERDICT}); the skill's own texts are at the end of this file.
"""

from __future__ import annotations

import re
from typing import Any

from ..infra.config import SkillConfig, minutes
from ..infra.context import AgentHandle, SkillContext
from ..infra.host import EnvSpec, SkillError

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


def same_text(one: str, other: str) -> bool:
    return ' '.join(str(one).split()).casefold() == ' '.join(str(other).split()).casefold()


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
    # The accepted claims ({label, worker, account, text, finished}), the newest checks with what came of them,
    # and how far the board's history was read for them: each worker's newest CLAIM, by its number, and the
    # claims (their numbers) under which their author finished something.
    config.state(adaptive_n_agent_claims=[], adaptive_n_agent_history=[], adaptive_n_agent_seen=0,
                 adaptive_n_agent_newest={}, adaptive_n_agent_finished=[])
    if ENV not in config.envs:
        @config.env(ENV)
        def _checker_env(host) -> EnvSpec:
            """Where the checker works: a directory of its own (it answers from its prompt alone)."""
            return EnvSpec(ENV, agent=True)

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

    def read_history(ctx: SkillContext, accepted: list[dict[str, Any]], number: int) -> dict[str, int]:
        """Read what the board received since the last look, also while an earlier check ran, and mark the claims
        under which their author finished something: by number as well, since a claim's own check, and with it
        its record, may be still to come. A slot's next holder begins without a claim (RETIRE, ONBOARD).
        Returns each worker's newest CLAIM, by its number."""
        newest: dict[str, int] = ctx.state.setdefault('adaptive_n_agent_newest', {})
        finished: list[int] = ctx.state.setdefault('adaptive_n_agent_finished', [])
        seen = int(ctx.state.get('adaptive_n_agent_seen') or 0)
        if not seen:
            # Nothing before the first accepted claim matters (an earlier run's notes are the task's history).
            seen = min([int(entry['label'][1:]) for entry in accepted] or [number]) - 1
        while True:
            rows = ctx.board_entries(after=seen, limit=500)
            before = seen
            for row in rows:
                entry_number = label_number(row)
                if entry_number <= seen:
                    continue
                seen = entry_number
                author, kind = str(row.get('thread') or row.get('thread_id') or ''), row.get('type')
                if kind == 'CLAIM':
                    newest[author] = max(newest.get(author, 0), entry_number)
                elif kind in ('RETIRE', 'ONBOARD'):
                    newest.pop(author, None)
                elif kind == 'UPDATE_SUMMARY' and author in newest:
                    if newest[author] not in finished:
                        finished.append(newest[author])
                    for entry in accepted:
                        if entry['worker'] == author and entry['label'] == f'G{newest[author]}':
                            entry['finished'] = True
            if len(rows) < 500 or seen == before:
                break
        del finished[:-RECORDED]
        ctx.state['adaptive_n_agent_seen'] = max(seen, int(ctx.state.get('adaptive_n_agent_seen') or 0))
        return newest

    def counting(ctx: SkillContext, accepted: list[dict[str, Any]], number: int) -> list[dict[str, Any]]:
        """The accepted claims that still count (the module's description says which)."""
        newest = read_history(ctx, accepted, number)
        now = ctx.run_config.start_ms / 1000.0 + ctx.now        # on the board's clock
        live = {worker.name: worker.account for worker in ctx.workers if not worker.retired}
        runs_out = {label_number(entry): entry.get('_expires_at') for entry in ctx.board_entries()
                    if entry.get('type') == 'CLAIM'}
        kept = []
        for entry in accepted:
            claim = int(entry['label'][1:])
            current = (newest.get(entry['worker']) == claim and live.get(entry['worker']) == entry['account']
                       and claim in runs_out and (runs_out[claim] is None or float(runs_out[claim]) > now))
            if entry.get('finished') or current:
                kept.append(entry)
        return kept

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
        # The author's own accepted claims, as this account: its last one is what a renewal says again.
        mine = [entry for entry in accepted if entry['worker'] == claimer.name and entry['account'] == account]
        verdict, keep, outcome = None, True, 'recorded'
        try:
            shown = [entry for entry in counting(ctx, accepted, number)
                     if (entry['worker'], entry['account']) != (claimer.name, account)]
            reason = blocked(ctx, claimer, account, number)
            if reason is not None:
                outcome, keep = f'not judged: {reason[0]}', reason[1]
                if not keep and number in ctx.state.get('adaptive_n_agent_finished', ()):
                    # Its author finished the work before the claim's turn came: finished work counts.
                    outcome, keep = outcome + ' (recorded: something was finished under it)', True
            elif not shown:
                outcome = 'recorded: no other claim to compare it with'
            elif mine and same_text(mine[-1]['text'], text):
                outcome = f'recorded: it says again what its author\'s {mine[-1]["label"]} says'
            else:
                live = {worker.name: worker.account for worker in ctx.workers if not worker.retired}
                lines = '\n'.join(f'- {entry["label"]} by {entry["worker"]}'
                                  + ('' if live.get(entry['worker']) == entry['account'] else ' (left)')
                                  + (' (finished)' if entry.get('finished') else '')
                                  + f': {entry["text"]}' for entry in shown)
                own = f'{mine[-1]["label"]}: {mine[-1]["text"]}' if mine else '(none)'
                result = ctx.run_agent(ctx.prompt('adaptive_n_agent_check', CLAIM=claim, AUTHOR=claimer.name,
                                                  TEXT=text, OWN=own, CLAIMS=lines),
                                       env=ENV, timeout=float(ctx.params['adaptive_n_agent_timeout']),
                                       label=f'check-{claim}')
                verdict = read_verdict(result.text) if result.ok else None
                if verdict is None:
                    outcome = 'recorded: the checker gave no verdict'
                elif verdict[0] in TERMINATE_ON:
                    if verdict[1] not in {entry['label'] for entry in shown}:
                        outcome = f'recorded: {verdict[1] or "no claim"} was not among the claims shown'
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
            # The author's newest claim takes the place of its earlier ones, but for those under which it
            # finished something: they count for good.
            accepted[:] = [entry for entry in accepted
                           if entry['worker'] != claimer.name or entry.get('finished')]
            accepted.append(dict(label=claim, worker=claimer.name, account=account, text=text))
            if number in ctx.state.get('adaptive_n_agent_finished', ()):
                accepted[-1]['finished'] = True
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

You do not do the work yourself. The workers of a team announce each piece of work they take as a CLAIM on a shared
board. Judge whether a new CLAIM repeats work that another worker claimed before it.

## The new CLAIM

${CLAIM} by ${AUTHOR}: ${TEXT}

## Its author's own claim before it

${OWN}

A new CLAIM that goes on with its author's own claim (the same work, said again, narrowed or carried further)
is that work, and repeats nobody's: `none`.

## The claims before it, by other workers

${CLAIMS}

A claim under which something was finished (marked so) still counts when its author has left (marked so):
finished work is not to be done again.

## Your verdict

Compare the new CLAIM with every claim above, and pick the one it overlaps most:

- `none`: no claim above covers any of the same work.
- `marginal`: a small part of the new CLAIM is the same work as one claim above.
- `large`: most of the new CLAIM is the same work as one claim above.
- `complete`: the new CLAIM is entirely covered by one claim above.

Same work means the same result in the same place. Adjacent or complementary areas, a small shared
dependency, and review or fixes of finished work are not overlap. Answer from the text above, without tools,
and end your reply with one line:

    VERDICT: <none|marginal|large|complete> <the label of that claim, such as G12; nothing for none>
''',
    'adaptive_n_agent_retire': 'Account @${ACCOUNT} stopped: CLAIM ${CLAIM} repeats ${OVERLAPS} (${VERDICT} overlap).\n',
}
