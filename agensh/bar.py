"""The agent bar: one line for each agent of a run, as a harness shows its sub-agents.

    task rate-limit: running, 12 min in — the team is at work (run rate-limit-20261223-120501)
     · worker1              retired                                                  1.2M in · 34.5k out
     ● worker2              the token bucket and its tests (src/limits/*)          310.4k in · 12.1k out
     ○ worker3              Exploring...                                            89.0k in · 1.0k out
     ● worker1-s3f9a2b1c0d  the sliding window, which worker1 left                 120.0k in · 2.2k out
     4 agents: 2 working, 1 idle, 1 retired                                          1.7M in · 49.8k out

On the left is what the agent is on: its newest CLAIM on the shared board; `Exploring...` while it has
claimed nothing; `retired` once its session is over (it retired, a skill stopped it, or the run ended);
`Starting...` before it was woken. On the right is what its model calls have used: the input tokens (the
ones read from the cache and written to it included) and the output tokens, as its harness reports them
(core/agent/usage_record.py; nothing for a harness that does not say). The mark says whether the agent
is in a turn (●), between turns (○), failing its prompts (▲), not woken yet (◌) or retired (·).

An agent is one account of the team. A worker that retires with work left is replaced by a new agent in
its slot: the retired one keeps its line, and the new one gets a line of its own below the others, so the
lines of a run only grow. The first agents come first, in the order of their slots; the ones that replaced
one come after them, in the order they began.

Below them a box shows what the agents say: their newest messages, the text a user of each one's session would read
between its tool calls (core/agent/acp_events.py), the newest last, so that they roll up as the team works.

    ╭─ latest messages ────────────────────────────────────────────────────────────────────────────╮
    │ [worker 2]: The limiter's tests pass. Next: the clock, which two of them share.              │
    ╰──────────────────────────────────────────────────────────────────────────────────────────────╯

On the run's own line, at the right, is where the user looks at the team's work: its repository in Gitea, a link that signs
them in. (In a narrow terminal what the run is doing gives way to it.)

    agents(run)     the lines' data, for a program (`agensh status --json`)
    render(rows)    the lines
    messages(run)   what the agents said, all of it or the newest (`agensh messages`); box(..) draws the newest
    record(run, ..) the lines as an interface needs them that lays them out itself (`agensh bar --json`:
                    the band the Claude Code skill draws above the prompt, agensh/skill/band/)
    status_line(runs)  the bars of a session's runs under the prompt of an interface that runs a command for
                    its status line (`agensh bar --status-line`: Copilot's, agensh/skill/status-line.sh)
    Shown(run, ..)  the bar while a command waits for the run (`agensh wait`, `agensh watch`): drawn in
                    place on a terminal. Where the output is none (a pipe: a harness that runs the command
                    for its agent, a container's log) the bar is printed once, and then only the lines
                    that have changed, with the team's line: what is printed fills an agent's context
"""

from __future__ import annotations

import datetime
import os
import re
import shutil
import sqlite3
import sys
import time
import unicodedata

from .gitea import Gitea
from .run import BOARD, ENDED, Run, standing
from .util import Failure, read_json, read_worker_json, read_worker_lines

# When an interface was last given a run's bar (note_drawn), and for how long that means it is showing it.
DRAWN_FILE, DRAWN_SECONDS = 'bar.drawn', 12.0
# How much of a run's own line is what it is, at least, where its Gitea stands beside it: its name and how it is.
HEAD_COLUMNS = 34
# The most lines the bars take under an interface's prompt.
STATUS_ROWS = 16
# How many messages the box has, the lines it takes besides them, and how much of a worker's file is read for them.
MESSAGES, BOX_LINES, MESSAGES_BYTES = 5, 2, 1 << 17
EXPLORING, RETIRED, STARTING, UNUSED = 'Exploring...', 'retired', 'Starting...', 'not started'
USAGE_FIELDS = ('input_tokens', 'cached_input_tokens', 'cache_creation_input_tokens', 'output_tokens',
                'reasoning_tokens')
# What a line is drawn with: where the output takes them, and where it takes ASCII alone.
SYMBOLS = dict(working='●', idle='○', failing='▲', retired='·', starting='◌', between=' · ', under='⎿', cut='…', box='╭╮╰╯─│')
ASCII = dict(working='*', idle='o', failing='!', retired='-', starting='.', between=' / ', under='`-', cut='...', box='++++-|')
COLORS = dict(working='32', failing='33', retired='2', starting='2')
NAME_COLUMNS, TEXT_COLUMNS = 30, 16
WIDTH, WIDEST = 96, 160
# Where the bar cannot be drawn in place, the lines that have changed are printed: at once (a few seconds
# apart) when an agent joins, retires, claims or fails; the team's line alone, at most this often, when only
# token counts or turns have moved on.
SETTLE_SECONDS, USAGE_SECONDS = 3.0, 60.0


# ---- what the lines say

def began(generation: str) -> int | None:
    """When a worker generation began, in milliseconds: its archive is named after that moment
    (20261223T092920.478703Z-5fcdf054)."""
    try:
        moment = datetime.datetime.strptime(generation.split('-')[0], '%Y%m%dT%H%M%S.%fZ')
    except ValueError:
        return None
    return int(moment.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)


def usage_of(directory) -> dict | None:
    """What a generation's harness recorded of its token use (<generation>/usage.json); None when it recorded
    nothing."""
    record = read_json(directory / 'usage.json')
    if not isinstance(record, dict):
        return None
    return {field: value if isinstance(value := record.get(field), int) and not isinstance(value, bool) and value >= 0
            else 0 for field in USAGE_FIELDS}


def generations(run: Run, slot: str) -> list[dict]:
    """The agents a slot has had, the first first: one for each generation of the worker that got as far as
    having its account (the bridge records it in the generation's archive, core/agent/acp_bridge.py)."""
    try:
        directories = sorted(path for path in (run.trajectories / slot).iterdir()
                             if path.is_dir() and path.name != 'shutdown')
    except OSError:
        return []
    found = []
    for directory in directories:
        manifest = read_json(directory / 'manifest.json')
        identity = manifest.get('identity') if isinstance(manifest, dict) else None
        if not isinstance(identity, dict) or not isinstance(identity.get('username'), str) or not identity['username']:
            continue  # what a bridge archived at its start of an earlier one's leftovers, or a setup under way
        found.append(dict(generation=directory.name, account=identity['username'], status=manifest.get('status'),
                          began_ms=began(directory.name), usage=usage_of(directory)))
    return found


def claims(run: Run) -> dict[str, list[tuple[float, str]]]:
    """Every worker's CLAIMs of this run on the shared board, the oldest first: slot -> [(when, in
    milliseconds; the text)]."""
    found: dict[str, list[tuple[float, str]]] = {}
    try:
        database = run.task.database
        if not database.exists():
            return found
        connection = sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=5)
    except (sqlite3.Error, OSError, KeyError):
        return found
    # Of this run alone: a later run of the task writes on the same board.
    until = run.until_ms()
    try:
        rows = connection.execute(
            "SELECT thread_id, content, ts_epoch FROM board_gists WHERE board_id = ? AND type = 'CLAIM' "
            f'AND ts_epoch >= ? AND ts_epoch <= ? AND {standing(connection)} ORDER BY ts_epoch, id',
            (BOARD, float(run.spec.get('start_ms') or 0) / 1000.0,
             1e18 if until is None else until / 1000.0)).fetchall()
    except sqlite3.Error:
        return found
    finally:
        connection.close()
    for slot, text, at in rows:
        found.setdefault(str(slot), []).append((float(at) * 1000, str(text)))
    return found


def messages(run: Run, latest: int | None = None) -> list[dict]:
    """What the run's agents said, the oldest first: each message's worker (its number in the team), its agent, when
    it was said and its text. With `latest`, that many of the newest."""
    prefix, found = f'{run.spec.get("org")}-', []
    for slot in run.slots:
        for root in (run.acp, run.dir / 'acp'):
            lines = read_worker_lines(root / slot / 'messages.jsonl', None if latest is None else MESSAGES_BYTES)
            found += [dict(worker=slot.rpartition('worker')[2], agent=str(line.get('account') or slot).removeprefix(prefix),
                           at_ms=line['at_ms'], text=line['text'])
                      for line in (lines if latest is None else lines[-latest:])
                      if isinstance(line, dict) and isinstance(line.get('at_ms'), int) and isinstance(line.get('text'), str)]
            if lines or root == run.dir / 'acp':
                break
    found.sort(key=lambda message: message['at_ms'])
    return found if latest is None else found[-latest:]


def newest(run: Run) -> list[dict]:
    """What the box of a run shows: `[worker 2]: ...`, each on one line, as `worker`, `text` and `at_ms`."""
    return [dict(worker=clean(message['worker']), text=clean(message['text']), at_ms=message['at_ms'])
            for message in messages(run, MESSAGES)]


def ended(run: Run, slot: str, generation: str) -> bool:
    """Whether a generation is over: the board has taken its worker's retirement (the bridge then ends it), or
    the bridge has recorded its end."""
    return any(read_worker_json(root / slot / f'{generation}.{record}.json') is not None
               for root in (run.acp, run.dir / 'acp') for record in ('retire', 'end'))


def agents(run: Run) -> list[dict]:
    """The agents of a run, in the order of their lines. Each: `agent` (its account), `name` (the account
    without the task's organization before it), `slot`, `state` (starting, working, idle, failing, retired),
    `text` (what its line says), `claim` (its newest CLAIM, if it made one), `usage` (its token counts, or
    None) and, for one whose prompts fail, `error`."""
    spec, status = run.spec, run.status()
    over = run.state() in ENDED
    workers = status.get('workers') if isinstance(status.get('workers'), dict) else {}
    claimed = claims(run)
    prefix = f'{spec.get("org")}-'
    rows = []
    for index, slot in enumerate(run.slots):
        worker = workers.get(slot) if isinstance(workers.get(slot), dict) else {}
        current = read_json(run.identities / slot / 'current.json')
        current = current if isinstance(current, dict) else {}
        gone = {entry.get('username') for entry in read_json(run.identities / slot / 'retired.json') or []
                if isinstance(entry, dict)}
        if current.get('retired'):
            gone.add(current.get('username'))
        closed = over or worker.get('state') == 'closed'
        known = generations(run, slot)
        if not known:
            # Not woken yet, or its first session is being set up; or closed before it was.
            rows.append(dict(agent=slot, slot=slot, state='retired' if closed else 'starting', claim=None, usage=None,
                             unused=closed, order=(0, index, 0)))
            continue
        for number, entry in enumerate(known):
            last = number == len(known) - 1
            until = None if last else known[number + 1]['began_ms']
            own = [text for at, text in claimed.get(slot, ())
                   if (entry['began_ms'] is None or at >= entry['began_ms']) and (until is None or at < until)]
            if (closed or not last or entry['status'] != 'running' or entry['account'] in gone
                    or ended(run, slot, entry['generation'])):
                state = 'retired'
            else:
                # A session the supervisor has not seen yet is being set up.
                state = worker.get('state') if worker.get('state') in ('working', 'idle', 'failing') else 'working'
            row = dict(agent=entry['account'], slot=slot, state=state, claim=own[-1] if own else None,
                       usage=entry['usage'], generation=entry['generation'], began_ms=entry['began_ms'],
                       order=(0, index, 0) if number == 0 else (1, entry['began_ms'] or 0, index))
            if state == 'failing':
                row['error'] = str(worker.get('error') or 'its prompts fail')
            rows.append(row)
    rows.sort(key=lambda row: row['order'])
    for row in rows:
        del row['order']
        name = row['agent'].removeprefix(prefix)
        row['name'] = name or row['agent']
        row['text'] = (UNUSED if row.pop('unused', False) else RETIRED if row['state'] == 'retired'
                       else STARTING if row['state'] == 'starting' else row['claim'] or EXPLORING)
    return rows


# ---- the lines

def clean(text: str) -> str:
    """A text as one line of what can be printed: a worker wrote it, and nothing in it may move the cursor,
    colour the terminal or turn the line round."""
    return ' '.join(''.join(character if character.isprintable() else ' ' for character in str(text)).split())


def columns(text: str) -> int:
    """How many columns a text takes on a terminal: a wide character (CJK) takes two, a combining one none."""
    return sum(0 if unicodedata.combining(character) else 2 if unicodedata.east_asian_width(character) in 'WF' else 1
               for character in text)


def clip(text: str, width: int, cut: str = '…') -> str:
    """`text` in at most `width` columns, ending in `cut` when it is longer."""
    if columns(text) <= width:
        return text
    room, kept = width - columns(cut), []
    if room < 0:
        return ''
    for character in text:
        room -= columns(character)
        if room < 0:
            break
        kept.append(character)
    return ''.join(kept).rstrip() + cut


def pad(text: str, width: int) -> str:
    return text + ' ' * max(0, width - columns(text))


def amount(tokens: int) -> str:
    """A number of tokens in a few characters: 950, 34.5k, 1.2M."""
    for limit, unit in ((1e9, 'B'), (1e6, 'M'), (1e3, 'k')):
        if tokens >= limit:
            return f'{tokens / limit:.1f}{unit}'
    return str(int(tokens))


def used(usage: dict | None, between: str = ' · ') -> str:
    """Token counts as a line's right side; nothing for an agent whose harness has not said."""
    if not isinstance(usage, dict):
        return ''
    return f'{amount(usage.get("input_tokens") or 0)} in{between}{amount(usage.get("output_tokens") or 0)} out'


def cached(usage: dict | None) -> str:
    """How much of the input was read from the provider's cache and written to it, which have prices of their own."""
    read, written = ((usage or {}).get(field) or 0 for field in ('cached_input_tokens', 'cache_creation_input_tokens'))
    return f'{amount(read)} of the input read from the cache and {amount(written)} written to it' if read or written else ''


def total(rows: list[dict]) -> dict | None:
    counted = [row['usage'] for row in rows if row.get('usage')]
    return {field: sum(usage.get(field) or 0 for usage in counted) for field in USAGE_FIELDS} if counted else None


def summary(rows: list[dict]) -> str:
    states = [row['state'] for row in rows]
    parts = [f'{states.count(state)} {state}' for state in ('working', 'idle', 'failing', 'starting', 'retired')
             if states.count(state)]
    return f'{len(rows)} agent{"" if len(rows) == 1 else "s"}' + (': ' + ', '.join(parts) if parts else '')


def render(rows: list[dict], width: int = WIDTH, *, color: bool = False, ascii_only: bool = False,
           limit: int | None = None) -> list[str]:
    """The bar's lines for `rows` (what `agents` gives), each at most `width` columns: an agent's mark and
    name, what it is on, and at the right its token use; under an agent whose prompts fail, what its harness
    said; last, the team's line. With `limit`, at most that many lines: retired agents give way first, the
    oldest first, then the last of the others, and a line says how many are not shown."""
    shown, last = layout(rows, width, color=color, ascii_only=ascii_only, limit=limit)
    return [line for _, lines in shown for line in lines] + last


def layout(rows: list[dict], width: int = WIDTH, *, color: bool = False, ascii_only: bool = False,
           limit: int | None = None) -> tuple[list[tuple[dict, list[str]]], list[str]]:
    """The bar's lines as `render` gives them, agent by agent: each agent that is shown with its lines, and
    the lines after them (how many are not shown, and the team's)."""
    symbols = ASCII if ascii_only else SYMBOLS
    width = max(40, min(int(width), WIDEST))
    shown, hidden_retired, hidden = list(rows), 0, 0
    if limit is not None:
        def lines_needed() -> int:
            return len(shown) + sum(row['state'] == 'failing' for row in shown) + 1 + bool(hidden_retired or hidden)
        for row in [row for row in rows if row['state'] == 'retired']:
            if lines_needed() <= limit:
                break
            shown.remove(row)
            hidden_retired += 1
        while len(shown) > 1 and lines_needed() > limit:
            shown.pop()
            hidden += 1
    names = min(NAME_COLUMNS, max([columns(clean(row['name'])) for row in shown] or [0]))
    sides = [used(row.get('usage'), symbols['between']) for row in shown]
    team = used(total(rows), symbols['between'])
    side = max([columns(text) for text in (*sides, team)] or [0])

    def between() -> int:
        """The columns left for what an agent is on: after its mark and name, before the counts."""
        return width - (1 + 1 + 1 + names + 2) - (2 + side if side else 0)
    # Where that is too little, the names give way first, then the counts go.
    if between() < TEXT_COLUMNS:
        names = max(min(names, 8), names - (TEXT_COLUMNS - between()))
    if between() < TEXT_COLUMNS:
        side, sides, team = 0, [''] * len(shown), ''
    room = max(1, between())

    def paint(text: str, code: str | None) -> str:
        return f'\x1b[{code}m{text}\x1b[0m' if color and code else text

    agents_lines, lines = [], []
    for row, right in zip(shown, sides):
        state = row['state']
        text = pad(clip(clean(row['text']), room, symbols['cut']), room)
        name = pad(clip(clean(row['name']), names, symbols['cut']), names)
        body = f'{name}  {text}' + (f'  {right:>{side}}' if side else '')
        if state in ('retired', 'starting') or row['text'] == EXPLORING:
            body = paint(body.rstrip(), '2')
        own = [f' {paint(symbols[state], COLORS.get(state))} {body}'.rstrip()]
        if state == 'failing':
            said = clip(f'its prompts fail, and are tried again: {clean(row.get("error") or "")}',
                        width - 5 - columns(symbols['under']), symbols['cut'])
            own.append(paint(f'    {symbols["under"]} {said}', COLORS['failing']))
        agents_lines.append((row, own))
    if hidden_retired or hidden:
        parts = ([f'{hidden_retired} retired'] if hidden_retired else []) + ([f'{hidden} more'] if hidden else [])
        lines.append(paint(clip(f'   {symbols["cut"]} {" and ".join(parts)} not shown (agensh status lists every agent)',
                                width, symbols['cut']), '2'))
    left = clip(summary(rows), width - 1 - (2 + side if team else 0), symbols['cut'])
    lines.append(paint((f' {pad(left, width - 1 - 2 - side)}  {team:>{side}}' if team else f' {left}').rstrip(), '2'))
    return agents_lines, lines


def messages_room(lines: int, agents_lines: int, count: int) -> int:
    """How many of `count` messages the box may show in `lines` that it shares with the agents: these have the lines
    they need first, up to half of them, and four at least (the run's, an agent's, how many are not shown, the team's)."""
    return max(0, min(count, lines - min(agents_lines, max(4, (lines + 1) // 2)) - BOX_LINES))


def box(shown: list[dict], width: int, *, color: bool = False, ascii_only: bool = False) -> list[str]:
    """The box of the messages `shown` (of `newest`). No lines without a message."""
    if not shown:
        return []
    symbols = ASCII if ascii_only else SYMBOLS
    width = max(40, min(int(width), WIDEST))
    left_top, right_top, left_end, right_end, across, down = symbols['box']

    def quiet(text: str) -> str:
        return f'\x1b[2m{text}\x1b[0m' if color else text
    title = f'{left_top}{across} latest messages '
    lines = [quiet(title + across * (width - columns(title) - 1) + right_top)]
    for message in shown:
        said = f'[worker {message["worker"]}]: {message["text"]}'
        lines.append(f'{quiet(down)} {pad(clip(said, width - 4, symbols["cut"]), width - 4)} {quiet(down)}')
    return [*lines, quiet(left_end + across * (width - 2) + right_end)]


def gitea(run: Run) -> dict | None:
    """Where the user looks at what a team does while it works, its repository in Gitea: the `address`, and the `link` that
    signs them in there, which is the address again where there is none (signin.py)."""
    try:
        server, repository = Gitea(), f'{run.spec["org"]}/{run.spec["repository"]}'
        address = f'{server.public_url}/{repository}'
        return dict(address=address, link=server.signin_link(repository) or address)
    except (Failure, OSError):
        return None                             # a setting that cannot be read: the commands say which


def hides_links(environ=os.environ) -> bool:
    """Whether the terminal draws a text as a link to an address that it does not show, as far as the environment says.
    tmux and screen pass such a link on only where they are set up for it."""
    if environ.get('FORCE_HYPERLINK'):
        return environ['FORCE_HYPERLINK'] != '0'
    if environ.get('TMUX') or environ.get('STY'):
        return False
    return (environ.get('TERM_PROGRAM') in ('vscode', 'iTerm.app', 'WezTerm', 'ghostty', 'kitty', 'Hyper', 'WarpTerminal')
            or any(environ.get(name) for name in ('WT_SESSION', 'KITTY_WINDOW_ID', 'KONSOLE_VERSION'))
            or environ.get('VTE_VERSION', '').isdigit() and int(environ['VTE_VERSION']) >= 5000)


def first_line(run: Run, headline: str, width: int, color: bool = False, ascii_only: bool = False) -> str:
    """The run's own line, with its Gitea at the right while it is going: a link that signs the user in. In a terminal that
    does not hide a link behind a text, the link itself is there, to click on or to copy, where there is room for it. What
    the run is doing gives way to it, but for its first HEAD_COLUMNS."""
    cut, hidden = (ASCII if ascii_only else SYMBOLS)['cut'], hides_links()
    found = None if run.state() in ENDED else gitea(run)
    # What is seen of it: as much as there is room for.
    choices = [] if not found else [('Gitea: ', found['address']), ('', 'Gitea')] if hidden \
        else [('Gitea: ', found['link']), ('Gitea: ', found['address'])]
    label, text = next(((label, text) for label, text in choices if HEAD_COLUMNS + 2 + len(label + text) <= width), ('', ''))
    if not text:
        return clip(clean(headline), width, cut)
    # It ends where the lines below do: at the edge of a wide terminal nobody would see it.
    room = max(HEAD_COLUMNS, min(width, WIDEST) - 2 - len(label + text))
    return pad(clip(clean(headline), room, cut), room) + '  ' + (f'\x1b[2m{label}\x1b[0m' if color and label else label) \
        + (f'\x1b]8;;{found["link"]}\x1b\\{text}\x1b]8;;\x1b\\' if hidden else text)


def drawing(run: Run, headline: str, width: int, lines: int, drawn: dict) -> list[str]:
    """A run in at most `lines` lines: its own, its agents' and the box of their messages."""
    rows, found = agents(run), newest(run)
    kept = messages_room(lines, 1 + len(render(rows, width)), len(found))
    boxed = box(found[len(found) - kept:], width, **drawn)
    return [first_line(run, headline, width, **drawn),
            *render(rows, width, limit=max(3, lines - 1 - len(boxed)), **drawn), *boxed]


def record(run: Run, headline: str) -> dict:
    """A run's bar for an interface that lays the lines out itself: the run's own line, and for each agent
    its name, its state, what its line says, whether that is said quietly (it is no claim), its token use as
    the line's right side has it and, for one whose prompts fail, what its harness said; the team's line;
    the agents' newest messages; and the run's Gitea, with whether the terminal hides a link behind a text."""
    rows = agents(run)
    return dict(task=run.spec['task'], run=run.name, headline=clean(headline),
                agents=[dict(name=clean(row['name']), state=row['state'], text=clean(row['text']),
                             quiet=row['state'] in ('retired', 'starting') or row['text'] == EXPLORING,
                             used=used(row.get('usage')),
                             **({'error': clean(row.get('error') or '')} if row['state'] == 'failing' else {}))
                        for row in rows],
                summary=summary(rows), used=used(total(rows)),
                messages=[dict(worker=message['worker'], text=message['text']) for message in newest(run)],
                gitea=gitea(run), hides_links=hides_links())


def status_line(runs: list, headline) -> list[str]:
    """The bars of `runs`, one below the other, for the status line of an interface that draws what this
    command prints: its output is no terminal, but the interface is on one, whose size says how wide a line
    may be and how many there may be (a third of it, or half with the box of the messages). Runs that do not
    fit are counted on a last line."""
    try:
        with open('/dev/tty') as terminal:
            size = os.get_terminal_size(terminal.fileno())
    except OSError:
        size = os.terminal_size((WIDTH + 1, 36))
    drawn = dict(color=not os.environ.get('NO_COLOR'), ascii_only=False)
    boxed = any(newest(run) for run in runs)
    width = max(40, size.columns - 1)
    rows = max(4, min(STATUS_ROWS + MESSAGES + BOX_LINES, size.lines // 2) if boxed else min(STATUS_ROWS, size.lines // 3))
    fitting = max(1, rows // 4)
    lines, shown = [], runs[:fitting]
    for run in shown:
        lines += drawing(run, headline(run), width, max(4, (rows - (len(runs) > fitting)) // len(shown)), drawn)
    if len(runs) > fitting:
        lines.append(f'   … {len(runs) - fitting} more of this session\'s runs (agensh bar lists them)')
    return lines


def note_drawn(run: Run) -> None:
    """An interface has just been given the run's bar, and will be again in a second or two."""
    try:
        (run.dir / DRAWN_FILE).touch()
    except OSError:
        pass


def drawn_elsewhere(run: Run) -> bool:
    """Whether an interface is showing the run's bar now (the harness's band or status line)."""
    try:
        return time.time() - (run.dir / DRAWN_FILE).stat().st_mtime < DRAWN_SECONDS
    except OSError:
        return False


# ---- while a command waits

class Live:
    """Lines drawn again and again in the same place of a terminal."""

    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self.height = 0
        self.stream.write('\x1b[?25l')          # no cursor beside the lines

    def draw(self, lines: list[str]) -> None:
        text = [f'\x1b[{self.height}F'] if self.height else []      # back to the first of the lines drawn last
        text += [f'\x1b[2K{line}\n' for line in lines]
        if self.height > len(lines):
            text.append('\x1b[J')                # fewer lines than last time: what is below goes
        self.stream.write(''.join(text))
        self.stream.flush()
        self.height = len(lines)

    def clear(self) -> None:
        if self.height:
            self.stream.write(f'\x1b[{self.height}F\x1b[J')
            self.stream.flush()
            self.height = 0

    def close(self) -> None:
        self.stream.write('\x1b[?25h')
        self.stream.flush()


def in_place(stream=None) -> bool:
    """Whether lines can be drawn in place on `stream`: a terminal that moves its cursor."""
    stream = stream or sys.stdout
    return bool(hasattr(stream, 'isatty') and stream.isatty()) and os.environ.get('TERM', 'dumb') != 'dumb'


def style(stream=None) -> dict:
    """How lines are drawn on `stream`: with colours on a terminal that takes them (and where NO_COLOR is
    not set), in ASCII where the stream's encoding is not Unicode's."""
    stream = stream or sys.stdout
    return dict(color=in_place(stream) and not os.environ.get('NO_COLOR'),
                ascii_only='utf' not in (getattr(stream, 'encoding', None) or '').lower())


def width_of(stream=None) -> int:
    """How wide lines are on `stream`: as its terminal, less one column; WIDTH where it is none."""
    return max(40, shutil.get_terminal_size((WIDTH + 1, 24)).columns - 1) if in_place(stream) else WIDTH


def frame(run: Run, headline: str, size: os.terminal_size, stream=None) -> list[str]:
    """One drawing of a run's bar on a terminal of `size`: the run's line, the agents', and the box of their
    messages. No line is longer than the terminal is wide (a line that wrapped could not be drawn over), and there are
    no more of them than it has rows."""
    return drawing(run, headline, max(40, size.columns - 1), max(4, size.lines - 2), style(stream))


class Changes:
    """What of a bar that cannot be drawn in place is printed, and when."""

    def __init__(self):
        self.said: dict[str, tuple] = {}
        self.moving = self.at = None

    def due(self, rows: list[dict], last: bool = False) -> list[dict] | None:
        """The agents whose lines are to be printed now, which then count as printed: all of them the first
        time; later the ones whose line says something else than when it was printed (not whether the agent
        is in a turn, which changes all the time); none of them, for the team's line alone, when only token
        counts or turns have moved on for a while. None when nothing is to be printed. The `last` lines of a
        run are printed whenever they are not what was printed."""
        said = {row['agent']: (row['state'] if row['state'] in ('retired', 'failing', 'starting') else 'at work',
                               row['text'], row.get('error')) for row in rows}
        moving = [(row['state'], row.get('usage')) for row in rows]
        now = time.monotonic()
        if self.at is None:
            self.said, self.moving, self.at = said, moving, now
            return list(rows)
        waited = now - self.at
        changed = [row for row in rows if self.said.get(row['agent']) != said[row['agent']]]
        if changed and (last or waited >= SETTLE_SECONDS):
            self.said, self.moving, self.at = said, moving, now
            return changed
        if not changed and moving != self.moving and (last or waited >= USAGE_SECONDS):
            self.moving, self.at = moving, now
            return []
        return None


class Shown:
    """A run's bar while a command waits for the run. On a terminal it is drawn in place, every time; where
    the output is none, what has changed of it is printed (Changes). `headline(run)` gives the run's own
    line, above the agents'."""

    def __init__(self, run: Run, headline, stream=None):
        self.run, self.headline, self.stream = run, headline, stream or sys.stdout
        self.live = Live(self.stream) if in_place(self.stream) else None
        self.changes = Changes()
        self.head = None
        self.told = False                       # that the lines are to be seen elsewhere
        # How long the command waits between two looks: a drawing in place moves with the team.
        self.seconds = 1.0 if self.live is not None else 2.0

    def show(self, last: bool = False) -> None:
        """Show the bar as it is now; `last`: the run has ended, and this is how it is left."""
        try:
            if self.live is not None:
                size = shutil.get_terminal_size((WIDTH + 1, 24))
                self.live.draw(frame(self.run, self.headline(self.run), size, self.stream))
                return
            if not last and drawn_elsewhere(self.run):
                # They stand under the user's prompt, always as they are now: a list of how they were at one
                # moment after another beside them would only be taken for the bar.
                if not self.told:
                    self.stream.write(f'{clean(self.headline(self.run))}\nIts agents are shown live in the harness itself '
                                      f'(all of them in a terminal: agensh watch {self.run.spec["task"]}).\n')
                    self.stream.flush()
                self.told = True
                return
            rows = agents(self.run)
            due = self.changes.due(rows, last)
            if due is None:
                return
            printed = {row['agent'] for row in due}
            lines, team = layout(rows, **style(self.stream))
            # The run's own line, when it says something new: how long the run has lasted is not that.
            head = clean(self.headline(self.run))
            said = re.sub(r'\d+ min in', '', head)
            text = [head] if said != self.head else []
            self.head = said
            text += [line for row, own in lines if row['agent'] in printed for line in own] + team
            self.stream.write('\n'.join(text) + '\n')
            self.stream.flush()
        except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
            # The lines are for the eye: what cannot be read of a run this once does not end the command
            # that waits for the run.
            pass

    def clear(self) -> None:
        """Give the place the bar is drawn in back, for what a command prints next."""
        if self.live is not None:
            self.live.clear()

    def close(self, keep: bool = False) -> None:
        """The command is done with the bar: its last drawing stays (`keep`) or goes."""
        if self.live is not None:
            if not keep:
                self.live.clear()
            self.live.close()
            self.live = None
