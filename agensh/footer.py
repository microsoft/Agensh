"""The agents' bar in Codex: a provider for its status line (Codex 0.180: `/statusline`, "Choose a status line
provider"), which Codex runs as an MCP server of the user's and asks for its lines about once a second, also
while a command of the agent's is running.

    dino running, 12 min · 9 agents: 5 working…  136.2M in · 4.3M out  Gitea: http://127.0.0.1:3180/dino/main
    [worker 5]: The sprite sheet has 24 frames of 88 x 94. I'll cut it into runs next.
    ● worker2 the game's index.… 12.5M  ● worker5 the sprite sheet…  13.3M  ○ worker8 Exploring...

Codex gives a provider three rows, whatever the size of the terminal, and does not say how wide they are. So
the first is the team's, with its totals; the second is for what the agents say, whose newest messages it shows
one after another, a few seconds each and a new one at once; and the agents that are not retired have the third, beside
each other, each in a place of its own that keeps its width (Codex wraps them where the row ends). Until one of them
has said something the agents have both rows: up to two of them one each. A session is shown the runs that were started
from it (thread.id is the id Codex gives the commands it runs); the newest run's agents and messages, and one row for
each of two others.

A provider takes the place of Codex's own status line. While no run of the session's is going, this one shows
what Codex shows unless it was told otherwise: the model, the directory, the thread's name.

Codex starts it once and keeps it for as long as it is open. When a new version of Agensh is installed meanwhile, it
becomes that one's by itself (taken_over): nobody has to close Codex for an update.

Installed by agensh/install.py (install_codex_line), run as `agensh bar --mcp`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time

from . import __version__, bar
from .paths import ROOT, home
from .run import Run
from .util import Failure

URI = 'ui://agensh/agents'
TOOL = dict(name='agents', title='Agensh agents',
            description='The status line of the terminal: shows the user the agents of a running Agensh team. '
                        'There is nothing to call here; `agensh status` says how a team is doing.',
            inputSchema=dict(type='object', properties={}),
            _meta={'openai/ui': dict(entrypoints=[dict(type='statusline', resourceUri=URI)])})
STATE = 'com.openai/codex-statusline-state'
# What of Codex's own status line is shown here: the items it has when its user has chosen none.
ITEMS = ('model-with-reasoning', 'current-dir', 'thread-name')
ROWS = 3
# How wide an agent's place is, by how many agents share the two rows, or the one that a message leaves them.
PLACES = ((4, 56), (6, 38), (None, 28))
PLACES_IN_ONE = ((2, 56), (3, 36), (None, 26))
# How long the row of the messages shows one.
MESSAGE_SECONDS = 4
COLORS = dict(working='green', idle=None, failing='yellow', starting=None)
# What models begin a claim with, and an agent's place has no room for: that it is a claim, and whose.
OPENING = re.compile(r'^(?:claim(?:s|ed|ing)?\b[:\s]*|\S*worker\d+\S*\s+(?:claim(?:s|ed|ing)?\b[:\s]*)?)+', re.I)


def text(*children, **props) -> dict:
    return dict(type='text', **({'props': props} if props else {}), children=list(children))


def row(*children, gap: int = 1, wrap: bool = False) -> dict:
    return dict(type='row', props=dict(gap=gap, rowGap=0, wrap='wrap' if wrap else 'nowrap'), children=list(children))


def own(state: dict) -> dict | None:
    """Codex's own status line, as far as it is the one it has by default; none where its user wants none."""
    thread, items = state.get('thread') or {}, (state.get('config') or {}).get('statusline_items')
    model, path = thread.get('model') or {}, str((thread.get('workspace') or {}).get('cwd') or '')
    home = os.path.expanduser('~')
    if path == home or path.startswith(home + '/'):
        path = '~' + path[len(home):]
    said = {'model-with-reasoning': (f'{model.get("display_name") or "Codex"} {model.get("reasoning_level") or "default"}', 'status-model'),
            'current-dir': (path, 'status-path'), 'thread-name': (thread.get('name') or '', 'status-thread')}
    shown = []
    for item in ITEMS if items is None else items:
        value, color = said.get(item, ('', None))
        if value:
            shown += [*(['·'] if shown else []), text(bar.clean(value), color=color)]
    return row(*shown, wrap=True) if shown else None


def first_row(run: Run, rows: list[dict]) -> dict:
    """The run's row: what it is, how its agents are, what they have used, and its Gitea, a link that signs the user in. (How
    much room there is, Codex does not say. Where there is too little it cuts the parts that may have one line, the last
    first: so the address goes before the rest, and the word before it, which is the link too, stays. Nothing stands at the
    right edge: in a wide terminal nobody would see it there.)"""
    minutes = max(0, int((time.time() * 1000 - float(run.spec.get('start_ms') or 0)) / 60000))
    state, gitea = run.status().get('state') or 'running', bar.gitea(run)
    link = lambda said: dict(type='link', props=dict(href=gitea['link']), children=[said])
    return row(dict(type='bold', children=[bar.clean(run.spec['task'])]),
               text(f'{state}, {minutes} min · {bar.summary(rows)}', maxLines=1),
               text(''), text(bar.used(bar.total(rows)), maxLines=1),
               *([text(''), link('Gitea:'), text(link(gitea['address']), maxLines=1)] if gitea else []))


def place(agent: dict, width: int | None) -> dict:
    """One agent: its mark, its name, what it has claimed, and the input tokens it has used; in `width`
    columns, or in a row of its own with the output tokens too."""
    name = bar.clean(agent['name'])
    usage = agent.get('usage')
    said = OPENING.sub('', bar.clean(agent['text'])) or bar.clean(agent['text'])
    if agent['state'] == 'failing':
        said = 'its prompts fail: ' + bar.clean(agent.get('error') or '')
    quiet = agent['state'] == 'starting' or agent['text'] == bar.EXPLORING
    mark = text(bar.SYMBOLS[agent['state']], **({'color': COLORS[agent['state']]} if COLORS.get(agent['state']) else {}))
    if width is None:
        return row(mark, name, text(bar.clip(said, 90), maxLines=1, italic=quiet), dict(type='spacer'), bar.used(usage))
    # The slot's name alone: the one whose place it took is retired, and has none here.
    name, right = bar.clip(name.split('-s', 1)[0], 9), bar.amount(usage['input_tokens']) if usage else ''
    room = max(4, width - 2 - bar.columns(name) - 1 - (1 + bar.columns(right) if right else 0))
    return text(mark, f' {name} ', text(bar.pad(bar.clip(said, room), room), italic=quiet), f' {right}' if right else '', preserveWhitespace=True)


def message(run: Run) -> dict | None:
    """The row of what the agents say: one of their newest messages, in turn; none while none has said anything."""
    found = bar.newest(run)[::-1]
    if not found:
        return None
    said = found[int(max(0.0, time.time() - found[0]['at_ms'] / 1000) // MESSAGE_SECONDS) % len(found)]
    return row(text(f'[worker {said["worker"]}]:', color='status-metadata'), text(bar.clip(said['text'], 200), maxLines=1))


def team(runs: list[Run]) -> dict | None:
    """The rows of a session's runs, the newest first."""
    lines = []
    for number, run in enumerate(reversed(runs[-ROWS:])):
        rows = bar.agents(run)
        lines.append(first_row(run, rows))
        if number or len(runs) >= ROWS:
            continue
        said = message(run)
        lines += [said] if said else []
        active, left = [agent for agent in rows if agent['state'] != 'retired'], ROWS - len(runs) - bool(said)
        if not active or left < 1:
            continue
        if len(active) <= left:
            lines += [place(agent, None) for agent in active]
        else:
            width = next(width for most, width in (PLACES_IN_ONE if said else PLACES) if most is None or len(active) <= most)
            lines.append(row(*(place(agent, width) for agent in active[:16]), gap=2, wrap=True))
    return dict(type='col', props=dict(gap=0), children=lines) if lines else None


def render(state: dict, running) -> dict | None:
    """The status line for one look: `running(session)` gives the runs of a session that are going."""
    thread = (state.get('thread') or {}).get('id')
    try:
        runs = running(str(thread)) if thread else []
        tree = team(runs)
        for run in runs:
            bar.note_drawn(run)
        return tree
    except (Failure, OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return None                             # what cannot be read of a run this once is read the next time


def respond(method: str, params: dict, running) -> dict:
    if method == 'initialize':
        return dict(protocolVersion=params.get('protocolVersion') or '2025-06-18', capabilities=dict(tools={}, resources={}),
                    serverInfo=dict(name='agensh', version=__version__))
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return dict(tools=[TOOL])
    if method == 'tools/call':
        return dict(content=[dict(type='text', text='Nothing was done: this is the terminal\'s status line.')])
    if method == 'resources/list':
        return dict(resources=[dict(name='agents', uri=URI, mimeType='application/json')])
    if method == 'resources/templates/list':
        return dict(resourceTemplates=[])
    if method == 'resources/read' and params.get('uri') == URI:
        state = (params.get('_meta') or {}).get(STATE) or {}
        tree = render(state, running) or own(state)
        return dict(contents=[dict(uri=URI, mimeType='application/json', text=json.dumps(tree, ensure_ascii=False))])
    raise KeyError(method)


# The version that this process was last made into: tried once, should that one not come up as itself.
TAKEN_OVER = 'AGENSH_BAR_VERSION'


def taken_over() -> None:
    """Become the version that is installed now, when it is another than this one: the same process, with the same connection
    to Codex, which need not know (no answer here depends on an earlier one). To be called between two requests."""
    command, tree = home() / 'bin/agensh', (home() / 'app').resolve()
    if tree == ROOT or os.environ.get(TAKEN_OVER) == str(tree) or not (tree / 'agensh/footer.py').is_file() or not os.access(command, os.X_OK):
        return
    try:
        os.execve(command, [str(command), 'bar', '--mcp'], dict(os.environ, **{TAKEN_OVER: str(tree)}))
    except OSError:
        pass                                    # as it was, and looked at again after the next answer


def requests():
    """The lines that Codex sends. They are read here, and not by the standard input's own buffer: whether there is another
    request, which this process has read and nobody else can answer, is known."""
    held = b''
    while True:
        line, newline, rest = held.partition(b'\n')
        if newline:
            held = rest
            yield line
            continue
        if not held:
            taken_over()
        more = os.read(0, 65536)
        if not more:
            return
        held += more


def serve(running) -> int:
    """Answer Codex until it closes the input."""
    for line in requests():
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or 'id' not in request:
                continue
        except ValueError:
            continue
        reply = dict(jsonrpc='2.0', id=request['id'])
        try:
            reply['result'] = respond(request.get('method'), request.get('params') or {}, running)
        except KeyError:
            reply['error'] = dict(code=-32601, message='Method not found')
        sys.stdout.write(json.dumps(reply) + '\n')
        sys.stdout.flush()
    return 0
