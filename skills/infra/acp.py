"""A small client for the Agent Client Protocol, to give a skill's agent its prompts.

`command` is an ACP agent that speaks on its standard input and output: the adapter of the run's harness
(core/agent/<harness>/acp.py), started in the agent's directory `cwd`. The client opens one session and
sends one prompt at a time; the agent's last message is its answer.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time

from .host import Reply

PROTOCOL_VERSION = 1


class AcpError(Exception):
    pass


class AcpClient:
    def __init__(self, command, cwd, transcript=None, stderr=None, env=None):
        self.command, self.cwd, self.transcript, self.stderr_path = list(command), cwd, transcript, stderr
        self.env = env
        self.process = None
        self.session = None
        self.lock = threading.Lock()            # writes to the agent and request numbers
        self.transcript_lock = threading.Lock()
        self.condition = threading.Condition()
        self.replies = {}
        self.next_id = 0
        self.closed = False                     # the connection ended
        self.gone = False                       # ended for good (shut): no round starts it again
        self.message, self.last_message = [], ''

    # -- transport
    def start(self):
        # A fresh connection: nothing of an earlier one (its session, its replies, its end) carries over.
        with self.condition:
            self.closed, self.replies, self.session = False, {}, None
        stderr = open(self.stderr_path, 'ab') if self.stderr_path else subprocess.DEVNULL
        try:
            # In a session of its own, so that close() can stop the harness with the tools it left running.
            self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                                            cwd=self.cwd, env=self.env, start_new_session=True)
        finally:
            if self.stderr_path:
                stderr.close()
        threading.Thread(target=self.read, args=(self.process,), name='acp-reader', daemon=True).start()
        self.request('initialize', dict(protocolVersion=PROTOCOL_VERSION,
                                        clientCapabilities=dict(fs=dict(readTextFile=False, writeTextFile=False))), 120)
        reply = self.request('session/new', dict(cwd=self.cwd, mcpServers=[]), 180)
        self.session = reply.get('sessionId')
        if not self.session:
            raise AcpError('the harness opened no session')

    def record(self, direction, line):
        if self.transcript is not None:
            with self.transcript_lock, open(self.transcript, 'a') as output:
                output.write(json.dumps(dict(at_ms=int(time.time() * 1000), direction=direction,
                                             message=line)) + '\n')

    def send(self, message):
        line = json.dumps(dict(jsonrpc='2.0', **message), ensure_ascii=False)
        with self.lock:
            process = self.process
            if process is None:
                raise AcpError('the agent\'s connection ended')    # close() has put it away
            self.record('to_agent', message)
            try:
                process.stdin.write((line + '\n').encode())
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as error:
                raise AcpError(f'the agent\'s connection ended ({error})') from None

    def read(self, process):
        """Read one connection's messages until it ends. A connection that close() has put away, or that a
        new one has replaced, gives nothing more: neither its last messages nor its end are the new one's."""
        def line():
            try:
                return process.stdout.readline()
            except (OSError, ValueError):
                return b''  # close() closed the pipe under this reader

        try:
            for raw in iter(line, b''):
                if self.process is not process:
                    break
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                self.record('from_agent', message)
                try:
                    self.dispatch(message)
                except AcpError:
                    break  # an answer could not be sent: the connection is gone
        finally:
            with self.condition:
                if self.process is process:
                    self.closed = True
                self.condition.notify_all()

    def dispatch(self, message):
        if 'method' not in message and message.get('id') is not None:
            with self.condition:
                self.replies[message['id']] = message
                self.condition.notify_all()
        elif message.get('method') == 'session/request_permission' and message.get('id') is not None:
            # The agent works unattended: allow once when offered, else the first choice.
            params = message.get('params') if isinstance(message.get('params'), dict) else {}
            options = [o for o in params.get('options') or [] if isinstance(o, dict)]
            chosen = next((o.get('optionId') for o in options if o.get('kind') == 'allow_once'),
                          options[0].get('optionId') if options else '')
            self.send(dict(id=message['id'], result=dict(outcome=dict(outcome='selected', optionId=chosen))))
        elif message.get('method') == 'session/update':
            self.update((message.get('params') or {}).get('update') or {})
        elif message.get('id') is not None and 'method' in message:
            self.send(dict(id=message['id'], error=dict(code=-32601, message='not supported by this client')))

    def update(self, update):
        kind = update.get('sessionUpdate')
        if kind == 'agent_message_chunk':
            content = update.get('content') or {}
            if content.get('type') == 'text':
                self.message.append(content.get('text') or '')
        elif kind == 'tool_call':
            # What the agent says after its last tool call is its answer.
            self.keep_message()

    def keep_message(self):
        text = ''.join(self.message).strip()
        if text:
            self.last_message = text
        self.message = []

    def request(self, method, params, timeout):
        with self.lock:
            self.next_id += 1
            identifier = self.next_id
        self.send(dict(id=identifier, method=method, params=params))
        reply = self.wait(identifier, timeout)
        if reply is None:
            raise AcpError(f'{method} was not answered within {timeout:g} s')
        if 'error' in reply:
            raise AcpError(str((reply['error'] or {}).get('message') or reply['error']))
        return reply.get('result') or {}

    def wait(self, identifier, timeout):
        end = None if callable(timeout) else time.monotonic() + timeout
        with self.condition:
            while identifier not in self.replies:
                remaining = timeout() if end is None else end - time.monotonic()
                if self.closed or self.gone:
                    raise AcpError('the agent\'s connection ended')
                if remaining <= 0:
                    return None
                self.condition.wait(min(remaining, 0.5))
            return self.replies.pop(identifier)

    # -- rounds
    def prompt(self, text, timeout, grace=60):
        """One round: send the prompt, wait for the turn to end. Past `timeout` (seconds, or a function that says how
        many are left now) the turn is cancelled."""
        self.message, self.last_message, began = [], '', time.monotonic()
        if self.gone:
            return Reply('', False, 'the agent was ended with its run', 'error')
        try:
            if self.process is None or self.closed or not self.session:
                # Never started, its connection ended, or its start failed: a new one.
                self.close()
                self.start()
            with self.lock:
                self.next_id += 1
                identifier = self.next_id
            self.send(dict(id=identifier, method='session/prompt',
                           params=dict(sessionId=self.session, prompt=[dict(type='text', text=text)])))
            reply = self.wait(identifier, timeout)
            if reply is None:
                self.cancel()
                # The cancelled turn's own end is the round's end, when the harness reports it in time.
                ended = None
                try:
                    ended = self.wait(identifier, grace)
                except AcpError:
                    pass
                answer = self.answer()
                if ended is None:
                    # A turn that has not ended would put its words in the next round's answer: the next round
                    # starts on a new connection.
                    self.close()
                return Reply(answer, False, f'no result within {time.monotonic() - began:.0f} s', 'cancelled')
        except AcpError as error:
            if self.gone:
                self.close()    # one that a round started while it was being ended
            return Reply(self.answer(), False, str(error), 'error')
        if 'error' in reply:
            return Reply(self.answer(), False, str((reply['error'] or {}).get('message') or reply['error']), 'error')
        stop = (reply.get('result') or {}).get('stopReason')
        return Reply(self.answer(), stop == 'end_turn', None if stop == 'end_turn' else f'the turn ended with {stop}', stop)

    def answer(self):
        self.keep_message()
        return self.last_message

    def cancel(self):
        if self.process is not None and self.session:
            try:
                self.send(dict(method='session/cancel', params=dict(sessionId=self.session)))
            except AcpError:
                pass

    def shut(self):
        """End the agent for good (its run is ending): a round that waits for it has its answer at once, that
        there is none, and no later round starts it again."""
        self.gone = True
        self.close(grace=0.5)

    def close(self, grace=10):
        # Whoever waits for an answer of this connection is told now that it has ended: its reader may be busy.
        with self.condition:
            process, self.process, self.session, self.closed = self.process, None, None, True
            self.condition.notify_all()
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.stdout.close()
        except (OSError, ValueError):
            pass
