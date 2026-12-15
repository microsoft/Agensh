"""Report what a worker does, for harness skills.

The bridge sees every ACP message between the router and the harness. From them this module
derives the six events skills can be triggered by, and appends each as one JSON line to
`events.jsonl` beside the bridge's socket:

    session.begin   a worker generation starts            session.end   it ends (reason)
    turn.begin      a prompt reaches the harness          turn.end      its turn ends (stop)
    tool.begin      a tool call starts (tool, kind, call) tool.end      it ends (status)

Every line has seq, at_ms, agent, account and session. Any output of the harness also touches the
file `activity`, at most every few seconds, so that idleness can be told from a long quiet turn.

The directory belongs to the worker's user. Both files are opened without following links and
without waiting, and only as regular files, so a worker cannot make the bridge, which runs as root,
write anywhere else or stop. A write that fails loses that event only.
"""

import json
import os
import re
import stat
import threading
import time

ACTIVITY_SECONDS = 5
INPUT_CHARS = 2000
FINISHED = ('completed', 'failed')


class EventTap:
    def __init__(self, directory, agent, input_chars=INPUT_CHARS, clock=time.time):
        self.events = os.path.join(str(directory), 'events.jsonl')
        self.activity = os.path.join(str(directory), 'activity')
        self.agent, self.input_chars, self.clock = agent, input_chars, clock
        self.lock = threading.Lock()
        self.seq = 0
        self.account = self.session = None
        self.turns = 0
        self.prompts = {}       # request id -> turn number
        self.tools = {}         # tool call id -> its name
        self.touched = 0.0
        self.failed = 0         # events that could not be written
        self.loading = None     # the id of a session/load whose replayed history is not new work

    # ---- lifecycle
    def begin_session(self, session, account):
        with self.lock:
            self.session, self.account = session, account
            self.turns, self.prompts, self.tools = 0, {}, {}
        self.emit('session.begin')

    def resume_session(self, session, account):
        """A reconnect continues the generation: no new session, but the tap knows whose events these are."""
        with self.lock:
            self.session, self.account = session, account

    def end_session(self, reason):
        self.close_connection()
        self.emit('session.end', reason=reason)

    def close_connection(self):
        """The connection ended, and its harness with it: a turn that was running has ended, and a session that
        was being loaded will not be answered (the next connection's work is new work)."""
        with self.lock:
            pending, self.prompts, self.tools = sorted(self.prompts.values()), {}, {}
            self.loading = None
        for turn in pending:
            self.emit('turn.end', turn=turn, stop='interrupted')

    # ---- the two directions
    def to_harness(self, lines):
        for message in decoded(lines):
            if message.get('method') == 'session/load' and message.get('id') is not None:
                with self.lock:
                    self.loading = message['id']
            if message.get('method') == 'session/prompt' and message.get('id') is not None:
                with self.lock:
                    self.turns += 1
                    turn = self.prompts[message['id']] = self.turns
                self.emit('turn.begin', turn=turn)

    def from_harness(self, lines):
        self.touch()
        for message in decoded(line for line in lines if relevant(line)):
            if 'method' not in message and message.get('id') is not None:
                with self.lock:
                    if message['id'] == self.loading:
                        self.loading = None
                    turn = self.prompts.pop(message['id'], None)
                if turn is not None:
                    result = message.get('result')
                    stop = result.get('stopReason') if isinstance(result, dict) else None
                    self.emit('turn.end', turn=turn, stop=stop or 'error')
            elif message.get('method') == 'session/update' and self.loading is None:
                # While a loaded session replays its history, its tool calls are old ones.
                self.update((message.get('params') or {}).get('update') or {})

    def update(self, update):
        kind, call = update.get('sessionUpdate'), update.get('toolCallId')
        if not isinstance(call, str):
            return
        if kind == 'tool_call':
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
    def emit(self, event, **fields):
        with self.lock:
            self.seq += 1
            record = dict(seq=self.seq, at_ms=int(self.clock() * 1000), agent=self.agent, account=self.account,
                          session=self.session, event=event, **fields)
            line = (json.dumps(record, ensure_ascii=False) + '\n').encode()
            try:
                descriptor = open_regular(self.events, os.O_APPEND)
                try:
                    os.write(descriptor, line)
                finally:
                    os.close(descriptor)
            except OSError:
                # Never let reporting stop the worker. This event is lost (a full disk, say); the next
                # one is written again.
                self.failed += 1

    def touch(self):
        now = self.clock()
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
