#!/usr/bin/env python3
"""Configure a worker's Pi sessions: what the team adds to the user's own Pi.

A worker's Pi is the user's: its login or model provider, its model, its settings and its extensions are those
of the user's PI_CODING_AGENT_DIR, which the session shares and nothing here writes to. What the team adds are
arguments (pi/acp.py) and an extension for the session alone (pi/team.mjs), which registers the team's MCP
servers. This writes the file the extension reads them from into the worker's own configuration directory: the
account's tokens are in it, as in the worker's mcp.json.

Pi has no sub-agents, wake-ups or web tools of its own, so there is no reduced set of its tools: what a worker
has beside its four (read, bash, edit, write) and the team's comes from the user's own extensions and servers.

A server in the user's mcp.json takes the place of a registered one of the same name: `clashes` finds one that
is named as the team's are, and `agensh start` refuses to start a team of Pi workers over it."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_config import load_config, pi_agent_dir, write_private_json

SERVERS_FILE = 'pi-servers.json'


def clashes(servers=('gitea', 'mattermost', 'board'), environ=None):
    """The user's MCP configuration of Pi and the servers in it that are named as the team's are; (file, [])
    when there is none, or the file cannot be read (Pi itself then says so)."""
    path = pi_agent_dir(environ) / 'mcp.json'
    try:
        configured = json.loads(path.read_text(encoding='utf-8')).get('mcpServers')
    except (OSError, ValueError, AttributeError):
        return path, []
    return path, sorted(name for name in servers if isinstance(configured, dict) and name in configured)


def arguments(settings, role=None):
    """Pi's arguments for a team session. A worker works unattended: what the repository has for Pi to load
    (.pi/) needs a trust that nobody is there to give, so it is left out, but for its skills (pi/acp.py)."""
    result = ['--mode', 'rpc', '--no-approve', '--offline', '--extension', 'builtin:mcp']
    if settings.model:
        result += ['--model', settings.model]
    if settings.reasoning_effort:
        result += ['--thinking', 'off' if settings.reasoning_effort == 'none' else settings.reasoning_effort]
    if os.environ.get('AGENT_DISABLE_WEB_SEARCH') == 'true':
        # Those that the user's extensions bring.
        result += ['--exclude-tools', '*web*']
    if role is not None:
        result += ['--append-system-prompt', str(role)]
    return result


def servers(mcp_config, deny_tools=None):
    """The team's MCP servers as Pi takes them, every tool declared to the model but those the team leaves out."""
    result = {}
    for name, server in json.loads(Path(mcp_config).read_text())['mcpServers'].items():
        # Pi's timeout is in seconds.
        result[name] = dict({key: server[key] for key in ('command', 'args', 'cwd', 'env') if key in server},
                            timeout=float(server.get('timeout', 180000)) / 1000, exposure='direct', toolExposure={})
    rules = json.loads(Path(deny_tools).read_text()) if deny_tools is not None else []
    if deny_tools is not None and not rules:
        raise ValueError('No MCP tool exclusions configured')
    for rule in rules:
        match = re.fullmatch(r'([^()]+)\(([^()]+)\)', rule)
        if match is None:
            raise ValueError('Invalid MCP exclusion: ' + rule)
        if match[1] in result:
            result[match[1]]['toolExposure'][match[2]] = 'hidden'
    return result


def configure(directory, mcp_config, deny_tools=None):
    settings = load_config(overrides={'harness': 'pi'})
    write_private_json(Path(directory) / SERVERS_FILE, dict(servers=servers(mcp_config, deny_tools),
                                                            outputBytes=settings.mcp_output_bytes))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config-dir', type=Path, required=True, help="the worker's configuration directory")
    parser.add_argument('--mcp-config', type=Path, required=True)
    parser.add_argument('--deny-tools', type=Path)
    args = parser.parse_args()
    configure(args.config_dir, args.mcp_config, args.deny_tools)
