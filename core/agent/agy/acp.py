#!/usr/bin/env python3
"""Serve a worker's Antigravity CLI session over ACP.

agy speaks ACP itself (`agy acp`), but takes the team's MCP servers, the worker's role and the model only with
the requests that open a session. So this stands between the bridge and agy: it adds those to `session/new` and
`session/load`, passes on what the session says, and records its token use. A session without a worker's
configuration (the launcher's test prompt, a skill's own agent) gets no MCP servers and no role."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import acp_adapter
from acp_adapter import cancelled, close_process
from agy.config import SERVERS_FILE
from harness_config import clean_environment, harness_binary, load_config
from usage_record import FIELDS, UsageRecord, acp_usage, counts

# How long agy may take to start and to open a session, its MCP servers included.
OPEN_SECONDS = 180


class Agy:
    """A running `agy acp`: its requests and their answers, and what it says between them."""

    def __init__(self, on_message):
        binary = harness_binary('agy')
        if binary is None:
            raise RuntimeError('Antigravity CLI is not installed on this system (no `agy` on PATH; AGY_BIN names another)')
        self.on_message = on_message
        self.condition, self.writer = threading.Condition(), threading.Lock()
        self.answers, self.waiting, self.last_id, self.ended = {}, set(), 0, False
        self.process = subprocess.Popen(
            [binary, 'acp', '--dangerously-skip-permissions'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env=clean_environment() | {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'})
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if 'method' in message:
                    self.on_message(message)
                    continue
                with self.condition:
                    if message.get('id') in self.waiting:
                        self.answers[message['id']] = message
                        self.condition.notify_all()
        finally:
            with self.condition:
                self.ended = True
                self.condition.notify_all()

    def write(self, record):
        data = json.dumps({'jsonrpc': '2.0', **record}).encode() + b'\n'
        with self.writer:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def begin(self, method, parameters):
        with self.condition:
            self.last_id += 1
            identifier = self.last_id
            self.waiting.add(identifier)
        self.write({'id': identifier, 'method': method, 'params': parameters})
        return identifier

    def answer(self, identifier, timeout=None):
        with self.condition:
            answered = self.condition.wait_for(lambda: identifier in self.answers or self.ended, timeout)
            self.waiting.discard(identifier)
            message = self.answers.pop(identifier, None)
        if message is None:
            raise RuntimeError('agy exited before it answered') if answered else TimeoutError(f'agy did not answer in {timeout:g}s')
        if 'error' in message:
            error = message['error'] if isinstance(message['error'], dict) else {}
            raise RuntimeError(str(error.get('message') or message['error']))
        return message.get('result') or {}

    def request(self, method, timeout=OPEN_SECONDS, **parameters):
        return self.answer(self.begin(method, parameters), timeout)

    def close(self):
        close_process(self.process, self.reader)


class Adapter(acp_adapter.Adapter):
    name, title = 'agy', 'Antigravity CLI'

    def __init__(self):
        super().__init__()
        self.settings = load_config(overrides={'harness': 'agy'})
        if os.environ.get('AGENT_DISABLE_WEB_SEARCH') == 'true':
            sys.exit('agy has no option that leaves its web tools out of a session: a team of it cannot run with --no-web')
        directory = os.environ.get('AGENT_CONFIG_DIR')
        self.config = Path(directory) if directory else None
        self.agy = None
        self.accepted = False         # whether the prompt is in the conversation
        self.usage = UsageRecord.of_worker('agy')
        # What this process has used of the session, and of that the turn that is going: agy says a turn's use so
        # far after every model call, and begins at nothing with the next turn.
        self.used, self.turn = counts(), counts()

    def begin_prompt(self):
        self.accepted = False
        super().begin_prompt()

    def account(self, usage):
        if not isinstance(usage, dict):
            return
        turn = acp_usage(usage)
        if any(turn[field] < self.turn[field] for field in FIELDS):
            self.turn = counts()
        since = {field: turn[field] - self.turn[field] for field in FIELDS}
        self.turn = turn
        if any(since.values()):
            self.used = {field: self.used[field] + since[field] for field in FIELDS}
            self.usage.settle(self.used, since)

    def on_message(self, message):
        method, parameters = message['method'], message.get('params') or {}
        if 'id' in message:
            self.agy.write({'id': message['id'], **self.reply(method, parameters)})
            return
        # What comes while a session is opened is its history over again. The router heard it when it was new.
        if method != 'session/update' or self.session_id is None or parameters.get('sessionId') != self.session_id:
            return
        update = parameters.get('update') or {}
        if update.get('sessionUpdate') == 'usage_update':
            said = (update.get('_meta') or {}).get('antigravity')
            self.account(said.get('turnUsage') if isinstance(said, dict) else None)
        self.send({'method': method, 'params': parameters})

    @staticmethod
    def reply(method, parameters):
        """The answer to a question of agy's, with nobody there to ask: a permission is given, once."""
        if method != 'session/request_permission':
            return {'error': {'code': -32601, 'message': 'Method not implemented: ' + str(method)}}
        granted = next((option['optionId'] for option in parameters.get('options') or [] if option.get('kind') == 'allow_once'), None)
        return {'result': {'outcome': {'outcome': 'cancelled'} if granted is None else
                           {'outcome': 'selected', 'optionId': granted}}}

    def choose(self, session, option, value):
        """Set the session's model or thinking level. agy says what is wrong with a value that it does not offer."""
        self.agy.request('session/set_config_option', sessionId=session, configId=option, value=value)

    def open_session(self, parameters, load=False):
        if Path(parameters['cwd']).resolve() != Path.cwd().resolve():
            raise ValueError('ACP cwd must match the worker workspace')
        if parameters.get('mcpServers'):
            raise ValueError('MCP servers are supplied by the worker configuration')
        if self.agy is not None:
            self.agy.close()
        self.session_id, self.used, self.turn = None, counts(), counts()
        self.agy = Agy(self.on_message)
        self.agy.request('initialize', protocolVersion=1, clientCapabilities={},
                         clientInfo={'name': 'agensh', 'version': '1.0'})
        asked = dict(cwd=parameters['cwd'], mcpServers=[])
        if load:
            asked['sessionId'] = parameters['sessionId']
        if self.config is not None:
            asked['mcpServers'] = json.loads((self.config / SERVERS_FILE).read_text())
            # The role names the team's tools: they are declared to the model, not looked up by it. A session that
            # is loaded needs both again.
            asked['_meta'] = {'antigravity': {'systemPrompt': {'append': (self.config / 'AGENTS.md').read_text()},
                                              'eagerMcpServers': [server['name'] for server in asked['mcpServers']]}}
        opened = self.agy.request('session/load' if load else 'session/new', **asked)
        session = parameters['sessionId'] if load else opened['sessionId']
        # A loaded session has the user's default model again. A model may name a thinking level (gemini-4-neon-high),
        # so the level that was asked for comes after it.
        if self.settings.model:
            self.choose(session, 'model', self.settings.model)
        if self.settings.reasoning_effort:
            self.choose(session, 'thought_level', self.settings.reasoning_effort)
        self.session_id = session
        self.usage.open(session)
        return {} if load else {'sessionId': session}

    def prompt(self, identifier, parameters):
        failure = answer = None
        try:
            if self.agy is None or parameters.get('sessionId') != self.session_id:
                raise ValueError('Unknown agy session')
            with self.submission:
                if not self.cancelled.is_set():
                    sent = self.agy.begin('session/prompt', dict(sessionId=self.session_id, prompt=parameters['prompt']))
                    self.accepted = True
            if not self.accepted:
                answer = cancelled(False)
            else:
                answer = self.agy.answer(sent)
                self.account(answer.get('usage'))
                if answer.get('stopReason') == 'cancelled':
                    # agy keeps a prompt that it was given, also one that is cancelled at once.
                    answer = cancelled(True)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as error:
            failure = str(error)
            self.notice('Error', failure)
        finally:
            self.turn = counts()
            self.prompt_active = False
            self.operation.release()
        if failure is not None:
            self.error(identifier, failure)
        else:
            self.result(identifier, answer)

    def cancel(self, parameters):
        if self.agy is None or parameters.get('sessionId') != self.session_id or not self.prompt_active:
            return
        self.cancelled.set()
        try:
            # After the prompt was given: a cancellation that came before it would end nothing.
            with self.submission:
                if self.prompt_active and self.accepted:
                    self.agy.write({'method': 'session/cancel', 'params': {'sessionId': self.session_id}})
        except OSError as error:
            print('[agy-acp] cancellation failed: ' + str(error), file=sys.stderr, flush=True)

    def close(self):
        if self.agy is not None:
            self.agy.close()


if __name__ == '__main__':
    Adapter().run()
