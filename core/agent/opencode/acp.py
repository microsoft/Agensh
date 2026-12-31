#!/usr/bin/env python3
"""Start OpenCode's own ACP server. Only workers get a role and the team's MCP servers."""

import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opencode.config import SETTINGS
from harness_config import clean_environment, harness_binary, load_config, own_tools


def environment(source):
    env = clean_environment(source)
    settings = load_config(overrides={'harness': 'opencode'}, environ=env)
    config = json.loads(env.get('OPENCODE_CONFIG_CONTENT') or '{}')
    if settings.model:
        config['model'] = settings.model
    if env.get('AGENT_CONFIG_DIR'):
        root = Path(env['AGENT_CONFIG_DIR'])
        team = json.loads((root / SETTINGS).read_text())
        servers = config.setdefault('mcp', {})
        if servers.keys() & team['mcp'].keys():
            raise ValueError('An OpenCode MCP server has the same name as a team server')
        servers.update(team['mcp'])
        config.setdefault('tools', {}).update(team['tools'])
        config.setdefault('instructions', []).append(str(root / 'AGENTS.md'))
        # The bridge clears this generation's state on retirement and keeps it on reconnect.
        database = root.parent / 'state' / 'opencode.db'
    else:
        # Preflight and a skill's own agent have no worker account.
        database = Path.cwd() / 'opencode.db'
        config.pop('mcp', None)
        config['permission'] = {'*': 'deny'}
    # V2 otherwise puts the MCP tools behind Code Mode. The role calls them by name.
    tools = config.setdefault('tools', {})
    tools.update(execute=False, question=False)
    if not own_tools(env):
        for name in ('task', 'subagent', 'automation_*', 'opencode_session_*', 'opencode_worktree_*'):
            tools[name] = False
    if env.get('AGENT_DISABLE_WEB_SEARCH') == 'true':
        tools.update(webfetch=False, websearch=False, codesearch=False)
    env.update(OPENCODE_CONFIG_CONTENT=json.dumps(config), OPENCODE_DB=str(database),
               OPENCODE_DISABLE_AUTOUPDATE='true', OPENCODE_DISABLE_DEFAULT_PLUGINS='true',
               OPENCODE_DISABLE_PROJECT_CONFIG='true')
    return env


if __name__ == '__main__':
    binary = harness_binary('opencode')
    if binary is None:
        sys.exit('OpenCode is not installed on this system (no `opencode` on PATH; OPENCODE_BIN names another)')
    os.execve(binary, [binary, 'acp'], environment(os.environ))
