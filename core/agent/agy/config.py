#!/usr/bin/env python3
"""Configure a worker's Antigravity CLI sessions: what the team adds to the user's own `agy`.

A worker's agy is the user's: its login, its settings, its rules and its hooks are those of ~/.gemini, which the
session shares. `agy acp` takes neither a model nor MCP servers on its command line, so both are given to the
session as it is opened (agy/acp.py). This renders the team's MCP servers as ACP has them, into a file of the
worker's own that only the user can read: it holds the account's tokens."""

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_config import load_config, write_private_json

SERVERS_FILE = 'agy-mcp.json'


def clashes(servers=('gitea', 'mattermost', 'board'), environ=None):
    """The user's MCP configuration of agy and the servers in it that are named as the team's are; (file, [])
    when there is none. agy gives a session's server another name when the user has one of that name, and the
    team's prompts would name tools that are not there."""
    env = os.environ if environ is None else environ
    path = Path(env.get('HOME') or Path.home()) / '.gemini/config/mcp_config.json'
    try:
        configured = json.loads(path.read_text(encoding='utf-8')).get('mcpServers')
    except (OSError, ValueError, AttributeError):
        return path, []
    return path, sorted(name for name in servers if isinstance(configured, dict) and name in configured)


def servers(mcp_config):
    """The team's MCP servers as `session/new` and `session/load` take them."""
    return [dict(name=name, command=server['command'], args=server.get('args', []),
                 env=[dict(name=key, value=value) for key, value in server.get('env', {}).items()])
            for name, server in json.loads(Path(mcp_config).read_text())['mcpServers'].items()]


def configure(directory, mcp_config):
    load_config(overrides={'harness': 'agy'})       # says at once what is wrong with the settings
    write_private_json(Path(directory) / SERVERS_FILE, servers(mcp_config))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config-dir', type=Path, required=True, help="the worker's configuration directory")
    parser.add_argument('--mcp-config', type=Path, required=True)
    args = parser.parse_args()
    configure(args.config_dir, args.mcp_config)
