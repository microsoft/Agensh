#!/usr/bin/env python3
"""Expose native Claude Code stream-json sessions through Agensh's ACP interface."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from acp_adapter import INTERRUPT_GRACE, cancelled, prompt_follows
from config import MCP_FILE, SETTINGS_FILE, session_settings, tool_arguments, user_config_dir, worker_config_dir
from harness_config import clean_environment, harness_binary, load_config, own_tools
from usage_record import UsageRecord, claude_totals
from work import Work

# What Claude Code says, and exits, when the file of the session to resume holds no conversation (a worker that
# was stopped as its session began leaves such a file).
MISSING_SESSION = re.compile(r'no conversation found', re.I)


# What Claude Code says of itself in words of its own (`content`).
SAID = ('informational', 'model_fallback', 'model_refusal_fallback', 'model_refusal_no_fallback', 'model_consent_fallback')


def notice(event):
    """What Claude Code says of itself with an event: its level and the text; None when it is about something else."""
    kind, subtype = event.get('type'), event.get('subtype')
    if kind == 'rate_limit_event':
        limit = event.get('rate_limit_info') or {}
        if limit.get('status') in (None, 'allowed'):
            return None
        resets = time.strftime(', resets at %Y-%m-%d %H:%M UTC', time.gmtime(limit['resetsAt'])) if limit.get('resetsAt') else ''
        return 'Warning', f'the usage limit ({limit.get("rateLimitType") or "of the account"}): {limit["status"]}{resets}'
    if kind != 'system':
        return None
    if subtype == 'api_retry':
        return 'Warning', (f'a model call failed and is tried again in {event.get("retry_delay_ms", 0) / 1000:g} s '
                           f'({event.get("attempt")} of {event.get("max_retries")}): {event.get("error_status") or "no answer"} {event.get("error")}')
    if subtype == 'compact_boundary':
        return 'Info', 'the conversation was compacted'
    if subtype in SAID:
        return 'Info' if subtype == 'informational' and event.get('level') != 'warning' else 'Warning', event.get('content')
    if subtype == 'notification':
        return 'Info', event.get('text')
    return None


class Adapter:
    def __init__(self):
        self.process = None
        self.limited = None
        self.session_id = None
        self.writer = threading.Lock()
        self.native_writer = threading.Lock()
        self.operation = threading.Lock()
        self.submission = threading.Lock()
        self.finished = threading.Event()
        self.cancelled = threading.Event()
        self.active = False
        # Claude Code echoes a prompt (--replay-user-messages) before what it prints of the prompt's turn: what
        # comes until then belongs to a turn it started by itself, when a background Bash task ended.
        self.awaited = None
        self.turn_started = False
        # Whether this Claude Code echoes prompts at all (None until it has echoed one): with one that does not,
        # every event of a prompt's time is the prompt's.
        self.replaying = None
        # Whether this Claude Code can end a turn for a message it is given and says when it begins on one, whether
        # it has begun on the prompt (the echo comes only when the model answers, which may take minutes), and
        # whether a prompt follows the last cancellation at once (cancel), and so ends whatever goes on.
        self.sends_now = False
        self.begun = False
        self.followed = False
        self.supersedes = False
        self.last_error = None
        # That the session to resume is not there, in the words on which the router opens a new one. Claude Code
        # says it after the session was opened here, so the next prompt is told.
        self.unrestored = None
        self.prompt_thread = None
        self.reader = None
        self.closing = False
        self.work = Work(self.say_work)
        self.usage = UsageRecord.of_worker('claude')

    def account(self, event):
        """Count what an event says of the session's token use (usage_record.py). Every turn counts, the ones
        Claude Code starts by itself too."""
        try:
            if event.get('parent_tool_use_id'):
                message = event.get('message') if event.get('type') == 'assistant' else None
                if isinstance(message, dict):
                    self.usage.aside(message.get('usage'), message.get('id'))
            elif event.get('type') == 'stream_event':
                inner = event.get('event')
                if isinstance(inner, dict) and inner.get('type') == 'message_start':
                    message = inner.get('message')
                    self.usage.begin(message.get('usage') if isinstance(message, dict) else None)
                elif isinstance(inner, dict) and inner.get('type') == 'message_delta':
                    self.usage.update(inner.get('usage'))
            elif event.get('type') == 'result':
                self.usage.settle(claude_totals(event.get('modelUsage')))
        except (TypeError, AttributeError, ValueError):
            pass  # an event of a shape this does not know: the count misses it, the session goes on

    def send(self, message):
        with self.writer:
            sys.stdout.write(json.dumps({'jsonrpc': '2.0', **message}) + '\n')
            sys.stdout.flush()

    def result(self, identifier, data):
        self.send({'id': identifier, 'result': data})

    def error(self, identifier, text, code=-32603):
        self.send({'id': identifier, 'error': {'code': code, 'message': text}})

    def notice(self, level, text):
        """Something Claude Code says of itself, for the run's records (acp_events.py): `level` is Info, Warning or Error."""
        self.send({'method': '_agensh/notice', 'params': {'sessionId': self.session_id, 'text': f'{level}: {text}'}})

    def update(self, update):
        self.send({'method': 'session/update', 'params': {'sessionId': self.session_id, 'update': update}})

    def activity(self):
        self.update({'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': ''}})

    def say_work(self, work, calls=None):
        """Tell the bridge what goes on beside the prompts' turns (acp_events.py): the whole of it, each time it
        changes, and whose the tool calls there are (`calls`: id -> whether the worker's own). With the reduced
        set of tools there are no sub-agents to tell of."""
        if own_tools():
            self.send({'method': '_agensh/agents', 'params': {'sessionId': self.session_id, 'agents': [
                {'id': identifier, 'name': name} for identifier, name in work.items()], 'calls': calls or {}}})

    def write_native(self, value):
        with self.native_writer:
            if self.process is None or self.process.poll() is not None:
                raise RuntimeError('Claude Code has exited')
            self.process.stdin.write((json.dumps(value) + '\n').encode())
            self.process.stdin.flush()

    def start_native(self, resume=False):
        """Start the user's Claude Code for this session: its login, model and settings are the user's own;
        the team adds its tools, its MCP servers alone, its limits and, as part of the system prompt, the
        worker's role. A session without a worker's configuration (a skill's own agent) gets no MCP servers
        and no role."""
        settings = load_config(overrides={'harness': 'claude'})
        binary = harness_binary('claude')
        if binary is None:
            raise RuntimeError('Claude Code is not installed on this system (no `claude` on PATH; CLAUDE_BIN names another)')
        config = worker_config_dir()

        def configured(name, default):
            path = config / name if config is not None else None
            return str(path) if path is not None and path.is_file() else default

        command = [binary, '--print',
            '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
            '--include-partial-messages', '--replay-user-messages', '--permission-mode', 'bypassPermissions',
            *tool_arguments(), '--strict-mcp-config',
            '--mcp-config', configured(MCP_FILE, json.dumps({'mcpServers': {}})),
            '--settings', configured(SETTINGS_FILE, json.dumps(session_settings(settings)))]
        role = configured('AGENTS.md', None)
        if role is not None:
            command += ['--append-system-prompt-file', role]
        if settings.model:
            command += ['--model', settings.model]
        if settings.reasoning_effort:
            command += ['--effort', settings.reasoning_effort]
        command += ['--resume' if resume else '--session-id', self.session_id]
        self.process = subprocess.Popen(command, cwd=Path.cwd(), env=clean_environment(), stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=sys.stderr)
        self.reader = threading.Thread(target=self.read_native, daemon=True)
        self.reader.start()

    def read_native(self):
        try:
            for line in self.process.stdout:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # not an event of the stream: the stream goes on
                if not isinstance(event, dict):
                    continue
                self.account(event)
                try:
                    self.native_event(event)
                except (KeyError, TypeError, AttributeError) as error:
                    # An event of a shape this adapter does not know: it is passed over, and the session goes on.
                    print(f'[claude-acp] an event was not understood ({event.get("type")}): '
                          f'{type(error).__name__}: {error}', file=sys.stderr, flush=True)
        except (OSError, ValueError, RuntimeError) as error:
            self.last_error = str(error)
            self.finished.set()
        finally:
            if self.active and not self.finished.is_set():
                self.last_error = self.unrestored or 'Claude Code exited before the prompt completed'
                self.finished.set()
            elif not self.active and not self.closing and self.unrestored is None:
                self.exit_unread()

    def native_event(self, event):
        kind = event.get('type')
        errors = event.get('errors') if isinstance(event.get('errors'), list) else []
        said = notice(event)
        if said is not None and (kind != 'rate_limit_event' or said != self.limited):
            self.notice(*said)
        if kind == 'rate_limit_event':
            self.limited = said         # (it comes again with every change of what was used)
        if kind == 'system' and event.get('subtype') == 'init':
            if event.get('session_id') != self.session_id:
                raise RuntimeError('Claude Code did not restore the requested session')
            if event.get('permissionMode') not in (None, 'bypassPermissions'):
                raise RuntimeError('Claude Code does not let a worker use its tools without asking: its bypass mode is turned off '
                                   '(permissions.disableBypassPermissionsMode in one of its settings files)')
            self.sends_now = {'interrupt_send_now_v1', 'msg_lifecycle_v1'} <= set(event.get('capabilities') or [])
            if self.sends_now and self.active and self.supersedes and self.awaited is not None and not self.begun:
                # A turn begins, and not the prompt's: the news of a task that has ended goes before it.
                self.interrupt(send_now=True, message_uuid=self.awaited)
        if (kind == 'command_lifecycle' and event.get('state') == 'started' and self.active and not self.finished.is_set()
                and self.awaited is not None and event.get('command_uuid') == self.awaited):
            self.begun = True
            if os.environ.get('DIRECT_MESSAGES') == 'interrupt':
                # A first sign of life: the prompt is in the conversation.
                self.activity()
        # Before a prompt's turn has begun, and after its end, what comes is of a turn of Claude Code's own.
        prompted = self.active and not self.finished.is_set() and (self.turn_started or not self.replaying)
        self.work.follow(event, prompted)
        if kind == 'assistant' and (event.get('parent_tool_use_id') or not prompted):
            calls = [block['id'] for block in (event.get('message') or {}).get('content') or []
                     if isinstance(block, dict) and block.get('type') == 'tool_use']
            if calls:
                self.say_work(self.work.said, dict.fromkeys(calls, not event.get('parent_tool_use_id')))
        if kind == 'user' and event.get('isReplay'):
            self.replaying = True
            if self.active and self.awaited is not None and event.get('uuid') == self.awaited:
                self.turn_started = True
                if self.cancelled.is_set() and not self.finished.is_set():
                    # Cancelled while it waited behind Claude Code's own turn: interrupted as it starts.
                    self.interrupt()
            return
        if kind == 'result' and event.get('is_error'):
            missing = next((str(error) for error in errors if MISSING_SESSION.search(str(error))), None)
            if missing is not None:
                self.unrestored = 'Claude Code session is missing: ' + missing
        # A turn Claude Code started by itself is not the prompt's answer. It is work all the same, and shown as
        # activity: a worker at it is not idle. Not while a prompt waits behind it: the router takes an update
        # then to mean that the prompt is being worked on.
        if not prompted:
            if not self.active and kind in ('assistant', 'user', 'stream_event'):
                self.activity()
            return
        if event.get('parent_tool_use_id'):
            # What a sub-agent says and does is no answer, tool call or end of the worker's.
            self.activity()
            return
        if kind == 'result':
            # The end of a session that never began is no activity: the prompt was not worked on.
            if self.unrestored is None:
                self.activity()
            if event.get('is_error') or event.get('subtype') != 'success':
                self.last_error = (self.unrestored or '; '.join(str(error) for error in errors) or event.get('result')
                                   or 'Claude Code turn failed')
            models = event.get('modelUsage') if isinstance(event.get('modelUsage'), dict) else {}
            metrics = {model: {key: value for key, value in usage.items()
                       if key in ('contextWindow', 'maxOutputTokens', 'inputTokens', 'outputTokens')}
                       for model, usage in models.items() if isinstance(usage, dict)}
            print('[claude-acp] model usage ' + json.dumps(metrics), file=sys.stderr, flush=True)
            self.finished.set()
        elif kind == 'assistant':
            # (A call that failed for good comes as if the model had said it.)
            failed = event.get('error') and event.get('message', {}).get('model') == '<synthetic>'
            for block in event.get('message', {}).get('content', []):
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'text' and failed:
                    self.notice('Error', block.get('text'))
                elif block.get('type') == 'text':
                    self.update({'sessionUpdate': 'agent_message_chunk',
                                 'content': {'type': 'text', 'text': block.get('text', '')}})
                elif block.get('type') == 'tool_use':
                    self.update({'sessionUpdate': 'tool_call', 'toolCallId': block['id'],
                        'title': block['name'], 'kind': 'other', 'status': 'in_progress',
                        'rawInput': block.get('input', {})})
        elif kind == 'user':
            blocks = event.get('message', {}).get('content', [])
            if isinstance(blocks, list):
                for block in blocks:
                    if isinstance(block, dict) and block.get('type') == 'tool_result':
                        self.update({'sessionUpdate': 'tool_call_update',
                            'toolCallId': block['tool_use_id'],
                            'status': 'failed' if block.get('is_error') else 'completed',
                            'rawOutput': block.get('content')})
        else:
            # Streaming and retry events are activity, which the silence watchdog looks for
            # (skills/library/silence_watchdog.py).
            self.activity()

    def interrupt(self, **options):
        try:
            with self.submission:
                self.write_interrupt(**options)
        except (OSError, RuntimeError):
            self.finished.set()

    def write_interrupt(self, **options):
        self.write_native({'type': 'control_request', 'request_id': str(uuid.uuid4()),
                           'request': {'subtype': 'interrupt', **options}})

    def cancel(self, followed):
        """End the running prompt, and if the next one follows at once (`followed`) a turn of Claude Code's own too.
        Claude Code's interrupt ends the sub-agents in the background with the turn; a message that it is to take
        now ends the turn alone. So then the prompt is answered here, and the next one ends the turn."""
        self.followed = followed
        if self.active:
            self.cancelled.set()
        if followed and self.sends_now:
            self.finished.set()
        # A prompt still waiting behind a turn of Claude Code's own is interrupted when it starts.
        elif (self.active and (self.turn_started or not self.replaying)) or (followed and self.work.own_turn):
            self.interrupt()

    def exit_unread(self, why='Claude Code output is no longer read'):
        """Claude Code's output is no longer read (it ended, or its stream broke), or it does not end a turn: this
        adapter exits, so that the bridge ends the connection and the router's next one starts Claude Code again
        on the session."""
        print(f'[claude-acp] {why}; exiting so that the session is started again', file=sys.stderr, flush=True)
        os._exit(3)

    def close_native(self):
        if self.process is None:
            return
        self.closing = True
        try:
            self.process.stdin.close()
            self.process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.reader:
            self.reader.join(timeout=2)
        self.process.stdout.close()
        self.process = None
        self.closing = False

    def open_session(self, params, resume=False):
        if Path(params['cwd']).resolve() != Path.cwd().resolve():
            raise ValueError('ACP cwd must match the worker workspace')
        if params.get('mcpServers'):
            raise ValueError('MCP servers are supplied by the worker configuration')
        identifier = str(uuid.UUID(params['sessionId'])) if resume else str(uuid.uuid4())
        if resume and not list((user_config_dir() / 'projects').rglob(identifier + '.jsonl')):
            raise ValueError('Claude Code session is missing: ' + identifier)
        self.close_native()
        self.session_id, self.unrestored = identifier, None
        self.work = Work(self.say_work)
        self.usage.open(identifier)
        self.start_native(resume)
        return {} if resume else {'sessionId': identifier}

    def prompt(self, identifier, params):
        try:
            if params.get('sessionId') != self.session_id or self.process is None:
                raise ValueError('Unknown Claude Code session')
            blocks = params['prompt']
            if any(block.get('type') != 'text' for block in blocks):
                raise ValueError('This ACP adapter accepts text prompts only')
            given = time.monotonic()
            with self.submission:
                if self.cancelled.is_set():
                    self.finished.set()
                else:
                    self.awaited = str(uuid.uuid4())
                    try:
                        self.write_native({'type': 'user', 'uuid': self.awaited, 'session_id': self.session_id,
                            'parent_tool_use_id': None, 'message': {'role': 'user', 'content': blocks}})
                        if self.supersedes and self.sends_now:
                            self.write_interrupt(send_now=True, message_uuid=self.awaited)
                    except (OSError, RuntimeError):
                        # It has exited: the last of what it said, which may be why, is read first.
                        self.reader.join(timeout=5)
                        raise
            # A reader that stops without setting `finished` (it ends it when it stops in a prompt) must not
            # leave the prompt waiting for ever.
            while not self.finished.wait(5):
                if not self.reader.is_alive():
                    self.last_error = self.last_error or 'Claude Code output is no longer read'
                    break
                if self.supersedes and self.sends_now and not self.begun and time.monotonic() - given > INTERRUPT_GRACE:
                    self.exit_unread(f'the turn that a prompt was to end goes on after {INTERRUPT_GRACE:g}s')
            if self.last_error and not self.cancelled.is_set():
                raise RuntimeError(self.last_error)
            self.result(identifier, cancelled(self.awaited is not None) if self.cancelled.is_set() else {'stopReason': 'end_turn'})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as error:
            self.error(identifier, self.unrestored or str(error))
        finally:
            self.active = False
            self.operation.release()
            if self.reader is not None and not self.reader.is_alive() and not self.closing:
                self.exit_unread()

    def dispatch(self, message):
        identifier, method, params = message.get('id'), message.get('method'), message.get('params') or {}
        if method == 'session/cancel':
            if params.get('sessionId') == self.session_id:
                self.cancel(prompt_follows(params))
            return
        if 'id' not in message:
            return
        # A prompt is answered a moment before its operation is over, and the next may follow the answer at once.
        if not self.operation.acquire(timeout=1):
            self.error(identifier, 'Another ACP operation is active')
            return
        try:
            if method == 'initialize':
                self.result(identifier, {'protocolVersion': 1, 'agentCapabilities': {'loadSession': True},
                    'agentInfo': {'name': 'agensh-claude', 'version': '1.0'}})
            elif method in ('session/new', 'session/load'):
                self.result(identifier, self.open_session(params, method == 'session/load'))
            elif method == 'session/prompt':
                self.finished.clear();self.cancelled.clear();self.last_error = None
                self.awaited, self.turn_started, self.begun = None, False, False
                self.active = True
                self.supersedes, self.followed = self.followed, False
                self.prompt_thread = threading.Thread(target=self.prompt, args=(identifier, params), daemon=True)
                self.prompt_thread.start()
                return
            else:
                self.error(identifier, 'Method not implemented: ' + str(method), -32601)
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            self.error(identifier, str(error))
        self.operation.release()

    def run(self):
        try:
            for line in sys.stdin.buffer:
                try:
                    self.dispatch(json.loads(line))
                except (ValueError, AttributeError) as error:
                    self.error(None, str(error), -32700)
        finally:
            self.dispatch({'method': 'session/cancel', 'params': {'sessionId': self.session_id}})
            if self.prompt_thread:
                self.prompt_thread.join(timeout=8)
            self.close_native()


if __name__ == '__main__':
    Adapter().run()
