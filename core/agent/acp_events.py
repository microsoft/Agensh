"""Report what a worker does, for harness skills.

The bridge sees every ACP message between the router and the harness. From them this module
derives the events skills can be triggered by, and appends each as one JSON line to
`events.jsonl` beside the bridge's socket:

    session.begin   a worker generation starts            session.end   it ends (reason, more_work)
    session.error   a session could not be set up, opened or reloaded (error): the worker gets nothing done
    turn.begin      a prompt reaches the harness          turn.end      its turn ends (stop; error, for a
                                                                        prompt the harness failed)
    tool.begin      a tool call starts (tool, kind, call) tool.end      it ends (status)
    agent.begin     a sub-agent begins to work (call)     agent.end      it is done, also after its worker's turn

Every line has seq, at_ms, agent, account and session. Any output of the harness also touches the
file `activity`, at most every few seconds, so that idleness can be told from a long quiet turn.

What the worker says, the text a user of its session would read between its tool calls, goes to
`messages.jsonl`, one line for each message once it is whole (at_ms, account, text): the launcher shows the
team's newest (agensh/bar.py). Neither its thinking nor what its sub-agents say is among it, nor what the harness says
of itself (a call that it repeats, pictures that it left out, an error): that goes to `notices.jsonl`, in the same form.
Copilot says it among its model's messages, the team's own adapters by a message of their own (`_agensh/notice`).

A sub-agent calls the team's MCP tools as its worker does, and what reaches the worker with a tool's result
(mcp/notice_shim.cjs) is not for it. So where a worker has sub-agents, `callers.json` says which of the
latest tool calls were the worker's `own`, which its sub-agents' (`others`), and how many `agents` are at work.

The worker's own processes can write in that directory. The files are opened without following links
and without waiting, and only as regular files, so nothing a worker leaves there makes the bridge write
anywhere else or stop. A write that fails loses that event only.
"""

import collections
import json
import os
import re
import stat
import threading
import time

ACTIVITY_SECONDS = 5
CALLS_KEPT = 200
INPUT_CHARS = 2000
MESSAGE_CHARS = 20000
FINISHED = ('completed', 'failed')
# What Copilot itself says among its model's messages, which have a `messageId` where this has none.
NOTICE = re.compile(r'(?:Info|Warning|Error): ')
# No news: it says so in every session, of each tool that is kept from it.
EXCLUDED = 'Info: Unknown tool name in the tool excludedlist'


class EventTap:
    def __init__(self, directory, agent, input_chars=INPUT_CHARS, callers=False, notices=False):
        self.events = os.path.join(str(directory), 'events.jsonl')
        self.messages = os.path.join(str(directory), 'messages.jsonl')
        self.notices = os.path.join(str(directory), 'notices.jsonl')
        self.mixed = notices        # whether the harness's own notices are among the messages (NOTICE)
        self.saying, self.message = [], None    # the pieces of the message that is under way, and its id if it has one
        self.fault = None       # the harness's last notice of an error, while nothing of its model's has come after it
        self.faults = {}        # request id -> that, of a prompt whose turn ended with it (`answer`)
        self.activity = os.path.join(str(directory), 'activity')
        self.agent, self.input_chars = agent, input_chars
        self.lock = threading.Lock()
        self.seq = 0
        self.account = self.session = None
        self.turns = 0
        self.prompts = {}       # request id -> turn number
        self.tools = {}         # tool call id -> its name
        self.agents = set()     # the ids of the sub-agents that are at work
        self.callers = os.path.join(str(directory), 'callers.json') if callers else None
        self.calls = collections.deque(maxlen=CALLS_KEPT)    # (tool call id, whether it is the worker's own)
        self.touched = 0.0
        self.heard = time.time()    # when the harness last said something
        self.loading = None     # the id of a session/load whose replayed history is not new work
        self.opening = set()    # the ids of the requests that open or reload a session (session/new, session/load)

    # ---- lifecycle
    def begin_session(self, session, account):
        with self.lock:
            self.session, self.account = session, account
            self.turns, self.prompts, self.tools = 0, {}, {}
        self.emit('session.begin')

    def session_error(self, error):
        """A session of the worker could not be set up, opened or reloaded: the run's supervisor counts it as a
        turn that failed (agensh/supervisor.py)."""
        self.emit('session.error', error=str(error)[:500])

    def resume_session(self, session, account):
        """A reconnect continues the generation: no new session, but the tap knows whose events these are."""
        with self.lock:
            self.session, self.account = session, account

    def end_session(self, reason, **fields):
        """The generation ended; a retirement says whether its worker named more work (`more_work`)."""
        self.close_connection()
        self.emit('session.end', reason=reason, **fields)

    def close_connection(self):
        """The connection ended, and its harness with it: a turn that was running has ended, and a session that
        was being loaded will not be answered (the next connection's work is new work)."""
        self.said()
        with self.lock:
            pending, self.prompts, self.tools = sorted(self.prompts.values()), {}, {}
            self.loading = None
            self.opening = set()
            self.fault, self.faults = None, {}      # the next connection counts its requests from 0 again
            agents = sorted(self.agents)
        for agent in agents:
            self.agent_works(agent, False)
        for turn in pending:
            self.emit('turn.end', turn=turn, stop='interrupted')

    def agent_works(self, call, works):
        """The sub-agent `call` of the worker begins to work, or is done. Said again, it is no event."""
        with self.lock:
            if works == (call in self.agents):
                return
            (self.agents.add if works else self.agents.discard)(call)
        self.emit('agent.begin' if works else 'agent.end', call=call)
        self.publish_callers()

    def agents_now(self, said):
        """All that an adapter of the team's says is at work beside its worker's turn (`_agensh/agents`)."""
        now = {str(one['id']) for one in said if isinstance(one, dict) and one.get('id')} if isinstance(said, list) else set()
        with self.lock:
            before = set(self.agents)
        for call in sorted(before - now):
            self.agent_works(call, False)
        for call in sorted(now - before):
            self.agent_works(call, True)

    # ---- the two directions
    def to_harness(self, lines):
        for message in decoded(lines):
            if message.get('method') == 'session/load' and message.get('id') is not None:
                with self.lock:
                    self.loading = message['id']
            if message.get('method') in ('session/new', 'session/load') and message.get('id') is not None:
                with self.lock:
                    self.opening.add(message['id'])
            if message.get('method') == 'session/prompt' and message.get('id') is not None:
                with self.lock:
                    self.turns += 1
                    turn = self.prompts[message['id']] = self.turns
                    self.fault = None
                self.emit('turn.begin', turn=turn)

    def from_harness(self, lines):
        self.heard = time.time()
        self.touch()
        for message in decoded(line for line in lines if relevant(line) or self.hears(line)):
            if 'method' not in message and message.get('id') is not None:
                with self.lock:
                    if message['id'] == self.loading:
                        self.loading = None
                    turn = self.prompts.pop(message['id'], None)
                    opened = message['id'] in self.opening
                    self.opening.discard(message['id'])
                if opened and isinstance(message.get('error'), dict):
                    self.session_error(message['error'].get('message') or 'the harness did not open the session')
                if turn is not None:
                    self.said()
                    result = message.get('result')
                    stop = result.get('stopReason') if isinstance(result, dict) else None
                    fault = self.fault          # (the next prompt, on its way meanwhile, clears it)
                    if stop == 'end_turn' and fault:
                        self.faults[message['id']] = fault
                        self.emit('turn.end', turn=turn, stop='error', error=fault[:500])
                    elif stop:
                        self.emit('turn.end', turn=turn, stop=stop)
                    else:
                        # What the harness said (a usage limit, a login that has run out): the launcher says it
                        # when a team gets nothing done.
                        error = message.get('error')
                        said = error.get('message') if isinstance(error, dict) else None
                        self.emit('turn.end', turn=turn, stop='error',
                                  **({'error': str(said)[:500]} if said else {}))
            elif message.get('method') == AGENTS_METHOD:
                said = message.get('params') or {}
                self.agents_now(said.get('agents'))
                for call, own in (said.get('calls') or {}).items():
                    self.note_caller(call, own)
            elif message.get('method') == NOTICE_METHOD:
                self.notice((message.get('params') or {}).get('text') or '')
            elif message.get('method') == 'session/update' and self.loading is None:
                # While a loaded session replays its history, its tool calls are old ones.
                self.update((message.get('params') or {}).get('update') or {})

    def hears(self, line):
        """Whether a line has a piece of a message, or ends the one that is under way: the worker thinks again."""
        message, thought = (b'agent_message_chunk', b'agent_thought_chunk') if isinstance(line, bytes) else \
            ('agent_message_chunk', 'agent_thought_chunk')
        return message in line or bool(self.saying or self.fault) and thought in line

    def answer(self, line):
        """A line of the harness as the router gets it. A model call that fails for good (a usage limit, say) ends a
        prompt with an error in every harness but Copilot, which shows the error as a message and answers the prompt as
        one that is done: for the router that answer is an error too, and it goes on with the turn later."""
        if not self.faults or (UPDATE_BYTES if isinstance(line, bytes) else UPDATE).search(line):
            return line
        message = next(decoded([line]), {})
        fault = self.faults.pop(message.get('id'), None) if 'method' not in message else None
        return line if fault is None else json.dumps(dict(jsonrpc='2.0', id=message['id'], error=dict(code=-32603, message=fault))).encode()

    def say(self, update):
        """A piece of a message of the worker's."""
        content, name = update.get('content'), update.get('messageId')
        text = content.get('text') if isinstance(content, dict) else None
        if not isinstance(text, str) or not text or agent_of(update) is not None:
            return
        if self.mixed and name is None and NOTICE.match(text):
            if text.startswith('Error: '):
                self.fault = text.strip()
            if not text.startswith(EXCLUDED):
                self.notice(text)
            return
        self.fault = None
        if name != self.message:
            self.said()
        self.message = name
        self.saying.append(text)

    def notice(self, text):
        """Something that the harness says of itself."""
        self.append(self.notices, dict(at_ms=int(time.time() * 1000), account=self.account, text=str(text).strip()[:MESSAGE_CHARS]))

    def said(self):
        """The message that was under way is whole."""
        text, self.saying, self.message = ''.join(self.saying).strip(), [], None
        if text:
            self.append(self.messages, dict(at_ms=int(time.time() * 1000), account=self.account, text=text[:MESSAGE_CHARS]))

    def update(self, update):
        kind, call = update.get('sessionUpdate'), update.get('toolCallId')
        if kind == 'agent_message_chunk':
            self.say(update)
        elif kind == 'agent_thought_chunk':
            self.said()
            self.fault = None
        if not isinstance(call, str):
            return
        if self.callers is not None and kind == 'tool_call':
            agent = agent_of(update)
            self.note_caller(call, agent is None)
            if agent is not None:
                return      # a sub-agent's tool is no event of the worker's
        if kind == 'tool_call':
            self.said()
            self.fault = None
            name = str(update.get('title') or update.get('kind') or 'tool')[:200]
            with self.lock:
                known = call in self.tools
                self.tools[call] = name
            if not known:
                fields = dict(call=call, tool=name, kind=update.get('kind'))
                if self.input_chars and update.get('rawInput') is not None:
                    fields['input'] = json.dumps(update['rawInput'], ensure_ascii=False)[:self.input_chars]
                self.emit('tool.begin', **fields)
            # Some harnesses report a call that is already over in one message.
            if update.get('status') in FINISHED:
                self.finish(call, update['status'])
        elif kind == 'tool_call_update' and update.get('status') in FINISHED:
            self.finish(call, update['status'])

    def finish(self, call, status):
        with self.lock:
            name = self.tools.pop(call, None)
        if name is not None:
            self.emit('tool.end', call=call, tool=name, status=status)

    # ---- the files
    def note_caller(self, call, own):
        with self.lock:
            if (call, own) in self.calls:
                return
            self.calls.append((call, own))
        self.publish_callers()

    def publish_callers(self):
        if self.callers is None:
            return
        with self.lock:
            record = dict(agents=len(self.agents), own=[call for call, own in self.calls if own],
                          others=[call for call, own in self.calls if not own])
            temporary = f'{self.callers}.{os.getpid()}.tmp'
            try:
                # A name the worker's processes left there is taken away, never followed.
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644), 'w') as output:
                    json.dump(record, output)
                os.replace(temporary, self.callers)
            except OSError:
                pass

    def emit(self, event, **fields):
        with self.lock:
            self.seq += 1
            record = dict(seq=self.seq, at_ms=int(time.time() * 1000), agent=self.agent, account=self.account,
                          session=self.session, event=event, **fields)
            self.append(self.events, record)

    def append(self, path, record):
        line = (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8', 'replace')
        try:
            descriptor = open_regular(path, os.O_APPEND)
            try:
                os.write(descriptor, line)
            finally:
                os.close(descriptor)
        except OSError:
            # Reporting never stops the worker: on a full disk, say, this line is lost.
            pass

    def touch(self):
        now = time.time()
        if now - self.touched < ACTIVITY_SECONDS:
            return
        self.touched = now
        try:
            descriptor = open_regular(self.activity)
            try:
                os.utime(descriptor, (now, now))
            finally:
                os.close(descriptor)
        except OSError:
            pass


def agent_of(update):
    """The sub-agent that an update of the session is of, as Copilot and the team's own adapters say it; None for
    the worker itself."""
    meta = update.get('_meta')
    for name in ('github.com/copilot', 'agensh'):
        said = meta.get(name) if isinstance(meta, dict) else None
        if isinstance(said, dict) and said.get('agentId'):
            return str(said['agentId'])
    return None


def open_regular(path, flags=0):
    """A descriptor for writing the regular file at `path` in the worker's directory: never through a link,
    never a FIFO or a device (whose open or write could wait), created when missing."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | flags, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f'{path} is not a regular file')
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


UPDATE = re.compile(r'"method"\s*:\s*"session/update"')
UPDATE_BYTES = re.compile(UPDATE.pattern.encode())
# What the team's own adapters tell the bridge and the router: {"sessionId", "agents": [{"id",
# "name", "sessionId" of one that is a session of its own}], "calls": {the id of a tool call that no
# `tool_call` names: whether it is the worker's own}}.
AGENTS_METHOD = '_agensh/agents'
# And what a harness of theirs says of itself, in the form of Copilot's notices: {"sessionId", "text"}.
NOTICE_METHOD = '_agensh/notice'


def read_worker_file(path, limit=1 << 16):
    """A small regular file of the worker's directory, else None: never through a link, never a FIFO's
    wait, never more than `limit` bytes."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = os.read(descriptor, limit + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return data if len(data) <= limit else None


def relevant(line):
    """Whether a line from the harness can be a reply or a tool call: most are message chunks (session
    updates without a tool call), which are not worth decoding twice. A reply is relevant whatever its
    text holds."""
    update, tool = (UPDATE_BYTES, b'tool_call') if isinstance(line, bytes) else (UPDATE, 'tool_call')
    return not update.search(line) or tool in line


def decoded(lines):
    for line in lines:
        try:
            message = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(message, dict):
            yield message


def read_interrupt(directory, turn_id):
    """Whether the harness asked to end this generation's running turn (the file interrupt.json, removed
    once read). A request for another generation is dropped."""
    path = os.path.join(str(directory), 'interrupt.json')
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    data = b''
    try:
        # Only a regular file is a request; whatever else is at that name is taken away unread.
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            data = os.read(descriptor, 4096)
    except OSError:
        pass
    finally:
        os.close(descriptor)
        for remove in (os.unlink, os.rmdir):
            try:
                remove(path)
                break
            except OSError:
                pass
    try:
        return json.loads(data).get('turn_id') == turn_id
    except (ValueError, AttributeError):
        return False
