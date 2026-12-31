#!/usr/bin/env python3
"""Render the team's stdio servers for OpenCode after the bridge installs the account."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_config import OWN_PYTHON, write_private_json

SETTINGS = 'opencode-team.json'


def configure(directory, mcp_config, deny_tools):
    servers = {}
    for name, server in json.loads(mcp_config.read_text())['mcpServers'].items():
        # Leave credentials in the bridge's private file. A worker's shell can print OpenCode's
        # inline settings, and a later account in this slot has different credentials.
        command = [*OWN_PYTHON, str(Path(__file__).resolve()), '--mcp-config', str(mcp_config), '--server', name]
        servers[name] = dict(type='local', command=command, timeout=server.get('timeout', 180000), enabled=True)
    rules = json.loads(deny_tools.read_text())
    if not rules:
        raise ValueError('No MCP tool exclusions configured')
    tools = {}
    for rule in rules:
        match = re.fullmatch(r'([^()]+)\(([^()]+)\)', rule)
        if match is None:
            raise ValueError('Invalid MCP exclusion: ' + rule)
        if match[1] in servers:
            tools[f'{match[1]}_{match[2]}'] = False
    write_private_json(directory / SETTINGS, dict(mcp=servers, tools=tools))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mcp-config', type=Path, required=True)
    parser.add_argument('--config-dir', type=Path)
    parser.add_argument('--deny-tools', type=Path)
    parser.add_argument('--server')
    args = parser.parse_args()
    if args.server:
        server = json.loads(args.mcp_config.read_text())['mcpServers'][args.server]
        os.execvpe(server['command'], [server['command'], *server.get('args', [])], os.environ | server['env'])
    if not args.config_dir or not args.deny_tools:
        parser.error('configuring a worker requires --config-dir and --deny-tools')
    configure(args.config_dir, args.mcp_config, args.deny_tools)
