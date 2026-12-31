"""Offline checks for the worker harness. Run with python3 -m unittest core.agent.opencode.test_opencode."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agensh import cli
from skills.infra.config import VALID_HARNESSES

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_config import HARNESSES, harness_binary, load_config, mcp_tool_prefixes
from opencode.acp import environment
from opencode.config import configure, SETTINGS


class OpenCodeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / 'config'
        self.config.mkdir()
        self.mcp = self.config / 'mcp.json'
        self.rules = self.config / 'deny.json'
        self.rules.write_text('["gitea(create_repo)", "board(example)"]')
        self.source = dict(AGENT_CONFIG_DIR=str(self.config), AGENT_HARNESS='opencode')
        self.account('first')
        configure(self.config, self.mcp, self.rules)

    def account(self, token):
        server = dict(command=sys.executable, args=['-c', 'import os; print(os.environ["TOKEN"])'],
                      env=dict(TOKEN=token), timeout=12345)
        self.mcp.write_text(json.dumps(dict(mcpServers=dict(gitea=server))))

    def settings(self, **changes):
        return json.loads(environment(self.source | changes)['OPENCODE_CONFIG_CONTENT'])

    def test_harness(self):
        args = cli.parser().parse_args(['start', '--harness', 'opencode', '--workers', '512'])
        cli.check_options(args)
        self.assertIn(args.harness, VALID_HARNESSES)
        self.assertEqual(set(HARNESSES), set(cli.HARNESSES))
        self.assertEqual(harness_binary('opencode', {'OPENCODE_BIN': sys.executable}), sys.executable)
        self.assertIsNone(harness_binary('opencode', {'PATH': str(self.root)}))

    def test_tool_names(self):
        prefixes = dict(MCP_BOARD='board_', MCP_GITEA='gitea_', MCP_MATTERMOST='mattermost_')
        self.assertEqual(mcp_tool_prefixes('opencode'), prefixes)
        for name in ('pi', 'claude', 'codex', 'copilot'):
            prefix = 'board-' if name == 'copilot' else 'mcp__board__'
            self.assertEqual(mcp_tool_prefixes(name)['MCP_BOARD'], prefix)

    def test_account_rotation(self):
        config = self.settings()
        self.assertEqual((self.config / SETTINGS).stat().st_mode & 0o777, 0o600)
        self.assertNotIn('first', (self.config / SETTINGS).read_text())
        self.assertFalse(config['tools']['gitea_create_repo'])
        self.assertNotIn('board_example', config['tools'])
        server = config['mcp']['gitea']
        self.assertEqual(server['timeout'], 12345)
        for account in ('first', 'second'):
            self.account(account)
            self.assertEqual(subprocess.check_output(server['command'], text=True).strip(), account)

    def test_worker_overrides(self):
        user = dict(model='vendor/old', mcp={'extra': {}}, tools={'read': False}, instructions=['local.md'])
        config = self.settings(OPENCODE_CONFIG_CONTENT=json.dumps(user), LLM_MODEL='vendor/new')
        self.assertEqual(config['model'], 'vendor/new')
        self.assertEqual(set(config['mcp']), {'extra', 'gitea'})
        self.assertFalse(config['tools']['read'])
        self.assertEqual(config['instructions'], ['local.md', str(self.config / 'AGENTS.md')])
        self.assertEqual(self.settings(OPENCODE_CONFIG_CONTENT=json.dumps(user))['model'], 'vendor/old')
        self.assertEqual(environment(self.source)['OPENCODE_DB'], str(self.root / 'state/opencode.db'))

    def test_preflight(self):
        source = dict(OPENCODE_CONFIG_CONTENT='{"mcp":{"extra":{}}}', AGENSH_GITEA_TOKEN='admin')
        env = environment(source)
        self.assertNotIn('AGENSH_GITEA_TOKEN', env)
        settings = json.loads(env['OPENCODE_CONFIG_CONTENT'])
        self.assertNotIn('mcp', settings)
        self.assertNotIn('instructions', settings)
        self.assertEqual(settings['permission'], {'*': 'deny'})

    def test_tools(self):
        tools = self.settings(AGENT_DISABLE_WEB_SEARCH='true')['tools']
        for name in ('task', 'websearch', 'webfetch', 'execute', 'question'):
            self.assertFalse(tools[name])
        self.assertNotIn('task', self.settings(AGENT_HARNESS_TOOLS='all')['tools'])

    def test_clash_and_invalid_exclusions(self):
        with self.assertRaisesRegex(ValueError, 'same name'):
            self.settings(OPENCODE_CONFIG_CONTENT='{"mcp":{"gitea":{}}}')
        for bad in ([], ['gitea']):
            self.rules.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                configure(self.config, self.mcp, self.rules)

    def test_unsupported_settings(self):
        for overrides in (dict(model='no-provider'), dict(reasoning_effort='high'),
                          dict(prompt_tokens=32000), dict(output_tokens=2048)):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, 'OpenCode'):
                load_config(overrides=overrides, environ=self.source)
