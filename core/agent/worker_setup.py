#!/usr/bin/env python3
"""Prepare one worker of a team on this system, and start its bridge.

    worker_setup.py        (its settings are the environment's; the team's launcher sets them)

The worker's files are written into its own directory (AGENT_SLOT_DIR/config): its role (AGENTS.md: the
run's role with the worker's own values, what the run's skills tell the workers, and the task's brief) and
its MCP servers (mcp.json). The bridge then gives each generation of the worker its account's name and
credentials in them, and runs the harness's setup on the result (worker_session.py, acp_bridge.py). The
harness is the one named by AGENT_HARNESS, as it is installed on this system: it runs as this user, in the
worker's checkout of the team's repository.

    AGENT_NAME, AGENT_HARNESS           the worker's slot and its harness (claude, codex, copilot, pi or opencode)
    AGENT_SLOT_DIR, AGENT_WORKSPACE     the worker's own directory, and its checkout of the team's repository
    ACP_SOCKET_PATH                     the bridge's socket, which the worker's router connects to
    ACP_TRAJECTORY_DIR                  where the worker's generations are archived
    ACP_IDENTITY_FILE                   the slot's current account, as the identity service keeps it
    AGENSH_RUN_CONTROL_FILE             the run's clock and its Mattermost team and channel
    ROLE_PROMPT_FILE                    the run's role, as its skills wrote it (prompts/agents.md)
    SKILL_BRIEFS_FILE, BENCHMARK_BRIEF_FILE   what the run's skills tell the workers, and a task's standing brief
    TASK_BRIEF_FILE                     where the kickoff's request is recorded, for a session to read again
    GITEA_HOST, GITEA_ORG, REPOS, MATTERMOST_HOST, BOARD_SERVICE_URL, BOARD_IDS   the team's services
    BOARD_TOKEN                         what the run's board takes a request with
    TEAM_WORKERS, TASK_CHANNEL_NAME     the team's size (for the bridge) and its channel
    AGENT_NODE, GITEA_MCP_BIN, MATTERMOST_MCP_BIN   what the MCP servers run with (installed with the skill)
    BOARD_EDITS, BOARD_CLAIM_TTL_SECONDS, REPLACE_RETIRED, DIRECT_MESSAGES, AGENT_HARNESS_TOOLS   what of the run's
                                        settings the MCP servers follow
    AGENT_WORKER_ENV                    the names of the variables the run gives each worker (codex/config.py)
    ACP_HARNESS_COMMAND                 a JSON list: an ACP agent to run in place of the harness's adapter
"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

AGENT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AGENT_DIR))
from harness_config import HARNESSES, OWN_PYTHON, load_config, mcp_tool_prefixes, write_private

PLACEHOLDER = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')
# The harnesses that are told which MCP tools the team does not use (the others see only the allowed ones).
DENY_TOOLS = ('codex', 'copilot', 'pi', 'opencode')


def required(name):
    value = os.environ.get(name)
    if not value:
        sys.exit(f'[worker-setup] FATAL: {name} required')
    return value


def substitute(text, values, strict=False):
    """Put `values` in for ${NAME} in one pass, so that nothing a value holds is read as a template. Any
    other ${NAME} stays as it is (a shell example in a prompt, say), or with `strict` is an error."""
    def replace(match):
        name = match.group(1)
        if name in values:
            return str(values[name])
        if strict:
            raise KeyError(name)
        return match.group(0)
    return PLACEHOLDER.sub(replace, text)


def without_empty(text, values):
    """Take out of `text` the lines that hold only a ${NAME} whose value in `values` is empty, each with the
    empty line before it: a role without that part (a task with no standing brief, a run whose skills tell
    the workers nothing) has no gap, and no placeholder, where it would be."""
    empty = {'${' + name + '}' for name, value in values.items() if not str(value).strip()}
    lines = []
    for line in text.split('\n'):
        if line.strip() in empty:
            if lines and not lines[-1].strip():
                lines.pop()
            continue
        lines.append(line)
    return '\n'.join(lines)


def read(name, default=''):
    path = os.environ.get(name)
    return Path(path).read_text(encoding='utf-8') if path and Path(path).is_file() else default


def render_role(values):
    """The worker's role: the run's skills wrote it, with the task's own parts in it; the worker's own values,
    what the run's skills tell the workers and the task's brief go in here."""
    role_file = Path(required('ROLE_PROMPT_FILE'))
    if not role_file.is_file():
        sys.exit(f"[worker-setup] FATAL: the run's role {role_file} is missing")
    role = role_file.read_text(encoding='utf-8')
    # A part of the task's left in it: the run's skills check for that, so this is a role written some other way.
    missing = sorted(set(re.findall(r'\$\{(?:WORKER|ROLE)_[A-Z0-9_]*\}', role)))
    if missing:
        sys.exit(f"[worker-setup] FATAL: the role still has {' '.join(missing)}: the run's skills left the task's part out")
    # What the skills tell the workers goes in first, so that it may name the worker's values too; the task's
    # brief goes in with them, in one pass, so that task text is never read as a template. The Mattermost team
    # and channel (${MM_TEAM_ID}, ${TASK_CHANNEL_ID}) are the bridge's to fill in, once the run has them, and so
    # is the team's size (${TEAM_WORKERS}, ${LAST_WORKER}), which can be another for the slot's next agent.
    briefs = {'SKILL_BRIEFS': read('SKILL_BRIEFS_FILE').rstrip('\n'),
              'BENCHMARK_BRIEF': read('BENCHMARK_BRIEF_FILE').rstrip('\n')}
    role = without_empty(role, briefs)
    role = substitute(role, {'SKILL_BRIEFS': briefs['SKILL_BRIEFS']})
    return substitute(role, values | {'BENCHMARK_BRIEF': briefs['BENCHMARK_BRIEF']})


def unchecked(gitea):
    """Whether the Gitea MCP server may leave the server's certificate unchecked ("true" or "false"): only
    where there is none (http) or the server is this host. The user's own Gitea elsewhere (`agensh gitea use`)
    is checked, as the worker's git checks it: whoever answered in its place would get the worker's token."""
    address = urlsplit(gitea)
    return 'true' if address.scheme != 'https' or address.hostname in ('127.0.0.1', 'localhost', '::1') else 'false'


def render_mcp(values):
    """The worker's MCP servers (config/mcp.json.tmpl): Gitea, Mattermost and the shared context board, each
    behind the notice wrapper. The account's tokens are the bridge's to fill in, for each generation."""
    template = json.loads((AGENT_DIR / 'config/mcp.json.tmpl').read_text())

    def fill(value):
        if isinstance(value, str):
            return substitute(value, values, strict=True)
        if isinstance(value, list):
            return [fill(item) for item in value]
        if isinstance(value, dict):
            return {key: fill(item) for key, item in value.items()}
        return value

    servers = fill(template)
    if not os.environ.get('BOARD_SERVICE_URL'):
        del servers['mcpServers']['board']
    # The team's services are on this host: a server that is started with its configured environment only
    # (Codex's) must still know that no proxy of the user's stands before them.
    for server in servers['mcpServers'].values():
        for name in ('NO_PROXY', 'no_proxy'):
            if os.environ.get(name):
                server['env'].setdefault(name, os.environ[name])
        if os.environ.get('AGENT_HARNESS_TOOLS') == 'all' or os.environ.get('AGENT_HARNESS') == 'codex':
            # Who makes a call, the worker or a sub-agent of its (acp_events.py keeps it beside the socket).
            server['env']['MCP_CALLERS_FILE'] = values['ACP_SOCKET_DIR'] + '/callers.json'
        if os.environ.get('DIRECT_MESSAGES'):
            server['env']['DIRECT_MESSAGES'] = os.environ['DIRECT_MESSAGES']
    for name, value in (('BOARD_EDITS', 'true'), ('REPLACE_RETIRED', 'always')):
        if os.environ.get(name) == value and 'board' in servers['mcpServers']:
            servers['mcpServers']['board']['env'][name] = value
    if os.environ.get('BOARD_CLAIM_TTL_SECONDS') and 'board' in servers['mcpServers']:
        servers['mcpServers']['board']['env']['BOARD_CLAIM_TTL_SECONDS'] = os.environ['BOARD_CLAIM_TTL_SECONDS']
    for name, path in (('AGENT_NODE', values['AGENT_NODE']), ('GITEA_MCP_BIN', values['GITEA_MCP_BIN']),
                       ('MATTERMOST_MCP_BIN', values['MATTERMOST_MCP_BIN'])):
        if not os.access(path, os.X_OK):
            sys.exit(f'[worker-setup] FATAL: {name}={path} is not an executable: install the skill again (install.sh)')
    return json.dumps(servers, indent=2) + '\n'


def main():
    harness = required('AGENT_HARNESS')
    if harness not in HARNESSES:
        sys.exit('[worker-setup] FATAL: AGENT_HARNESS must be ' + ', '.join(HARNESSES))
    settings = load_config(overrides={'harness': harness})
    name = required('AGENT_NAME')
    slot = Path(required('AGENT_SLOT_DIR')).resolve()
    socket_path = Path(required('ACP_SOCKET_PATH'))
    config = slot / 'config'
    for directory in (config, slot / 'state', socket_path.parent, Path(required('ACP_TRAJECTORY_DIR'))):
        directory.mkdir(parents=True, exist_ok=True)
    for variable in ('AGENT_WORKSPACE', 'ACP_IDENTITY_FILE', 'AGENSH_RUN_CONTROL_FILE', 'GITEA_HOST', 'GITEA_ORG'):
        required(variable)
    values = dict(
        AGENT_NAME=name, AGENT_HARNESS=harness, AGENT_DIR=str(AGENT_DIR),
        GITEA_ORG=os.environ['GITEA_ORG'],
        REPO=(os.environ.get('REPOS') or 'main').split(',')[0].strip() or 'main',
        TASK_CHANNEL_NAME=os.environ.get('TASK_CHANNEL_NAME', ''),
        GITEA_HOST=os.environ['GITEA_HOST'].rstrip('/'), MATTERMOST_HOST=os.environ.get('MATTERMOST_HOST', '').rstrip('/'),
        BOARD_SERVICE_URL=os.environ.get('BOARD_SERVICE_URL', ''), BOARD_IDS=os.environ.get('BOARD_IDS', ''),
        BOARD_TOKEN=os.environ.get('BOARD_TOKEN', ''), GITEA_INSECURE=unchecked(os.environ['GITEA_HOST']),
        TASK_FILE=os.environ.get('TASK_BRIEF_FILE', ''), WORKSPACE=os.environ['AGENT_WORKSPACE'],
        ACP_SOCKET_DIR=str(socket_path.parent), MCP_OUTPUT_BYTES=str(settings.mcp_output_bytes),
        AGENT_NODE=required('AGENT_NODE'), GITEA_MCP_BIN=required('GITEA_MCP_BIN'),
        MATTERMOST_MCP_BIN=required('MATTERMOST_MCP_BIN'),
        **mcp_tool_prefixes(harness))
    write_private(config / 'AGENTS.md', render_role(values), 0o644)
    write_private(config / 'mcp.json', render_mcp(values))

    # The harness keeps what a session is configured with per account: the bridge reruns this after installing
    # each generation's identity. Run here once, it says at once what is wrong with the settings.
    setup = [*OWN_PYTHON, str(AGENT_DIR / harness / 'config.py'), '--config-dir', str(config),
             '--mcp-config', str(config / 'mcp.json')]
    if harness in DENY_TOOLS:
        setup += ['--deny-tools', str(AGENT_DIR / 'config/mcp_deny_tools.json')]
    env = dict(os.environ, AGENT_CONFIG_DIR=str(config))
    if harness == 'copilot':
        # Its own log directory, which the bridge watches for failures of the session.
        env['COPILOT_LOG_DIR'] = str(slot / 'logs/copilot')
        setup += ['--log-dir', env['COPILOT_LOG_DIR']]
    env['ACP_HARNESS_SETUP'] = json.dumps(setup)
    done = subprocess.run(setup, env=env)
    if done.returncode:
        sys.exit(f'[worker-setup] FATAL: the {harness} setup failed (exit {done.returncode})')
    command = json.loads(os.environ.get('ACP_HARNESS_COMMAND') or 'null') or [
        *OWN_PYTHON, str(AGENT_DIR / harness / 'acp.py')]
    # The bridge handles SIGTERM, native cancellation and the generation's archive.
    os.execve(sys.executable, [*OWN_PYTHON, str(AGENT_DIR / 'acp_bridge.py'), str(socket_path), '--', *command], env)


if __name__ == '__main__':
    main()
