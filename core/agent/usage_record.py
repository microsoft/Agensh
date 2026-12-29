"""A worker's token use, as its harness reports it.

What the model calls of a worker's sessions used is recorded here, in one small file in the worker
generation's archive, by the harness's adapter (claude/acp.py, codex/acp.py) or, for a harness that speaks
ACP itself and says its use there (Copilot), by the worker's bridge (acp_bridge.py):

    <trajectories>/<worker>/<generation>/usage.json
        {"harness": ..., "account": ..., "at_ms": ...,
         "input_tokens": ..., "cached_input_tokens": ..., "cache_creation_input_tokens": ...,
         "output_tokens": ..., "reasoning_tokens": ...,
         "sessions": {<native session>: {the same five counts}}}

`input_tokens` is every input token, the ones read from the cache and written to it included (as the model
proxy's ledger counts them, core/proxy/usage_meter.py); `cached_input_tokens` and
`cache_creation_input_tokens` say how many of them those were. The launcher shows the counts beside the
worker (`agensh status`, `agensh watch`: agensh/bar.py).

A harness reports its use in one of these ways, and a record takes each:

    settle(totals, since)      the running totals of the native session, as the harness keeps them (Claude
                               Code's `modelUsage` with every turn's result; Codex's
                               `thread/tokenUsage/updated`, which also says what the last call used; Pi's
                               calls, which its adapter adds up)
    begin(usage), update(usage)   one model call as it streams (Claude Code), counted at once, until the
                               session's next totals take its place
    advance(totals, native)    the totals the harness's process keeps of a session since the process
                               began, said with the answer to every prompt (Copilot's `usage` there; they
                               begin at nothing also for a session the process loads)
    aside(usage, call)         one model call of a sub-agent of the session (Claude Code), counted until the
                               session's next totals, which hold it
    other(totals, native)      the running totals of a session beside the one that is served (a sub-agent of
                               Codex's is a thread of its own)
    called(used, native)       one model call of such a process as the harness's own log of the session has it,
                               at once (SessionLog: Copilot's, whose prompts may last for hours). The calls and
                               the totals are two counts of the same use, and the larger one stands: a call
                               counts once, whichever of them has it first

A native session may be resumed by a new process of the harness (a reconnect), whose totals then go on
from the session's (Claude Code restores them with the session) or begin at nothing again, and lack a turn
that was cut short before. So where totals say less than what is counted already, the difference stays
counted under them from then on: a session's counts never go down, and no call is counted twice.
Outside a worker's session (a skill's own agent, the launcher's test prompt) nothing is recorded.
"""

from datetime import datetime, timezone
import collections
import json
import os
from pathlib import Path
import re
import time
import uuid

from harness_config import native_sessions

FIELDS = ('input_tokens', 'cached_input_tokens', 'cache_creation_input_tokens', 'output_tokens', 'reasoning_tokens')
FILE = 'usage.json'
WRITE_SECONDS = 2.0


def number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def counts(values=None):
    values = values if isinstance(values, dict) else {}
    return {field: number(values.get(field)) for field in FIELDS}


def messages_usage(usage):
    """The counts of an Anthropic Messages `usage` object, whose input leaves out what was read from the
    cache and what was written to it."""
    usage = usage if isinstance(usage, dict) else {}
    read, written = number(usage.get('cache_read_input_tokens')), number(usage.get('cache_creation_input_tokens'))
    details = usage.get('output_tokens_details')
    return counts(dict(input_tokens=number(usage.get('input_tokens')) + read + written, cached_input_tokens=read,
                       cache_creation_input_tokens=written, output_tokens=number(usage.get('output_tokens')),
                       reasoning_tokens=details.get('thinking_tokens') if isinstance(details, dict) else 0))


def claude_totals(model_usage):
    """The counts of Claude Code's `modelUsage` (a result event's): every model's, added up."""
    total = counts()
    for usage in (model_usage if isinstance(model_usage, dict) else {}).values():
        if not isinstance(usage, dict):
            continue
        read, written = number(usage.get('cacheReadInputTokens')), number(usage.get('cacheCreationInputTokens'))
        total['input_tokens'] += number(usage.get('inputTokens')) + read + written
        total['cached_input_tokens'] += read
        total['cache_creation_input_tokens'] += written
        total['output_tokens'] += number(usage.get('outputTokens'))
        total['reasoning_tokens'] += number(usage.get('thinkingTokens'))
    return total


def codex_totals(breakdown):
    """The counts of a Codex `TokenUsageBreakdown` (thread/tokenUsage/updated: tokenUsage.total and .last):
    its input counts the cached tokens, its output the reasoning."""
    breakdown = breakdown if isinstance(breakdown, dict) else {}
    return counts(dict(
        input_tokens=breakdown.get('inputTokens'), cached_input_tokens=breakdown.get('cachedInputTokens'),
        cache_creation_input_tokens=breakdown.get('cacheWriteInputTokens'),
        output_tokens=breakdown.get('outputTokens'), reasoning_tokens=breakdown.get('reasoningOutputTokens')))


def pi_usage(usage):
    """The counts of a Pi `usage`, whose input leaves out what was read from the cache and written to it."""
    usage = usage if isinstance(usage, dict) else {}
    read, written = number(usage.get('cacheRead')), number(usage.get('cacheWrite'))
    return counts(dict(input_tokens=number(usage.get('input')) + read + written, cached_input_tokens=read,
                       cache_creation_input_tokens=written, output_tokens=usage.get('output'),
                       reasoning_tokens=usage.get('reasoning')))


def acp_usage(usage):
    """The counts of ACP's `usage` (in the answer to session/prompt). Copilot's input counts the tokens read
    from the cache; an agent's whose input does not is told by there being more of those than of input, or
    by a total that counts them beside it."""
    usage = usage if isinstance(usage, dict) else {}
    given, output = number(usage.get('inputTokens')), number(usage.get('outputTokens'))
    read, written = number(usage.get('cachedReadTokens')), number(usage.get('cachedWriteTokens'))
    beside = read + written > 0 and (read + written > given
                                     or number(usage.get('totalTokens')) >= given + output + read + written)
    return counts(dict(input_tokens=given + (read + written if beside else 0), cached_input_tokens=read,
                       cache_creation_input_tokens=written, output_tokens=output,
                       reasoning_tokens=number(usage.get('thoughtTokens'))))


class UsageRecord:
    def __init__(self, path=None, harness=None, account=None):
        """`path` is the generation's usage file; without one, nothing is recorded."""
        self.path = Path(path) if path else None
        self.harness, self.account = harness, account
        self.sessions = {}                      # native session -> its totals, as far as they are known
        self.native = None                      # the native session this process serves now
        self.offset = counts()                  # what the harness's totals of it lack: they count on top of it
        self.live = counts()                    # the calls counted since the session's last totals
        self.asides = {}                        # the same of its sub-agents' calls: call -> its counts
        self.settled = set()                    # the sub-agents' calls that totals have come after
        self.heard = None                       # the totals and the last call of the newest notification that says both
        self.call = None                        # the call that is streaming now
        self.floor = counts()                   # what the file held: the counts never go below it
        self.process = {}                       # native session -> what this process has used of it (`of`)
        self.written = None
        if self.path is None:
            return
        try:
            # What a process that was stopped while it wrote left behind.
            for left in self.path.parent.glob(f'.{FILE}.*.part'):
                left.unlink()
            held = json.loads(self.path.read_text())
            self.floor = counts(held)
            self.sessions = {str(native): counts(values) for native, values in (held.get('sessions') or {}).items()}
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    @classmethod
    def of_worker(cls, harness, environ=None):
        """The record of the worker generation this process serves, from what its bridge gave it
        (acp_bridge.py): none outside a worker's session."""
        env = os.environ if environ is None else environ
        archive, generation = env.get('ACP_TRAJECTORY_DIR'), env.get('ACP_TURN_ID')
        if not archive or not generation or '/' in generation or generation in ('.', '..'):
            return cls(harness=harness)
        directory = Path(archive) / generation
        return cls(directory / FILE if directory.is_dir() else None, harness, env.get('WORKER_ACCOUNT'))

    def totals(self):
        total = counts()
        for values in (*self.sessions.values(), self.live, *self.asides.values()):
            for field in FIELDS:
                total[field] += values[field]
        return {field: max(total[field], self.floor[field]) for field in FIELDS}

    # ---- what a harness reports
    def open(self, native):
        """This process serves the native session `native` from here on (a new one, or one it resumes)."""
        self.fold()
        self.native, self.offset, self.heard = str(native), counts(), None

    def fold(self):
        """Count what streamed since the session's last totals as the session's own."""
        if self.native is not None:
            self.sessions.update(self.with_calls())
        self.live, self.asides, self.call = counts(), {}, None

    def with_calls(self):
        """The served session's counts with those of the calls since its last totals; nothing without any."""
        calls = [values for values in (self.live, *self.asides.values()) if any(values.values())]
        held = self.sessions.get(self.native) or counts()
        return {self.native: {field: held[field] + sum(values[field] for values in calls) for field in FIELDS}} if calls else {}

    def settle(self, totals, since=None):
        """The harness's running totals of the session: they stand for every call of it so far. `since` is
        what was used since the totals before, for a harness that says so and whose calls are not counted as
        they stream."""
        totals = counts(totals)
        if self.native is None or not any(totals.values()):
            return
        held, value = self.sessions.get(self.native) or counts(), {}
        if since is not None:
            # A notification that came twice, or the first of a process that has resumed the session, which
            # repeats what the session had used before: nothing new was used.
            heard, self.heard = self.heard, (totals, counts(since))
            replayed = (heard is None and all(totals[field] <= held[field] for field in FIELDS)
                        and (totals == held or totals != self.heard[1]))
            if heard == self.heard or replayed:
                return
            if not any(self.live.values()):
                self.live = counts(since)
        for field in FIELDS:
            counted, said = held[field] + self.live[field], totals[field] + self.offset[field]
            if said < counted:
                # The totals lack what is counted here: the session's earlier use (totals that began at
                # nothing with this process), or a turn that was cut short before the session was resumed.
                self.offset[field] += counted - said
            value[field] = max(said, counted)
        self.sessions[self.native] = value
        self.settled.update(self.asides)
        self.live, self.asides, self.call = counts(), {}, None
        self.write(force=True)

    def of(self, native):
        """What the harness's running process has used of the session `native`: what the session had before it,
        the totals it says, its calls as its log has them, and what is in no total of it."""
        if native not in self.process:
            self.process[native] = dict(before=self.sessions.get(native) or counts(), said=counts(), calls=counts(), beside=counts())
        return self.process[native]

    def count_process(self, native):
        now = self.process[native]
        self.sessions[native] = {field: now['before'][field] + max(now['said'][field], now['calls'][field]) + now['beside'][field]
                                 for field in FIELDS}
        self.write(force=True)

    def advance(self, totals, native):
        """The totals the harness's process keeps of the session `native` since the process began. Totals that
        are less than the last began anew, and are counted on top of what there is."""
        native, totals = str(native), counts(totals)
        now = self.of(native)
        if any(totals[field] < now['said'][field] for field in FIELDS):
            del self.process[native]
            now = self.of(native)
        now['said'] = totals
        self.count_process(native)

    def called(self, used, native, beside=False):
        """One model call of the session `native` that has ended. `beside`: the process's totals leave it out."""
        native, used = str(native), counts(used)
        if any(used.values()):
            now = self.of(native)['beside' if beside else 'calls']
            for field in FIELDS:
                now[field] += used[field]
            self.count_process(native)

    def aside(self, usage, call):
        """A model call of a sub-agent of the session's, as far as it is known."""
        if call in self.settled:
            return
        now, held = messages_usage(usage), self.asides.get(call) or counts()
        self.asides[call] = {field: max(now[field], held[field]) for field in FIELDS}
        self.write()

    def other(self, totals, native):
        """The running totals of a session that goes on beside the one this process serves."""
        totals, held = counts(totals), self.sessions.get(str(native)) or counts()
        self.sessions[str(native)] = {field: max(totals[field], held[field]) for field in FIELDS}
        self.write(force=True)

    def begin(self, usage):
        """A model call begins to stream, with what it has used so far (Messages: message_start)."""
        self.call = counts()
        self.count(usage)
        self.write()

    def update(self, usage):
        """The streaming call's use at its end (Messages: message_delta, whose counts are the call's own
        totals; a count that it leaves out stays as it was)."""
        if self.call is None:
            self.call = counts()
        self.count(usage)
        self.write(force=True)

    def count(self, usage):
        now = messages_usage(usage)
        for field in FIELDS:
            if now[field] > self.call[field]:
                self.live[field] += now[field] - self.call[field]
                self.call[field] = now[field]

    # ---- the file
    def write(self, force=False):
        if self.path is None:
            return
        now = time.monotonic()
        if not force and self.written is not None and now - self.written < WRITE_SECONDS:
            return
        self.written = now
        totals = self.floor = self.totals()
        sessions = dict(self.sessions, **(self.with_calls() if self.native is not None else {}))
        record = dict(harness=self.harness, account=self.account, at_ms=int(time.time() * 1000), **totals,
                      sessions=sessions)
        # Not a name the archive's check takes for a temporary file that was left (archive.py: *.tmp).
        temporary = self.path.with_name(f'.{FILE}.{uuid.uuid4().hex[:8]}.part')
        try:
            with temporary.open('w') as output:
                json.dump(record, output)
                output.flush()
                os.fchmod(output.fileno(), 0o600)
            os.replace(temporary, self.path)
        except OSError:
            # The count is for whoever watches the team: a worker does not stop for it.
            try:
                temporary.unlink()
            except OSError:
                pass


# How long Copilot may take to write into its log of a session what is in it.
LOG_DELAY = 0.4


class SessionLog:
    """Copilot's own log of a session (<COPILOT_HOME>/session-state/<session>/events.jsonl), read as it grows:
    a `session.usage_record` after every model call, and what a compaction of the context used, which is in no
    total Copilot says. The calls of the session's sub-agents are there as well, and in the totals. Only what
    was written after `since` (seconds since the epoch: when the harness's process was started) is counted: a
    session that is loaded has its earlier calls there too.

    `agent(id, works)`, when it is given, is told when a sub-agent of the session begins to work and when it is
    done: that is said nowhere else."""

    # A sub-agent that is given another message works again without having been started again, and what says
    # that it is done then is the notification its worker is woken with.
    AGENT_EVENTS = {'subagent.started': True, 'assistant.turn_start': True, 'subagent.completed': False,
                    'subagent.failed': False, 'system.notification': False}
    AGENT_LINE = re.compile(rb'"type":\s*"(?:' + b'|'.join(re.escape(kind.encode()) for kind in AGENT_EVENTS) + rb')"')

    def __init__(self, used, since, environ=None, agent=None):
        self.used, self.since, self.environ, self.agent = used, since, environ, agent
        self.prompts = collections.deque(maxlen=50)    # the latest prompts in the conversation: (when, text)
        self.places = {}                        # session -> how far its log is read
        self.seen = set()

    def read(self, native):
        """Count the calls the log of `native` has got since the last look."""
        for directory in native_sessions('copilot', [native], self.environ)[:1]:
            try:
                with (directory / 'events.jsonl').open('rb') as stream:
                    place = self.places.get(native, 0)
                    if stream.seek(0, os.SEEK_END) < place:
                        place = 0               # written anew: what is known of it is known by its id
                    stream.seek(place)
                    for line in stream:
                        if not line.endswith(b'\n'):
                            break               # still being written
                        place += len(line)
                        if b'"session.usage_record"' in line or b'"session.compaction_complete"' in line:
                            self.count(line, native)
                        elif b'"user.message"' in line:
                            self.prompt(line)
                        elif self.agent is not None and self.AGENT_LINE.search(line):
                            self.follow(line)
                    self.places[native] = place
            except OSError:
                pass  # not written yet, or gone: the totals still come with the answer

    def event(self, line):
        """An event of this process that was not looked at yet (its type, its data, all of it); None for another."""
        try:
            event = json.loads(line)
            kind, data, identifier = event['type'], event['data'], event['id']
            at = datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00')).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if at < self.since or identifier in self.seen or not isinstance(data, dict):
            return None
        self.seen.add(identifier)
        return kind, data, event

    def prompt(self, line):
        kind, data, event = self.event(line) or (None, None, None)
        if kind == 'user.message':
            self.prompts.append((event['timestamp'], data.get('content')))

    def has(self, native, text, since):
        """Whether a prompt that was sent at `since` is in the conversation. Copilot writes its log about a tenth of
        a second behind: one that was sent just now is waited for."""
        sent = datetime.fromtimestamp(since, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        while True:
            self.read(native)
            if any(at >= sent and said == text for at, said in self.prompts):
                return True
            if time.time() > since + LOG_DELAY:
                return False
            time.sleep(0.02)

    def follow(self, line):
        kind, data, event = self.event(line) or (None, None, None)
        if kind not in self.AGENT_EVENTS:
            return
        told = data.get('kind') if kind == 'system.notification' else None
        agent = told.get('agentId') if isinstance(told, dict) else event.get('agentId')
        if isinstance(agent, str) and agent:
            self.agent(agent, self.AGENT_EVENTS[kind])

    def count(self, line, native):
        kind, data, _ = self.event(line) or (None, {}, None)
        usage = {'session.usage_record': 'usage', 'session.compaction_complete': 'compactionTokensUsed'}.get(kind)
        usage = data.get(usage) if usage else None
        if not isinstance(usage, dict):
            return
        # Its input counts the tokens read from the cache and written to it.
        self.used.called(dict(input_tokens=usage.get('inputTokens'), cached_input_tokens=usage.get('cacheReadTokens'),
                             cache_creation_input_tokens=usage.get('cacheWriteTokens'), output_tokens=usage.get('outputTokens'),
                             reasoning_tokens=usage.get('reasoningTokens')), native, beside=kind != 'session.usage_record')
