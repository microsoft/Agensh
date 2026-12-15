#!/usr/bin/env python3
"""Expose native Claude Code stream-json sessions through Agensh's ACP interface."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

from config import TOOLS, config_dir, native_environment
from harness_config import load_config


class Adapter:
    def __init__(self):
        self.process = None
        self.session_id = None
        self.writer = threading.Lock()
        self.native_writer = threading.Lock()
        self.operation = threading.Lock()
        self.submission = threading.Lock()
        self.finished = threading.Event()
        self.cancelled = threading.Event()
        self.active = False
        # A prompt's turn begins where Claude Code echoes the prompt (--replay-user-messages): before that, what
        # it prints belongs to a turn it started on its own (a background Bash task ended) and is not the prompt's.
        self.awaited = None
        self.turn_started = False
        # Whether this Claude Code echoes prompts at all (None until it has echoed one): one that does not is read
        # as before, every event of a prompt's time its own.
        self.replaying = None
        self.last_error = None
        self.prompt_thread = None
        self.reader = None
        self.closing = False

    def send(self, message):
        with self.writer:
            sys.stdout.write(json.dumps({'jsonrpc': '2.0', **message}) + '\n')
            sys.stdout.flush()

    def result(self, identifier, data):
        self.send({'id': identifier, 'result': data})

    def error(self, identifier, text, code=-32603):
        self.send({'id': identifier, 'error': {'code': code, 'message': text}})

    def update(self, update):
        self.send({'method': 'session/update', 'params': {'sessionId': self.session_id, 'update': update}})

    def write_native(self, value):
        with self.native_writer:
            if self.process is None or self.process.poll() is not None:
                raise RuntimeError('Claude Code has exited')
            self.process.stdin.write((json.dumps(value) + '\n').encode())
            self.process.stdin.flush()

    def start_native(self, resume=False):
        settings = load_config()
        env = os.environ | native_environment(settings)
        for name in ('CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR',
                     'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'):
            env.pop(name, None)
        command = [os.environ.get('CLAUDE_BIN', '/usr/local/bin/claude-wrapped'), '--print',
            '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
            '--include-partial-messages', '--replay-user-messages', '--permission-mode', 'bypassPermissions',
            '--model', settings.model, '--effort', settings.reasoning_effort,
            '--tools', ','.join(TOOLS), '--strict-mcp-config',
            '--mcp-config', str(config_dir() / 'mcp.json'), '--settings', str(config_dir() / 'settings.json'),
            '--resume' if resume else '--session-id', self.session_id]
        self.process = subprocess.Popen(command, cwd=Path.cwd(), env=env, stdin=subprocess.PIPE,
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
                kind = event.get('type')
                if kind == 'system' and event.get('subtype') == 'init':
                    if event.get('session_id') != self.session_id:
                        raise RuntimeError('Claude Code did not restore the requested session')
                if kind == 'user' and event.get('isReplay'):
                    self.replaying = True
                    if self.active and event.get('uuid') == self.awaited:
                        self.turn_started = True
                        if self.cancelled.is_set():
                            # Cancelled while it waited behind Claude Code's own turn: interrupted as it starts.
                            self.interrupt()
                    continue
                # Claude Code starts a turn by itself when a background task ends; a prompt sent meanwhile waits
                # behind it. That turn, and what comes before the prompt's own, is not the prompt's answer.
                if not self.active or (self.replaying and not self.turn_started):
                    continue
                if kind == 'assistant':
                    for block in event.get('message', {}).get('content', []):
                        if block.get('type') == 'text':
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
                    # Native streaming and retry events are activity: whoever watches for a silent turn
                    # (the silence watchdog, skills/library/silence_watchdog.py) sees the harness at work.
                    self.update({'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': ''}})
                if kind == 'result':
                    if event.get('is_error') or event.get('subtype') != 'success':
                        self.last_error = '; '.join(str(error) for error in event.get('errors') or []) or event.get('result') or 'Claude Code turn failed'
                    metrics = {model: {key: value for key, value in usage.items()
                               if key in ('contextWindow', 'maxOutputTokens', 'inputTokens', 'outputTokens')}
                               for model, usage in event.get('modelUsage', {}).items() if isinstance(usage, dict)}
                    print('[claude-acp] model usage ' + json.dumps(metrics), file=sys.stderr, flush=True)
                    self.finished.set()
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            self.last_error = str(error)
            self.finished.set()
        finally:
            if self.active and not self.finished.is_set():
                self.last_error = 'Claude Code exited before the prompt completed'
                self.finished.set()
            elif not self.active and not self.closing:
                self.exit_unread()

    def interrupt(self):
        try:
            with self.submission:
                self.write_native({'type': 'control_request', 'request_id': str(uuid.uuid4()),
                                   'request': {'subtype': 'interrupt'}})
        except (OSError, RuntimeError):
            self.finished.set()

    def exit_unread(self):
        """Claude Code's output is no longer read (it ended, or its stream broke): this adapter exits, so that
        the bridge ends the connection and the router's next one starts Claude Code again on the session."""
        print('[claude-acp] Claude Code output is no longer read; exiting so that the session is started again',
              file=sys.stderr, flush=True)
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
        if resume and not list((config_dir() / 'projects').rglob(identifier + '.jsonl')):
            raise ValueError('Claude Code session is missing: ' + identifier)
        self.close_native()
        self.session_id = identifier
        self.start_native(resume)
        return {} if resume else {'sessionId': identifier}

    def prompt(self, identifier, params):
        try:
            if params.get('sessionId') != self.session_id or self.process is None:
                raise ValueError('Unknown Claude Code session')
            blocks = params['prompt']
            if any(block.get('type') != 'text' for block in blocks):
                raise ValueError('This ACP adapter accepts text prompts only')
            with self.submission:
                if self.cancelled.is_set():
                    self.finished.set()
                else:
                    self.awaited = str(uuid.uuid4())
                    self.write_native({'type': 'user', 'uuid': self.awaited, 'session_id': self.session_id,
                        'parent_tool_use_id': None, 'message': {'role': 'user', 'content': blocks}})
            # A reader that stops without setting `finished` (it ends it when it stops in a prompt) must not
            # leave the prompt waiting for ever.
            while not self.finished.wait(5):
                if not self.reader.is_alive():
                    self.last_error = self.last_error or 'Claude Code output is no longer read'
                    break
            if self.last_error and not self.cancelled.is_set():
                raise RuntimeError(self.last_error)
            self.result(identifier, {'stopReason': 'cancelled' if self.cancelled.is_set() else 'end_turn'})
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            self.error(identifier, str(error))
        finally:
            self.active = False
            self.operation.release()
            if self.reader is not None and not self.reader.is_alive() and not self.closing:
                self.exit_unread()

    def dispatch(self, message):
        identifier, method, params = message.get('id'), message.get('method'), message.get('params') or {}
        if method == 'session/cancel':
            if self.active and params.get('sessionId') == self.session_id:
                self.cancelled.set()
                # A prompt still waiting behind a turn of Claude Code's own is interrupted when it starts.
                if self.turn_started or not self.replaying:
                    self.interrupt()
            return
        if 'id' not in message:
            return
        if not self.operation.acquire(blocking=False):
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
                self.awaited, self.turn_started = None, False
                self.active = True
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
