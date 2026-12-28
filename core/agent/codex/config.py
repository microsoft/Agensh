#!/usr/bin/env python3
"""Configure a worker's Codex sessions: what the team adds to the user's own Codex.

A worker's Codex is the user's: its login, its model provider and its settings are those of the user's
CODEX_HOME, which the session shares. What the team adds is given to the app-server as configuration
overrides when it starts (`codex app-server -c key=value ...`, codex/acp.py). This writes that list of
arguments into the worker's own configuration directory. No credential is among them (a command line can be
read by every user of the host): the MCP servers take the account's tokens from the environment the bridge
gives the session.

Codex merges an override into what the user's configuration has under the same key. An MCP server of the
user's own that is named as one of the team's (`gitea`, `mattermost`, `board`) would so be mixed with the
team's, and Codex refuses the mixture or runs the wrong server: `clashes` finds such a server, and
`agensh start` refuses to start a team of Codex workers over it."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tomllib
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_config import load_config, own_tools, write_private_json

ARGUMENTS_FILE = 'codex-args.json'
# What the MCP template holds of the account's credentials: left out of the arguments.
CREDENTIALS = ('GITEA_ACCESS_TOKEN', 'MATTERMOST_TOKEN', 'BOARD_TOKEN')
# The bridge's per-generation variables that the team's MCP servers read (core/agent/mcp/): Codex starts a
# server with the configured environment only, so they are passed on by name.
SESSION_VARIABLES = ('ACP_TURN_ID', 'WORKER_ACCOUNT', *CREDENTIALS)
# How the user's environment says to reach a Gitea of the user's own that is not on this host: passed on by name
# too, since a proxy's address may hold a password.
NETWORK_VARIABLES = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy',
                     'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS')
# What a worker's commands need of the session's environment to work in the team: its account and tokens, its
# Git configuration, its temporary directory, the marks its processes are found by (processes.py, and the
# run's, agensh/util.py), and that no proxy stands before the services on this host.
COMMAND_VARIABLES = ('GITEA_TOKEN', *SESSION_VARIABLES, 'GIT_CONFIG_GLOBAL', 'GIT_TERMINAL_PROMPT', 'TMPDIR',
                     'AGENSH_WORKER', 'AGENSH_WORKER_TAG', 'AGENSH_RUN_ID', 'NO_PROXY', 'no_proxy')


# The MCP server the skill's installer adds to the user's Codex (agensh/install.py, CODEX_SERVER).
STATUS_SERVER = 'agensh'


def clashes(servers=('gitea', 'mattermost', 'board'), environ=None):
    """The user's Codex configuration file and the MCP servers in it that are named as the team's are;
    (file, []) when there is none, or the file cannot be read as TOML (Codex itself then says so)."""
    env = os.environ if environ is None else environ
    path = Path(env.get('CODEX_HOME') or Path(env.get('HOME') or Path.home()) / '.codex') / 'config.toml'
    try:
        configured = tomllib.loads(path.read_text(encoding='utf-8')).get('mcp_servers')
    except (OSError, ValueError):
        return path, []
    return path, sorted(name for name in servers if isinstance(configured, dict) and name in configured)


def toml(value):
    """A value as TOML, on one line: what `-c key=value` takes."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return '[' + ', '.join(toml(item) for item in value) + ']'
    if isinstance(value, dict):
        return '{ ' + ', '.join(f'{json.dumps(str(key))} = {toml(item)}' for key, item in value.items()) + ' }'
    raise ValueError(f'no TOML for {value!r}')


def overrides(settings, mcp_config=None, deny_tools=None):
    """The configuration a team session adds, as {dotted key: value}."""
    values = {
        # The worker works unattended, as this user.
        'approval_policy': 'never', 'sandbox_mode': 'danger-full-access',
        'check_for_update_on_startup': False,
        # The reduced set (harness_config.own_tools): Agensh owns the peers and the continuation of work.
        **({} if own_tools() else {'features.multi_agent': False, 'features.goals': False}),
        # The board's tools return up to a whole board, and peers' notices come appended to tool results.
        'tool_output_token_limit': settings.mcp_output_tokens,
    }
    if settings.model:
        values['model'] = settings.model
    if settings.reasoning_effort:
        values['model_reasoning_effort'] = settings.reasoning_effort
    if settings.prompt_tokens is not None:
        values['model_context_window'] = settings.prompt_tokens
    if settings.compact_tokens is not None:
        values['model_auto_compact_token_limit'] = settings.compact_tokens
    if os.environ.get('AGENT_DISABLE_WEB_SEARCH') == 'true':
        values['web_search'] = 'disabled'
    # What the run's pack adds (skills/infra/config.py, `codex_config`).
    values.update(json.loads(os.environ.get('AGENT_CODEX_CONFIG') or '{}'))
    if clashes((STATUS_SERVER,))[1]:
        # A worker's session has no terminal, and so no status line.
        values[f'mcp_servers.{STATUS_SERVER}.enabled'] = False
    servers = {}
    if mcp_config is not None:
        for name, server in json.loads(Path(mcp_config).read_text())['mcpServers'].items():
            timeout = float(server.get('timeout', 180000)) / 1000
            servers[name] = {key: server[key] for key in ('command', 'args', 'cwd') if key in server}
            servers[name]['env'] = {key: value for key, value in (server.get('env') or {}).items()
                                    if key not in CREDENTIALS}
            servers[name].update(startup_timeout_sec=timeout, tool_timeout_sec=timeout, required=True,
                                 env_vars=[*SESSION_VARIABLES, *NETWORK_VARIABLES])
        if deny_tools is not None:
            rules = json.loads(Path(deny_tools).read_text())
            if not rules:
                raise ValueError('No MCP tool exclusions configured')
            for rule in rules:
                match = re.fullmatch(r'([^()]+)\(([^()]+)\)', rule)
                if match is None:
                    raise ValueError('Invalid MCP exclusion: ' + rule)
                server, tool = match.groups()
                if server in servers:
                    servers[server].setdefault('disabled_tools', []).append(tool)
    for name, server in servers.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            raise ValueError('Invalid MCP server name: ' + name)
        for key, value in server.items():
            values[f'mcp_servers.{name}.{key}'] = value
    return values


def command_environment(policy, environ=None):
    """What a thread's configuration adds to `policy`, the user's own `shell_environment_policy`: the variables
    the team needs in a worker's commands, by name. What the user keeps from the commands Codex runs is kept
    from a worker's. The values are the thread's and not the app-server's arguments: tokens are among them.
    Codex applies `set` after what is excluded and before what alone is included, so that a policy which
    names what is included has to name these too."""
    env = os.environ if environ is None else environ
    names = [*COMMAND_VARIABLES, *filter(None, env.get('AGENT_WORKER_ENV', '').split(','))]
    if urlsplit(env.get('GITEA_HOST', '')).hostname not in (None, '127.0.0.1', 'localhost', '::1'):
        names += NETWORK_VARIABLES
    # A skill's own agent has no worker's environment; it launches no team either, and its Git asks nobody.
    values = {'AGENSH_WORKER': '1', 'GIT_TERMINAL_PROMPT': '0', **{name: env[name] for name in names if name in env}}
    added = {'set': {**(policy.get('set') or {}), **values}}
    if policy.get('include_only'):
        added['include_only'] = [*policy['include_only'], *values]
    if 'include' in (policy.get('filters') or {}).values():
        # Codex refuses two filters that differ in case alone.
        filters = added['filters'] = dict(policy['filters'])
        spelled = {pattern.lower(): pattern for pattern in filters}
        filters.update((spelled.setdefault(name.lower(), name), 'include') for name in values)
    return {f'shell_environment_policy.{key}': value for key, value in added.items()}


def arguments(settings, mcp_config=None, deny_tools=None):
    """The app-server's arguments for a team session."""
    result = []
    for key, value in overrides(settings, mcp_config, deny_tools).items():
        result += ['-c', f'{key}={toml(value)}']
    return result


def configure(directory, mcp_config=None, deny_tools=None):
    settings = load_config(overrides={'harness': 'codex'})
    write_private_json(Path(directory) / ARGUMENTS_FILE, arguments(settings, mcp_config, deny_tools))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config-dir', type=Path, required=True, help="the worker's configuration directory")
    parser.add_argument('--mcp-config', type=Path)
    parser.add_argument('--deny-tools', type=Path)
    args = parser.parse_args()
    configure(args.config_dir, args.mcp_config, args.deny_tools)
