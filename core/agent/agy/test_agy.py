"""Offline checks of the agy adapter against a stand-in for `agy acp`: python3 -m unittest core.agent.agy.test_agy"""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agy import config
import harness_config

FAKE = r'''#!%s
import json, os, sys
log = open(os.environ['FAKE_LOG'], 'a')
def say(**m): print(json.dumps(dict(jsonrpc='2.0', **m)), flush=True)
def update(session, **u): say(method='session/update', params=dict(sessionId=session, update=u))
def text(session, t): update(session, sessionUpdate='agent_message_chunk', content=dict(type='text', text=t))
def used(i, o, r): return dict(inputTokens=i, outputTokens=o, cachedReadTokens=r, cachedWriteTokens=0, thoughtTokens=0, totalTokens=i + o + r)
def step(session, u): update(session, sessionUpdate='usage_update', used=1, size=2, _meta=dict(antigravity=dict(turnUsage=u)))
print(json.dumps(dict(argv=sys.argv[1:], update=os.environ.get('AGY_CLI_DISABLE_AUTO_UPDATE'), inherited=os.environ.get('ANTIGRAVITY_CONVERSATION_ID'))), file=log, flush=True)
open_prompt = None
for line in sys.stdin:
    m = json.loads(line); print(line.strip(), file=log, flush=True)
    method, p, i = m.get('method'), m.get('params') or {}, m.get('id')
    if method == 'initialize': say(id=i, result={})
    elif method == 'session/new': say(id=i, result=dict(sessionId='s-1'))
    elif method == 'session/load':
        if p['sessionId'] == 'gone': say(id=i, error=dict(code=-32002, message='Session not found: gone')); continue
        text(p['sessionId'], 'OLD'); say(id=i, result={})
    elif method == 'session/set_config_option':
        if p['value'] == 'nope': say(id=i, error=dict(code=-32602, message='Unknown model ID: nope'))
        else: say(id=i, result={})
    elif method == 'session/cancel': say(id=open_prompt, result=dict(stopReason='cancelled', usage=used(1, 1, 0)))
    elif method == 'session/prompt':
        s, t = p['sessionId'], p['prompt'][0]['text']
        if t == 'wait': open_prompt = i; text(s, 'waiting')
        elif t == 'die': sys.exit(3)
        elif t == 'fail': say(id=i, error=dict(code=-32603, message='quota is spent'))
        else:
            say(id=1, method='session/request_permission', params=dict(sessionId=s, options=[dict(optionId='no', kind='reject_once'), dict(optionId='yes', kind='allow_once')]))
            text('another-session', 'NOT MINE'); text(s, 'NEW')
            step(s, used(10, 1, 0)); step(s, used(15, 3, 20)); say(id=i, result=dict(stopReason='end_turn', usage=used(15, 3, 20)))
''' % sys.executable


class AgyAdapter(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for name in ('work', 'config', 'archive/g1', 'home'):
            (self.root / name).mkdir(parents=True)
        fake = self.root / 'agy'
        fake.write_text(FAKE)
        fake.chmod(0o755)
        self.log = self.root / 'log'
        self.adapter = None
        self.last = 0

    def start(self, worker=True, **extra):
        env = {key: value for key, value in os.environ.items() if key not in harness_config.ENV_FIELDS.values()
               and key not in ('AGENT_CONFIG_DIR', 'ACP_TRAJECTORY_DIR', 'ACP_TURN_ID', 'AGENT_DISABLE_WEB_SEARCH')}
        env.update(AGY_BIN=str(self.root / 'agy'), FAKE_LOG=str(self.log), HOME=str(self.root / 'home'),
                   ANTIGRAVITY_CONVERSATION_ID='of-the-caller')
        if worker:
            (self.root / 'config/AGENTS.md').write_text('THE ROLE')
            (self.root / 'mcp.json').write_text(json.dumps({'mcpServers': {'board': {
                'type': 'stdio', 'command': 'node', 'args': ['x'], 'env': {'BOARD_TOKEN': 'secret'}}}}))
            config.configure(self.root / 'config', self.root / 'mcp.json')
            env.update(AGENT_CONFIG_DIR=str(self.root / 'config'), ACP_TRAJECTORY_DIR=str(self.root / 'archive'), ACP_TURN_ID='g1')
        self.adapter = subprocess.Popen([sys.executable, str(HERE / 'acp.py')], cwd=self.root / 'work', env=env | extra,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop)
        self.request('initialize')

    def stop(self):
        if self.adapter.stdin.closed:
            return
        self.adapter.stdin.close()
        self.adapter.wait(15)
        self.adapter.stdout.close()
        self.adapter.stderr.close()

    def write(self, **message):
        self.adapter.stdin.write(json.dumps(dict(jsonrpc='2.0', **message)) + '\n')
        self.adapter.stdin.flush()

    def send(self, method, **parameters):
        self.last += 1
        self.write(id=self.last, method=method, params=parameters)
        return self.last

    def until(self, identifier):
        """The answer to a request, and the texts of the session before it."""
        texts = []
        while True:
            message = json.loads(self.adapter.stdout.readline())
            if 'method' not in message and message.get('id') == identifier:
                return message, texts
            content = (message.get('params') or {}).get('update', {}).get('content')
            if content:
                texts.append(content['text'])

    def request(self, method, **parameters):
        return self.until(self.send(method, **parameters))

    def open(self, method='session/new', **parameters):
        return self.request(method, cwd=str(self.root / 'work'), mcpServers=[], **parameters)

    def prompt(self, text, session='s-1'):
        return self.request('session/prompt', sessionId=session, prompt=[dict(type='text', text=text)])

    def heard(self, method):
        return [m for m in map(json.loads, self.log.read_text().splitlines()) if m.get('method') == method]

    def usage(self):
        return json.loads((self.root / 'archive/g1/usage.json').read_text())

    def test_a_worker_gets_role_servers_and_model(self):
        self.start(LLM_MODEL='gemini-x', REASONING_EFFORT='low')
        self.assertEqual(self.open()[0]['result'], {'sessionId': 's-1'})
        asked = self.heard('session/new')[0]['params']
        self.assertEqual(asked['mcpServers'], [dict(name='board', command='node', args=['x'],
                                                    env=[dict(name='BOARD_TOKEN', value='secret')])])
        self.assertEqual(asked['_meta']['antigravity'], dict(systemPrompt=dict(append='THE ROLE'), eagerMcpServers=['board']))
        self.assertEqual([(m['params']['configId'], m['params']['value']) for m in self.heard('session/set_config_option')],
                         [('model', 'gemini-x'), ('thought_level', 'low')])
        first = json.loads(self.log.read_text().splitlines()[0])
        self.assertEqual(first, dict(argv=['acp', '--dangerously-skip-permissions'], update='true', inherited=None))
        self.assertEqual(stat.S_IMODE((self.root / 'config' / config.SERVERS_FILE).stat().st_mode), 0o600)

    def test_a_session_of_no_worker_gets_neither(self):
        self.start(worker=False)
        self.open()
        asked = self.heard('session/new')[0]['params']
        self.assertEqual(asked['mcpServers'], [])
        self.assertNotIn('_meta', asked)
        self.assertEqual(self.heard('session/set_config_option'), [])

    def test_a_model_that_agy_does_not_offer(self):
        self.start(LLM_MODEL='nope')
        self.assertIn('Unknown model ID: nope', self.open()[0]['error']['message'])

    def test_a_loaded_session_is_set_up_again_without_its_history(self):
        self.start(LLM_MODEL='gemini-x')
        answer, texts = self.open('session/load', sessionId='s-9')
        self.assertEqual((answer['result'], texts), ({}, []))
        self.assertIn('_meta', self.heard('session/load')[0]['params'])
        self.assertEqual(len(self.heard('session/set_config_option')), 1)
        self.assertEqual(self.prompt('go', 's-9')[1], ['NEW'])

    def test_a_session_that_is_gone_is_said_in_words_the_router_knows(self):
        self.start()
        self.assertRegex(self.open('session/load', sessionId='gone')[0]['error']['message'], r'(?i)\bsession\s+not\s+found\b')

    def test_prompts_permissions_and_usage(self):
        self.start()
        self.open()
        for _ in range(2):
            answer, texts = self.prompt('go')
            self.assertEqual((answer['result']['stopReason'], texts), ('end_turn', ['NEW']))
        granted = [m['result'] for m in map(json.loads, self.log.read_text().splitlines()) if 'result' in m]
        self.assertEqual(granted, [{'outcome': {'outcome': 'selected', 'optionId': 'yes'}}] * 2)
        self.stop()
        used = self.usage()
        self.assertEqual((used['input_tokens'], used['cached_input_tokens'], used['output_tokens']), (70, 40, 6))
        # A new process of the same generation counts on.
        self.start()
        self.open('session/load', sessionId='s-1')
        self.prompt('go')
        self.stop()
        self.assertEqual(self.usage()['input_tokens'], 105)

    def test_a_cancelled_prompt_and_the_next(self):
        self.start()
        self.open()
        waiting = self.send('session/prompt', sessionId='s-1', prompt=[dict(type='text', text='wait')])
        while 'waiting' not in self.adapter.stdout.readline():
            pass
        self.write(method='session/cancel', params=dict(sessionId='s-1', _meta=dict(agensh=dict(promptFollows=True))))
        self.assertEqual(self.until(waiting)[0]['result'], dict(stopReason='cancelled', _meta=dict(agensh=dict(kept=True))))
        self.assertEqual(self.prompt('go')[0]['result']['stopReason'], 'end_turn')

    def test_failures_are_said(self):
        self.start()
        self.open()
        self.assertEqual(self.prompt('fail')[0]['error']['message'], 'quota is spent')
        self.assertIn('agy exited', self.prompt('die')[0]['error']['message'])

    def test_no_web_is_refused(self):
        with self.assertRaises((ValueError, BrokenPipeError)):
            self.start(AGENT_DISABLE_WEB_SEARCH='true')
        self.assertEqual(self.adapter.wait(15), 1)

    def test_a_sub_agent_cannot_retire_its_worker(self):
        policy = self.root / 'policy.json'
        policy.write_text(json.dumps(dict(board=['retire'])))
        # A server that answers every request with what it was asked.
        server = "import sys,json\nfor l in sys.stdin: print(json.dumps(dict(jsonrpc='2.0',id=json.loads(l)['id'],result={})),flush=True)"
        requests = [dict(jsonrpc='2.0', id=number, method='tools/call', params=dict(name='retire', arguments={}, _meta={
            'antigravity.google/conversation_id': conversation, 'antigravity.google/root_conversation_id': 'worker'}))
            for number, conversation in enumerate(('worker', 'sub-agent'), 1)]
        shim = subprocess.Popen(
            [os.environ.get('AGENT_NODE', 'node'), str(HERE.parent / 'mcp/notice_shim.cjs'), '--', sys.executable, '-c', server],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env=dict(PATH=os.environ['PATH'], MCP_SERVER_NAME='board', MCP_TOOL_POLICY_FILE=str(policy),
                     MCP_CALLERS_FILE=str(self.root / 'callers.json')))
        self.addCleanup(shim.stdout.close)
        self.addCleanup(shim.kill)
        answers = {}
        with shim.stdin:
            for request in requests:
                shim.stdin.write(json.dumps(request) + '\n')
                shim.stdin.flush()
                answer = json.loads(shim.stdout.readline())
                answers[answer['id']] = answer['result'].get('isError', False)
        self.assertEqual(answers, {1: False, 2: True})

    def test_settings(self):
        self.assertEqual(harness_config.mcp_tool_prefix('agy', 'board'), 'mcp_board_')
        with self.assertRaises(ValueError):
            harness_config.load_config(environ=dict(AGENT_HARNESS='agy', PROMPT_TOKENS='200000'))
        self.assertIsNone(harness_config.mcp_clashes('agy', dict(HOME=str(self.root / 'home'))))
        path = self.root / 'home/.gemini/config/mcp_config.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(mcpServers=dict(gitea={}, other={}))))
        self.assertEqual(harness_config.mcp_clashes('agy', dict(HOME=str(self.root / 'home'))), (path, ['gitea']))


if __name__ == '__main__':
    unittest.main()
