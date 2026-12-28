"""The base of an ACP adapter for a harness that has no ACP of its own (codex/acp.py, pi/acp.py): the JSON-RPC stream
with the bridge, the order in which its requests are admitted, and stopping a native process."""

import json
import os
import subprocess
import sys
import threading

# How long a harness has to end a turn that was cancelled, before its connection is reset.
INTERRUPT_GRACE = float(os.environ.get('ACP_INTERRUPT_GRACE_SECONDS', '60'))


def prompt_follows(parameters):
    """Whether a cancellation makes way for a prompt that follows it at once (a message from the user): it ends a
    turn that the harness began by itself as well, and leaves what the worker has in the background at work."""
    meta = parameters.get('_meta')
    said = meta.get('agensh') if isinstance(meta, dict) else None
    return isinstance(said, dict) and bool(said.get('promptFollows'))


def cancelled(kept):
    """The answer to a prompt that was cancelled, with whether it is in the conversation all the same (one that is
    not is given again)."""
    return {'stopReason': 'cancelled', '_meta': {'agensh': {'kept': kept}}}


def close_process(process, reader):
    """Let a native process end at the close of its input; terminate, then kill, one that stays."""
    try:
        process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    reader.join(timeout=2)
    process.stdout.close()


class Adapter:
    """One native session, and one operation on it at a time. A harness gives its name as ACP
    reports it and as its messages spell it, and open_session, prompt, cancel and close."""
    name = title = None

    def __init__(self):
        self.session_id = None
        self.writer = threading.Lock()
        self.operation = threading.Lock()
        self.submission = threading.Lock()
        self.finished = threading.Event()
        self.cancelled = threading.Event()
        self.prompt_thread = None
        self.prompt_active = False
        self.last_error = None

    def send(self, record):
        with self.writer:
            sys.stdout.write(json.dumps({'jsonrpc': '2.0', **record}) + '\n')
            sys.stdout.flush()

    def result(self, identifier, result):
        self.send({'id': identifier, 'result': result})

    def error(self, identifier, message, code=-32603):
        self.send({'id': identifier, 'error': {'code': code, 'message': message}})

    def notice(self, level, text):
        """Something the harness says of itself, for the run's records (acp_events.py): `level` is Info, Warning or Error."""
        self.send({'method': '_agensh/notice', 'params': {'sessionId': self.session_id, 'text': f'{level}: {text}'}})

    def begin_prompt(self):
        self.finished.clear()
        self.cancelled.clear()
        self.last_error = None
        self.prompt_active = True

    def dispatch(self, message):
        identifier, method = message.get('id'), message.get('method')
        parameters = message.get('params') or {}
        if method == 'session/cancel':
            self.cancel(parameters)
            return
        if 'id' not in message:
            return
        if method == 'initialize':
            self.result(identifier, {'protocolVersion': 1, 'agentCapabilities': {'loadSession': True},
                                     'agentInfo': {'name': 'agensh-' + self.name, 'version': '1.0'}})
            return
        if not self.operation.acquire(blocking=False):
            self.error(identifier, f'A {self.title} operation is already in progress', -32600)
            return
        if method == 'session/prompt':
            self.begin_prompt()
            # The prompt releases the operation when its turn has ended.
            self.prompt_thread = threading.Thread(target=self.prompt, args=(identifier, parameters), daemon=True)
            self.prompt_thread.start()
            return
        try:
            if method in ('session/new', 'session/load'):
                self.result(identifier, self.open_session(parameters, load=method == 'session/load'))
            else:
                self.error(identifier, 'Method not implemented: ' + str(method), -32601)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as error:
            self.error(identifier, str(error))
        finally:
            self.operation.release()

    def run(self):
        try:
            for line in sys.stdin.buffer:
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError('Expected a JSON object')
                    self.dispatch(message)
                except ValueError as error:
                    self.error(None, str(error), -32700)
        finally:
            self.cancel({'sessionId': self.session_id})
            if self.prompt_thread is not None:
                self.prompt_thread.join(timeout=8)
            self.close()
