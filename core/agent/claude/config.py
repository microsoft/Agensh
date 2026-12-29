#!/usr/bin/env python3
"""Configure a worker's Claude Code sessions: what the team adds to the user's own Claude Code.

A worker's Claude Code is the user's: its login, its model and its settings are the ones in the user's
configuration directory, which the session shares. This writes, into the worker's own configuration
directory (AGENT_CONFIG_DIR), the settings and the MCP servers that its sessions get on top of that
(`claude --settings ... --mcp-config ... --strict-mcp-config`, claude/acp.py)."""

import argparse
import json
import os
from pathlib import Path
import shlex
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_config import OWN_PYTHON, load_config, own_tools, write_private_json

# The reduced set (harness_config.own_tools), which keeps Agensh in charge of peers and scheduling: no sub-agent
# tools. Skills and local coding tools stay enabled.
TOOLS = ('Bash', 'Read', 'Write', 'Edit', 'Glob', 'Grep', 'NotebookEdit', 'Skill',
         'TodoWrite', 'TaskCreate', 'TaskGet', 'TaskList', 'TaskUpdate')
# Left out with AGENT_DISABLE_WEB_SEARCH=true (a benchmark without Internet access).
WEB_TOOLS = ('WebFetch', 'WebSearch')
# What waits for a user, in a session nobody is at.
USER_TOOLS = ('AskUserQuestion', 'EnterPlanMode', 'ExitPlanMode')
# What wakes a session at some time: with a wake-up that repeats a run would never end by itself. A worker waits with
# a command in the background, which wakes it as well.
WAKE_TOOLS = ('ScheduleWakeup', 'CronCreate', 'CronDelete')
# The most characters of a command's output that Claude Code can be told to read (it shows its model 128,000 of them).
BASH_OUTPUT_CHARS = 150000
SETTINGS_FILE = 'claude-settings.json'
MCP_FILE = 'claude-mcp.json'


def tool_arguments():
    """The arguments that say which of Claude Code's own tools a session has. A tool that is disallowed is not
    shown to the model, nor to its sub-agents."""
    web = os.environ.get('AGENT_DISABLE_WEB_SEARCH') != 'true'
    if own_tools():
        return ['--disallowedTools', ','.join(USER_TOOLS + WAKE_TOOLS + (() if web else WEB_TOOLS))]
    return ['--tools', ','.join(TOOLS + (WEB_TOOLS if web else ()))]


def worker_config_dir():
    """The worker's own configuration directory, or None for a session that has none (a skill's agent)."""
    directory = os.environ.get('AGENT_CONFIG_DIR')
    return Path(directory) if directory else None


def user_config_dir():
    """Where Claude Code keeps the user's configuration and every session's record."""
    return Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')


def session_environment(settings):
    """What a team session sets for Claude Code besides the user's own environment and settings."""
    values = {
        # The team's own tools are in the model's sight from the start.
        'ENABLE_TOOL_SEARCH': 'false',
        # No sub-agents in the reduced set: the tool list leaves out the Agent tool, and without base-agent
        # definitions a forked skill has no agent to run in (skill_guard.py refuses forks too).
        **({} if own_tools() else {'CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS': '1'}),
        # A worker talks to its team in the team's chat. Claude Code's own messages between sessions (`SendMessage` to what
        # `ListAgents` finds) would reach the user's sessions and other teams' workers too, and be on no record of the team's.
        # (Not a documented setting: tried with 2.1.312.)
        'CLAUDE_CODE_HARBOR_KITE': '0',
        # A team's sessions do not update the user's Claude Code under one another.
        'DISABLE_AUTOUPDATER': '1',
        # The board's tools return up to a whole board, and peers' notices come appended to tool results.
        'MAX_MCP_OUTPUT_TOKENS': str(settings.mcp_output_tokens),
        'MCP_TIMEOUT': '180000', 'MCP_TOOL_TIMEOUT': '180000',
    }
    if settings.tool_output_bytes is not None:
        values['BASH_MAX_OUTPUT_LENGTH'] = str(min(settings.tool_output_bytes, BASH_OUTPUT_CHARS))
    if settings.prompt_tokens is not None:
        values['CLAUDE_CODE_MAX_CONTEXT_TOKENS'] = str(settings.prompt_tokens)
    if settings.output_tokens is not None:
        values['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(settings.output_tokens)
    if settings.compact_fraction is not None:
        values['CLAUDE_CODE_AUTO_COMPACT_WINDOW'] = str(settings.prompt_tokens)
        values['CLAUDE_AUTOCOMPACT_PCT_OVERRIDE'] = format(settings.compact_fraction * 100, '.12g')
    return values


def guard_command():
    """The hook's command, quoted for the shell Claude Code gives it to."""
    return shlex.join([*OWN_PYTHON, str(Path(__file__).resolve().with_name('skill_guard.py'))])


def session_settings(settings):
    """The settings a team session adds (`--settings`): its limits, no memory kept from one worker generation
    to the next, and the guard that keeps the team from launching teams and, in the reduced set, skills inline."""
    guard = {'matcher': 'Skill', 'hooks': [{'type': 'command', 'command': guard_command()}]}
    # Without the setting, a command's output of more than 30,000 characters is a file and a preview of it,
    # whatever BASH_MAX_OUTPUT_LENGTH says.
    output = {} if settings.tool_output_bytes is None else {
        'bashOutputMaxChars': min(settings.tool_output_bytes, BASH_OUTPUT_CHARS)}
    return {'autoMemoryEnabled': False, **output, 'env': session_environment(settings),
            'hooks': {'PreToolUse': [guard]}}


def configure(directory, mcp_config=None):
    settings = load_config(overrides={'harness': 'claude'})
    directory = Path(directory)
    write_private_json(directory / SETTINGS_FILE, session_settings(settings))
    servers = {}
    if mcp_config is not None:
        for name, source in json.loads(Path(mcp_config).read_text())['mcpServers'].items():
            servers[name] = {key: source[key] for key in ('type', 'command', 'args', 'env', 'cwd') if key in source}
    write_private_json(directory / MCP_FILE, {'mcpServers': servers})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config-dir', type=Path, required=True, help="the worker's configuration directory")
    parser.add_argument('--mcp-config', type=Path)
    args = parser.parse_args()
    configure(args.config_dir, args.mcp_config)
