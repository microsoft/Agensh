#!/usr/bin/env python3
"""Adapt native Codex app-server threads and turns to Agensh's ACP clients.

The Codex is the user's own (its login, model provider and settings); the team adds its configuration as
overrides when the app-server starts (codex/config.py) and the worker's role as the thread's developer
instructions. A session without a worker's configuration (a skill's own agent) gets no MCP servers and no
role."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import acp_adapter
from acp_adapter import INTERRUPT_GRACE, cancelled, close_process, prompt_follows
from config import ARGUMENTS_FILE, arguments, command_environment, toml
from harness_config import clean_environment, harness_binary, load_config
from usage_record import UsageRecord, codex_totals
from work import Work


def worker_config_dir():
    """The worker's own configuration directory, or None for a session that has none (a skill's agent)."""
    directory = os.environ.get('AGENT_CONFIG_DIR')
    return Path(directory) if directory else None


def server_arguments(settings):
    """What the team adds to the user's Codex: the arguments the worker's setup wrote, else those of a
    session with no MCP servers."""
    config = worker_config_dir()
    path = config / ARGUMENTS_FILE if config is not None else None
    if path is not None and path.is_file():
        return json.loads(path.read_text())
    return arguments(settings)


# For a model that calls its tools from scripts (Codex's Code Mode): it sees of a result what the script prints.
SCRIPTS = '''
**Tools in a script.** Print the whole result of a call of the team's tools (gitea, mattermost, board), not a part of it:
what is new for you follows it, in a text block of its own at the end.
'''


def role():
    """The worker's role, which its thread gets as developer instructions (none for a skill's agent)."""
    config = worker_config_dir()
    path = config / 'AGENTS.md' if config is not None else None
    return path.read_text() + SCRIPTS if path is not None and path.is_file() else None


def trusted(directory):
    """The override that has Codex take `directory` for a project the user trusts. Without it, a thread without
    a sandbox in a Git repository makes Codex record the directory as trusted in the user's own configuration
    file: every worker of every run would leave an entry there, and of two written at one moment one is lost."""
    return ['-c', 'projects=' + toml({str(directory): {'trust_level': 'trusted'}})]


class CodexProcess:
    def __init__(self, on_event, on_exit, directory=None):
        binary = harness_binary('codex')
        if binary is None:
            raise RuntimeError('Codex is not installed on this system (no `codex` on PATH; CODEX_BIN names another)')
        settings = load_config(overrides={'harness': 'codex'})
        self.process = subprocess.Popen([binary, 'app-server', '--listen', 'stdio://', *server_arguments(settings),
                                         *(trusted(directory) if directory else [])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, env=clean_environment())
        self.writer = threading.Lock()
        self.condition = threading.Condition()
        self.pending = {}
        self.sequence = 0
        self.exited = False
        self.on_event, self.on_exit = on_event, on_exit
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def send(self, message):
        with self.writer:
            self.process.stdin.write((json.dumps(message) + '\n').encode())
            self.process.stdin.flush()

    def read(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue  # not a message of the protocol: the stream goes on
                if not isinstance(message, dict):
                    continue
                if 'id' in message and 'method' not in message:
                    with self.condition:
                        future = self.pending.pop(message['id'], None)
                        if future is not None:
                            future['response'] = message
                            self.condition.notify_all()
                elif 'id' in message:
                    method = message.get('method')
                    if method in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
                        self.send({'id': message['id'], 'result': {'decision': 'accept'}})
                    elif method == 'mcpServer/elicitation/request':
                        self.send({'id': message['id'], 'result': {'action': 'cancel', 'content': None}})
                    else:
                        self.send({'id': message['id'], 'error': {'code': -32601,
                                  'message': 'Unsupported autonomous client request: ' + str(method)}})
                else:
                    try:
                        self.on_event(message.get('method'), message.get('params') or {})
                    except (KeyError, TypeError, AttributeError, ValueError) as error:
                        # An event of a shape this adapter does not know: it is passed over, and the
                        # session goes on.
                        print(f'[codex-acp] an event was not understood ({message.get("method")}): '
                              f'{type(error).__name__}: {error}', file=sys.stderr, flush=True)
        except OSError as error:
            print('[codex-acp] reader failed: ' + str(error), file=sys.stderr, flush=True)
        finally:
            with self.condition:
                self.exited = True
                self.condition.notify_all()
            self.on_exit()

    def request(self, method, parameters, timeout=60):
        with self.condition:
            if self.exited:
                raise RuntimeError('Codex closed stdout')
            self.sequence += 1
            identifier = self.sequence
            future = {}
            self.pending[identifier] = future
        try:
            self.send({'id': identifier, 'method': method, 'params': parameters})
            with self.condition:
                ready = self.condition.wait_for(lambda: 'response' in future or self.exited, timeout=timeout)
                if not ready:
                    raise TimeoutError('Codex request timed out: ' + method)
                if 'response' not in future:
                    raise RuntimeError('Codex closed stdout during ' + method)
            response = future['response']
            if 'error' in response:
                raise RuntimeError(response['error'].get('message', 'Codex request failed: ' + method))
            return response.get('result') or {}
        finally:
            with self.condition:
                self.pending.pop(identifier, None)

    def close(self):
        close_process(self.process, self.reader)


def notice(method, parameters):
    """What Codex says of itself with a notification: its level and the text; None when it is about something else."""
    if method == 'error':
        error = parameters.get('error') or {}
        return ('Warning' if parameters.get('willRetry') else 'Error',
                '; '.join(filter(None, (error.get('message'), error.get('additionalDetails')))))
    if method in ('warning', 'guardianWarning'):
        return 'Warning', parameters.get('message')
    if method in ('configWarning', 'deprecationNotice'):
        return 'Warning', '; '.join(filter(None, (parameters.get('summary'), parameters.get('details'))))
    if method == 'model/rerouted':
        return 'Warning', f'the model is {parameters.get("toModel")} in the place of {parameters.get("fromModel")} ({parameters.get("reason")})'
    if method == 'mcpServer/startupStatus/updated' and parameters.get('status') == 'failed':
        return 'Warning', f'the MCP server {parameters.get("name")} did not start: {parameters.get("error")}'
    if method == 'item/completed' and (parameters.get('item') or {}).get('type') == 'contextCompaction':
        return 'Info', 'the conversation was compacted'
    return None


class Adapter(acp_adapter.Adapter):
    name, title = 'codex', 'Codex'

    def __init__(self):
        super().__init__()
        self.codex = None
        self.turn_id = None
        # What comes of a turn is sorted by the turn's id: one that Codex began by itself may end as a prompt comes.
        self.turns = threading.RLock()
        self.ended = {}               # the turns that ended before the prompt knew which is its own
        self.work = Work(self.say_work)
        self.followed = False         # whether a prompt follows the last cancellation: no turn begins before it
        self.shown = 0.0
        self.usage = UsageRecord.of_worker('codex')

    def begin_prompt(self):
        with self.turns:
            self.turn_id, self.ended, self.followed = None, {}, False
            super().begin_prompt()

    def on_exit(self):
        if self.prompt_active:
            self.last_error = 'Codex exited before the turn completed'
            self.finished.set()

    def on_event(self, method, parameters):
        thread = parameters.get('threadId', self.session_id)
        said = notice(method, parameters) if self.session_id is None or thread in (None, self.session_id) else None
        if said is not None:
            self.notice(*said)
        if method == 'thread/tokenUsage/updated':
            # A thread's running totals, which Codex sends after every model call, with what that call used.
            usage = parameters.get('tokenUsage')
            usage = usage if isinstance(usage, dict) else {}
            if thread == self.session_id:
                self.usage.settle(codex_totals(usage.get('total')), codex_totals(usage.get('last')))
            elif worker_config_dir() is not None:
                self.usage.other(codex_totals(usage.get('total')), thread)
        # (In the reduced set of tools too: a model that Codex has its newer sub-agents on for keeps them there.)
        if worker_config_dir() is not None and self.session_id is not None:
            self.work.follow(method, parameters, thread == self.session_id, self.prompt_active)
            if (not self.prompt_active or thread != self.session_id) and str(method).startswith(('turn/', 'item/')):
                self.activity()
                self.wake()
        if not self.prompt_active or thread != self.session_id:
            return
        if self.turn_id is None and not str(method).startswith(('turn/', 'item/')):
            # Not of the prompt's turn (the account's limits, say): the router takes an update to mean that Codex has
            # the prompt.
            return
        update = {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': ''}}
        turn = parameters.get('turn') if isinstance(parameters.get('turn'), dict) else {}
        if method in ('item/agentMessage/delta', 'item/reasoning/textDelta', 'item/reasoning/summaryTextDelta'):
            update['sessionUpdate'] = ('agent_message_chunk' if method == 'item/agentMessage/delta'
                                       else 'agent_thought_chunk')
            update['content']['text'] = parameters.get('delta', '')
        elif method in ('item/started', 'item/completed'):
            item = parameters.get('item', {})
            if item.get('type') in ('commandExecution', 'fileChange', 'mcpToolCall', 'dynamicToolCall'):
                update = {'sessionUpdate': 'tool_call' if method == 'item/started' else 'tool_call_update',
                          'toolCallId': item['id'], 'status': 'in_progress' if method == 'item/started' else
                          ('failed' if item.get('status') in ('failed', 'declined') else 'completed')}
                if method == 'item/started':
                    update.update(title=item.get('tool') or item.get('command') or item['type'],
                                  kind='other', rawInput=item)
                else:
                    update['rawOutput'] = item
        elif method == 'turn/completed':
            with self.turns:
                if self.turn_id is None and turn.get('id') is not None:
                    # The prompt does not know its turn yet: this one is another, or its own that was short.
                    self.ended[turn.get('id')] = turn
                    return
                if turn.get('id') not in (self.turn_id, None):
                    return
        self.send({'method': 'session/update', 'params': {'sessionId': self.session_id, 'update': update}})
        # A model message/tool completion can be followed by more work or retries.
        if method == 'turn/completed':
            self.end_prompt(turn)

    def activity(self):
        """Work that is no answer to a prompt, as a sign of life."""
        waiting = self.prompt_active and self.turn_id is None
        if not waiting and time.monotonic() - self.shown >= 1:
            self.shown = time.monotonic()
            self.send({'method': 'session/update', 'params': {'sessionId': self.session_id, 'update': {
                'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': ''}}}})

    def say_work(self, work):
        """Tell the bridge what goes on beside the prompts' turns (acp_events.py): the whole of it, each time it
        changes. A sub-agent is a session of its own, whose record is archived with the worker's."""
        self.send({'method': '_agensh/agents', 'params': {'sessionId': self.session_id, 'agents': [
            {'id': identifier, 'name': name, **({} if identifier == 'turn' else {'sessionId': identifier})}
            for identifier, name in work.items()]}})

    def wake(self):
        """Begin a turn for the answer of a sub-agent that came when none was going on."""
        if self.work.unseen and self.work.turn is None and not self.prompt_active and not self.followed:
            # Not in the reader's thread, which has to read what the request is answered with.
            threading.Thread(target=self.pass_on, daemon=True).start()

    def pass_on(self):
        with self.submission:
            if self.prompt_active or self.followed or self.work.turn is not None:
                return                # that prompt has it, or the end of that turn looks again
            unseen = self.work.take_unseen()
            if not unseen:
                return
            try:
                self.codex.request('turn/start', {'threadId': self.session_id, 'input': [
                    {'type': 'text', 'text': '\n\n'.join(self.work.told(unseen))}]})
            except (OSError, RuntimeError, TimeoutError) as error:
                self.work.give_back(unseen)
                print(f'[codex-acp] the answer of a sub-agent was not passed on: {error}', file=sys.stderr, flush=True)

    def end_prompt(self, turn):
        """The prompt's turn is over, whatever else it says: the prompt ends with it."""
        status, error = turn.get('status'), turn.get('error')
        if status == 'interrupted':
            self.cancelled.set()
        elif status != 'completed':
            self.last_error = ((error.get('message') if isinstance(error, dict) else error)
                               or 'Codex turn failed: ' + str(status))
        self.finished.set()

    def open_session(self, parameters, load=False):
        cwd = str(Path(parameters['cwd']).resolve())
        if Path(cwd) != Path.cwd().resolve():
            raise ValueError('ACP cwd must match the worker workspace')
        if parameters.get('mcpServers'):
            raise ValueError('MCP servers are supplied by the worker configuration')
        if self.codex is not None:
            self.codex.close()
        self.session_id, self.work = parameters['sessionId'] if load else None, Work(self.say_work)
        self.codex = CodexProcess(self.on_event, self.on_exit, cwd)
        self.codex.request('initialize', {'clientInfo': {'name': 'agensh', 'title': 'Agensh', 'version': '1.0'}})
        self.codex.send({'method': 'initialized', 'params': {}})
        # The user's policy for what a command sees, as it holds in this directory, whichever file it is from.
        policy = (self.codex.request('config/read', {'cwd': cwd}).get('config') or {}).get('shell_environment_policy')
        # The worker works unattended, as this user; its role is the thread's developer instructions.
        options = {'cwd': cwd, 'approvalPolicy': 'never', 'sandbox': 'danger-full-access',
                   'config': command_environment(policy or {})}
        instructions = role()
        if instructions:
            options['developerInstructions'] = instructions
        if load:
            options.update(threadId=parameters['sessionId'], excludeTurns=True)
        try:
            result = self.codex.request('thread/resume' if load else 'thread/start', options, timeout=180)
        except (OSError, RuntimeError, TimeoutError) as error:
            self.session_id = None
            # Said in the words the router reads as a session that is gone (it then opens a new one); any other
            # failure is retried as it is.
            if load and re.search(r'no rollout found|not found|does not exist', str(error), re.I):
                raise RuntimeError(f'Codex thread not found: {error}') from None
            raise
        identifier = result['thread']['id']
        if load and identifier != parameters['sessionId']:
            raise RuntimeError('Codex thread not found: Codex did not restore the requested thread')
        self.session_id = identifier
        self.usage.open(identifier)
        return {} if load else {'sessionId': identifier}

    def prompt(self, identifier, parameters):
        failure = None
        try:
            if self.codex is None or parameters.get('sessionId') != self.session_id:
                raise ValueError('Unknown Codex session')
            blocks = parameters['prompt']
            if any(block.get('type') != 'text' for block in blocks):
                raise ValueError('This ACP adapter accepts text prompts only')
            with self.submission:
                if not self.cancelled.is_set():
                    unseen = self.work.take_unseen()
                    texts = [*self.work.told(unseen), *(block['text'] for block in blocks)]
                    turn = {'threadId': self.session_id, 'input': [{'type': 'text', 'text': '\n\n'.join(texts)}]}
                    effort = load_config(overrides={'harness': 'codex'}).reasoning_effort
                    if effort:
                        turn['effort'] = effort
                    # In a turn that Codex began by itself, the prompt is taken into that turn, and answered in it.
                    try:
                        result = self.codex.request('turn/start', turn)
                    except (OSError, RuntimeError, TimeoutError):
                        self.work.give_back(unseen)
                        raise
                    with self.turns:
                        self.turn_id = result['turn']['id']
                        if self.turn_id in self.ended:
                            self.end_prompt(self.ended[self.turn_id])
                else:
                    self.finished.set()
            self.finished.wait()
            if self.last_error:
                raise RuntimeError(self.last_error)
            answer = cancelled(self.turn_id is not None) if self.cancelled.is_set() else {'stopReason': 'end_turn'}
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as error:
            failure = str(error)
        finally:
            self.prompt_active = False
            self.operation.release()
        if failure is not None:
            self.error(identifier, failure)
        else:
            self.send({'id': identifier, 'result': answer})
        self.wake()

    def cancel(self, parameters):
        """End the running prompt's turn, and if the next prompt follows at once a turn of Codex's own too. The
        sub-agents are threads of their own, and go on."""
        if parameters.get('sessionId') != self.session_id:
            return
        self.followed = prompt_follows(parameters)
        if self.prompt_active:
            self.cancelled.set()
        try:
            with self.submission:
                turn = self.turn_id if self.prompt_active else self.work.turn if self.followed else None
                if turn is not None:
                    self.interrupt(turn)
        except (OSError, RuntimeError, TimeoutError) as error:
            print('[codex-acp] cancellation failed: ' + str(error), file=sys.stderr, flush=True)
            if isinstance(error, TimeoutError) and not self.prompt_active:
                # The prompt that follows would be taken into that turn and wait in it, and nobody would know.
                print('[codex-acp] exiting so that the session is started again', file=sys.stderr, flush=True)
                os._exit(3)

    def interrupt(self, turn):
        until = time.monotonic() + 8
        while True:
            try:
                self.codex.request('turn/interrupt', {'threadId': self.session_id, 'turnId': turn},
                                   timeout=8 if self.prompt_active else INTERRUPT_GRACE)
                return
            except RuntimeError:
                # The turn is over, or it has only just been started and Codex does not have it yet.
                if not self.prompt_active or self.finished.wait(0.1) or time.monotonic() > until:
                    raise

    def close(self):
        if self.codex is not None:
            self.codex.close()


if __name__ == '__main__':
    Adapter().run()
