#!/usr/bin/env python3
"""Adapt the RPC mode of the user's Pi to Agensh's ACP clients.

The Pi is the user's own (its login, model provider and settings); the team adds arguments, the worker's role as
part of the system prompt, and its MCP servers through an extension of the session (pi/config.py, pi/team.mjs).
A session without a worker's configuration (a skill's own agent) gets no MCP servers and no role."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import acp_adapter
from acp_adapter import INTERRUPT_GRACE, cancelled, close_process
from config import SERVERS_FILE, arguments
from harness_config import clean_environment, harness_binary, load_config, native_sessions, pi_sessions_dir
from usage_record import FIELDS, UsageRecord, counts, pi_usage

# What an extension of the user's may ask in a dialog: nobody is there to answer.
DIALOGS = ('select', 'confirm', 'input', 'editor')


def worker_arguments(workspace):
    """What the team adds to the user's Pi for a session in `workspace`."""
    directory = os.environ.get('AGENT_CONFIG_DIR')
    config = Path(directory) if directory else None
    role = config / 'AGENTS.md' if config is not None else None
    result = arguments(load_config(overrides={'harness': 'pi'}), role if role is not None and role.is_file() else None)
    if config is not None and (config / SERVERS_FILE).is_file():
        result += ['--extension', str(Path(__file__).resolve().parent / 'team.mjs')]
    # The repository's skills are instructions and are let in by name; its settings and extensions stay out.
    places = [workspace / '.pi/skills']
    for parent in (workspace, *workspace.parents):
        places.append(parent / '.agents/skills')
        if (parent / '.git').exists():
            break
    for place in places:
        if place.is_dir():
            result += ['--skill', str(place)]
    return result


class PiProcess:
    def __init__(self, workspace, session_file, on_event, on_exit):
        binary = harness_binary('pi')
        if binary is None:
            raise RuntimeError('Pi is not installed on this system (no `pi` on PATH; PI_BIN names another)')
        # In one place whatever the user's or the repository's settings say: a session is looked for there again.
        command = [binary, *worker_arguments(workspace), '--session-dir', str(pi_sessions_dir())]
        if session_file is not None:
            command += ['--session', str(session_file)]
        self.process = subprocess.Popen(command, cwd=workspace, env=clean_environment(), stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=sys.stderr)
        self.writer = threading.Lock()
        self.condition = threading.Condition()
        self.pending = {}
        self.sequence = 0
        self.exited = False
        self.on_event, self.on_exit = on_event, on_exit
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def send(self, record):
        with self.writer:
            self.process.stdin.write((json.dumps(record) + '\n').encode())
            self.process.stdin.flush()

    def read(self):
        try:
            for line in self.process.stdout:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue  # not a record of the protocol: the stream goes on
                if not isinstance(record, dict):
                    continue
                kind = record.get('type')
                if kind == 'response':
                    with self.condition:
                        future = self.pending.pop(record.get('id'), None)
                        if future is not None:
                            future['response'] = record
                            self.condition.notify_all()
                elif kind == 'extension_ui_request' and record.get('method') != 'notify':
                    if record.get('method') in DIALOGS:
                        self.send({'type': 'extension_ui_response', 'id': record.get('id'), 'cancelled': True})
                else:
                    try:
                        self.on_event(kind, record)
                    except (KeyError, TypeError, AttributeError, ValueError) as error:
                        # An event of a shape this adapter does not know: it is passed over, and the session
                        # goes on.
                        print(f'[pi-acp] an event was not understood ({kind}): {type(error).__name__}: {error}',
                              file=sys.stderr, flush=True)
        except OSError as error:
            print('[pi-acp] reader failed: ' + str(error), file=sys.stderr, flush=True)
        finally:
            with self.condition:
                self.exited = True
                self.condition.notify_all()
            self.on_exit()

    def request(self, kind, timeout=60, **parameters):
        with self.condition:
            if self.exited:
                raise RuntimeError('Pi closed stdout')
            self.sequence += 1
            identifier = str(self.sequence)
            future = {}
            self.pending[identifier] = future
        try:
            self.send({'id': identifier, 'type': kind, **parameters})
            with self.condition:
                ready = self.condition.wait_for(lambda: 'response' in future or self.exited, timeout=timeout)
                if not ready:
                    raise TimeoutError('Pi request timed out: ' + kind)
                if 'response' not in future:
                    raise RuntimeError('Pi closed stdout during ' + kind)
            response = future['response']
            if not response.get('success'):
                raise RuntimeError(response.get('error') or 'Pi request failed: ' + kind)
            return response.get('data') or {}
        finally:
            with self.condition:
                self.pending.pop(identifier, None)

    def close(self):
        close_process(self.process, self.reader)


def notice(kind, event):
    """What Pi says of itself with an event: its level and the text; None when it is about something else."""
    if kind in ('auto_retry_start', 'summarization_retry_scheduled'):
        return 'Warning', (f'a model call failed and is tried again in {event.get("delayMs", 0) / 1000:g} s '
                           f'({event.get("attempt")} of {event.get("maxAttempts")}): {event.get("errorMessage")}')
    if kind == 'compaction_end':
        return ('Info', 'the conversation was compacted') if event.get('result') else \
            ('Warning', f'the conversation was not compacted: {event.get("errorMessage") or "aborted"}')
    if kind == 'extension_error':
        return 'Warning', f'the extension {event.get("extensionPath")} failed ({event.get("event")}): {event.get("error")}'
    if kind == 'extension_ui_request':
        return {'warning': 'Warning', 'error': 'Error'}.get(event.get('notifyType'), 'Info'), event.get('message')
    return None


# Pi takes a prompt only after what goes before it: the team's servers (team.mjs), and a compaction of the conversation,
# which a slow model needs long for and which begins anew when it is cut off.
PROMPT_SECONDS = 1800


class Adapter(acp_adapter.Adapter):
    name, title = 'pi', 'Pi'

    def __init__(self):
        super().__init__()
        self.pi = None
        self.accepted = False         # whether the prompt is in the conversation
        self.usage = UsageRecord.of_worker('pi')
        self.used = counts()          # what this process has used of the session: Pi says each call's use alone

    def begin_prompt(self):
        self.accepted = False
        super().begin_prompt()

    def on_exit(self):
        if self.prompt_active:
            self.last_error = 'Pi exited before the prompt was answered'
            self.finished.set()

    def account(self, usage):
        used = pi_usage(usage)
        if not any(used.values()):
            return
        self.used = {field: self.used[field] + used[field] for field in FIELDS}
        self.usage.settle(self.used, used)

    def on_event(self, kind, event):
        said = notice(kind, event)
        if said is not None:
            self.notice(*said)
        if kind == 'extension_ui_request':
            return
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        if kind == 'message_end':
            # An answer of the model, or the result of a tool that asked a model itself.
            self.account(message.get('usage'))
        elif kind == 'compaction_end':
            self.account((event.get('result') or {}).get('usage'))
        if not self.prompt_active:
            return
        update = {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': ''}}
        if kind == 'message_update':
            delta = event.get('assistantMessageEvent') or {}
            if delta.get('type') in ('text_delta', 'thinking_delta'):
                update['sessionUpdate'] = ('agent_message_chunk' if delta['type'] == 'text_delta'
                                           else 'agent_thought_chunk')
                update['content']['text'] = delta.get('delta', '')
        elif kind == 'message_end' and message.get('role') == 'assistant':
            # Pi may try again after an error: the last answer says how the prompt ended.
            self.last_error = ((message.get('errorMessage') or 'Pi model request failed')
                               if message.get('stopReason') == 'error' else None)
        elif kind == 'tool_execution_start':
            update = {'sessionUpdate': 'tool_call', 'toolCallId': event['toolCallId'], 'title': event['toolName'],
                      'kind': 'other', 'status': 'in_progress', 'rawInput': event.get('args')}
        elif kind in ('tool_execution_update', 'tool_execution_end'):
            update = {'sessionUpdate': 'tool_call_update', 'toolCallId': event['toolCallId'],
                      'status': 'in_progress' if kind == 'tool_execution_update' else
                      ('failed' if event.get('isError') else 'completed'),
                      'rawOutput': event.get('result', event.get('partialResult'))}
        self.send({'method': 'session/update', 'params': {'sessionId': self.session_id, 'update': update}})
        # The end of a run (agent_end) can be followed by a retry or a compaction; after this nothing follows.
        if kind == 'agent_settled':
            if event.get('aborted'):
                self.cancelled.set()
            elif self.last_error:
                self.notice('Error', self.last_error)
            self.finished.set()

    def open_session(self, parameters, load=False):
        workspace = Path(parameters['cwd']).resolve()
        if workspace != Path.cwd().resolve():
            raise ValueError('ACP cwd must match the worker workspace')
        if parameters.get('mcpServers'):
            raise ValueError('MCP servers are supplied by the worker configuration')
        session_file = None
        if load:
            session_file = next(iter(native_sessions('pi', [parameters['sessionId']])), None)
            if session_file is None:
                # Pi writes a session's file with the model's first answer. In the words the router reads as a
                # session that is gone (it then opens a new one).
                raise ValueError('Pi session is missing: ' + str(parameters['sessionId']))
        if self.pi is not None:
            self.pi.close()
        self.session_id, self.used = None, counts()
        self.pi = PiProcess(workspace, session_file, self.on_event, self.on_exit)
        state = self.pi.request('get_state', timeout=180)
        if load and state.get('sessionId') != parameters['sessionId']:
            raise RuntimeError('Pi session is missing: Pi did not restore the requested session')
        self.session_id = state['sessionId']
        self.usage.open(self.session_id)
        return {} if load else {'sessionId': self.session_id}

    def prompt(self, identifier, parameters):
        failure = answer = None
        try:
            if self.pi is None or parameters.get('sessionId') != self.session_id:
                raise ValueError('Unknown Pi session')
            blocks = parameters['prompt']
            if any(block.get('type') != 'text' for block in blocks):
                raise ValueError('This ACP adapter accepts text prompts only')
            with self.submission:
                if self.cancelled.is_set():
                    self.finished.set()
                else:
                    # In a run that an extension of the user's began, the prompt is taken into that run.
                    taken = self.pi.request('prompt', timeout=PROMPT_SECONDS, message='\n\n'.join(block['text'] for block in blocks),
                                            streamingBehavior='steer')
                    self.accepted = True
                    if taken.get('disposition') == 'handled':
                        self.finished.set()
            self.finished.wait()
            if self.last_error and not self.cancelled.is_set():
                raise RuntimeError(self.last_error)
            answer = cancelled(self.accepted) if self.cancelled.is_set() else {'stopReason': 'end_turn'}
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as error:
            failure = str(error)
        finally:
            self.prompt_active = False
            self.operation.release()
        if failure is not None:
            self.error(identifier, failure)
        else:
            self.result(identifier, answer)

    def cancel(self, parameters):
        if self.pi is None or parameters.get('sessionId') != self.session_id or not self.prompt_active:
            return
        self.cancelled.set()
        try:
            # After the prompt was taken: an abort that came before it would end nothing.
            with self.submission:
                if self.prompt_active and self.accepted:
                    self.pi.request('abort', timeout=INTERRUPT_GRACE)
        except (OSError, RuntimeError, TimeoutError) as error:
            print('[pi-acp] cancellation failed: ' + str(error), file=sys.stderr, flush=True)
            if isinstance(error, TimeoutError):
                print('[pi-acp] exiting so that the session is started again', file=sys.stderr, flush=True)
                os._exit(3)

    def close(self):
        if self.pi is not None:
            self.pi.close()


if __name__ == '__main__':
    Adapter().run()
