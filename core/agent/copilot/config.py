#!/usr/bin/env python3
"""Configure a worker's Copilot sessions: what the team adds to the user's own Copilot CLI.

A worker's Copilot is the user's: its sign-in (or model provider), its model and its settings are those of
the user's COPILOT_HOME, which the session shares. Copilot speaks ACP itself (`copilot --acp`), so what the
team adds is a list of arguments, written into the worker's own configuration directory, and a few variables
(copilot/acp.py): the team's MCP servers with the tools the team does not use denied, nothing that waits for a
user, and the configured limits. A worker has all of Copilot's own tools when its pack asks for them
(AGENT_HARNESS_TOOLS=all: skills/infra/config.py, `harness_tools`), and else a reduced set: no sub-agents, no
memory kept from one worker to the next, and none of Copilot's own MCP servers."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_config import instructions_file, load_config, write_private_json

ARGUMENTS_FILE = 'copilot-args.json'
# The reduced set: Agensh owns the peers and what a worker remembers. No sub-agents (nor workflows, which start
# them), no reads of other sessions, and no memories stored in the user's account.
EXCLUDED_TOOLS = ('task', 'list_agents', 'read_agent', 'write_agent', 'run_dynamic_workflow', 'dynamic_workflows_manage',
                  'session_store_sql', 'store_memory', 'vote_memory')
# Left out with AGENT_DISABLE_WEB_SEARCH=true (a benchmark without Internet access).
WEB_TOOLS = ('web_fetch', 'web_search')
# The same of the GitHub MCP server that Copilot has built in.
GITHUB_WEB_SEARCH = ('github-mcp-server', 'web_search')


def arguments(settings, mcp_config=None, deny_tools=None, log_dir=None, own_tools=False):
    """Copilot's arguments for a team session; with `own_tools`, one that has all of Copilot's own tools."""
    if own_tools:
        result = ['--acp', '--no-auto-update', '--no-ask-user']
    else:
        result = ['--acp', '--no-auto-update', '--disable-builtin-mcps', '--no-ask-user']
        result += [f'--excluded-tools={tool}' for tool in EXCLUDED_TOOLS]
    if settings.reasoning_effort:
        result += ['--reasoning-effort', settings.reasoning_effort]
    if os.environ.get('AGENT_DISABLE_WEB_SEARCH') == 'true':
        result += [f'--deny-tool={tool}' for tool in WEB_TOOLS]
        if own_tools:
            # Not shown to the model and its sub-agents either.
            server, tool = GITHUB_WEB_SEARCH
            result += [f'--deny-tool={server}({tool})']
            result += [f'--excluded-tools={name}' for name in (*WEB_TOOLS, f'{server}-{tool}')]
    if log_dir is not None:
        # The worker's own logs, which its bridge watches for failures (acp_watchdog.py).
        result += ['--log-dir', str(log_dir)]
    if mcp_config is not None:
        result.append('--additional-mcp-config=@' + str(mcp_config))
        rules = json.loads(Path(deny_tools).read_text()) if deny_tools is not None else []
        if deny_tools is not None and not rules:
            raise ValueError('No MCP tool exclusions configured')
        for rule in rules:
            match = re.fullmatch(r'([^()]+)\(([^()]+)\)', rule)
            if match is None:
                raise ValueError('Invalid MCP exclusion: ' + rule)
            # Denied to the session and not shown to the model, which names an MCP tool <server>-<tool>.
            result += ['--deny-tool=' + rule, f'--excluded-tools={match[1]}-{match[2]}']
    return result


def provider_environment(model):
    """The provider of `model` as the run reaches it, and whether the model sees pictures (agensh/model_route.py). In the
    environment, for Copilot takes no reasoning effort for a model that a providers file declares; a model of that file's
    is named <provider>/<model>."""
    route = json.loads(os.environ.get('AGENT_MODEL_ROUTE') or 'null')
    if not route:
        return {}
    name, _, identifier = (model or '').partition('/') if route['provider'] else ('', '', model)
    if name != route['provider'] or not identifier and name:
        return {}
    if 'url' not in route:
        return {} if route['pictures'] is None else {'COPILOT_PROVIDER_VISION': str(route['pictures']).lower()}
    return {'COPILOT_PROVIDER_TYPE': 'openai', 'COPILOT_PROVIDER_WIRE_API': 'responses', 'COPILOT_PROVIDER_BASE_URL': route['url'],
            'COPILOT_PROVIDER_API_KEY': route['key'], 'COPILOT_PROVIDER_BEARER_TOKEN': '', 'COPILOT_PROVIDER_WIRE_MODEL': route['model'],
            **({'COPILOT_MODEL': identifier} if identifier else {}), 'COPILOT_PROVIDER_VISION': 'true' if route['pictures'] else 'false',
            # A providers file that the environment names would stand before these.
            'COPILOT_PROVIDERS_CONFIG': '', **route['limits']}


def session_environment(settings, config_dir=None):
    """What a team session sets for Copilot besides the user's own environment."""
    values = {'COPILOT_AUTO_UPDATE': 'false'}
    if settings.model:
        # Not as `--model`: an ACP session refuses there the names of the models of a provider of the user's own
        # (<provider>/<model>), and takes them here.
        values['COPILOT_MODEL'] = settings.model
    values.update(provider_environment(settings.model))
    if config_dir is not None:
        # The worker's role (harness_config.install_instructions puts it there for each account), beside what the user has.
        values['COPILOT_CUSTOM_INSTRUCTIONS_DIRS'] = ','.join(filter(None, (
            os.environ.get('COPILOT_CUSTOM_INSTRUCTIONS_DIRS'), str(instructions_file('copilot', config_dir).parents[2]))))
    if settings.tool_output_bytes is not None:
        values['COPILOT_LARGE_OUTPUT_THRESHOLD_BYTES'] = str(settings.tool_output_bytes)
    if settings.compact_fraction is not None:
        values['COPILOT_BACKGROUND_COMPACTION_THRESHOLD'] = format(settings.compact_fraction, '.12g')
    # For a model provider of the user's own (COPILOT_PROVIDER_BASE_URL); Copilot's own models have their limits.
    if settings.prompt_tokens is not None:
        values['COPILOT_PROVIDER_MAX_PROMPT_TOKENS'] = str(settings.prompt_tokens)
    if settings.output_tokens is not None:
        values['COPILOT_PROVIDER_MAX_OUTPUT_TOKENS'] = str(settings.output_tokens)
    return values


def configure(directory, mcp_config=None, deny_tools=None, log_dir=None):
    settings = load_config(overrides={'harness': 'copilot'})
    own_tools = os.environ.get('AGENT_HARNESS_TOOLS') == 'all'
    write_private_json(Path(directory) / ARGUMENTS_FILE, arguments(settings, mcp_config, deny_tools, log_dir, own_tools))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config-dir', type=Path, required=True, help="the worker's configuration directory")
    parser.add_argument('--mcp-config', type=Path)
    parser.add_argument('--deny-tools', type=Path)
    parser.add_argument('--log-dir', type=Path)
    args = parser.parse_args()
    configure(args.config_dir, args.mcp_config, args.deny_tools, args.log_dir)
