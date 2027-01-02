"""Resolve the settings of the harness a team's workers run, and where each harness keeps what a session needs.

A worker runs the harness the skill was called from (Claude Code, Codex or Copilot) or the one that was named
(Pi and Antigravity CLI too), as it is installed and configured on this system: its login, its model and its own limits. A
setting given here (a model, a reasoning effort, a context or output budget) overrides the harness's own for
the team's sessions; one left out is the harness's.
"""

from dataclasses import dataclass
import http.client
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import urllib.request
from functools import lru_cache

DEFAULT_CONFIG = Path(__file__).resolve().parent / 'config/harness.json'
HARNESSES = ('claude', 'codex', 'copilot', 'pi', 'agy')
# How a program of this directory starts another: without the user's PYTHONPATH, which may name packages of
# another Python. The harness and the commands it runs keep it. Its files are UTF-8, whatever the user's locale is.
OWN_PYTHON = (sys.executable, '-E', '-X', 'utf8')
# The npm package of each harness that a benchmark's team image installs (agy is no npm package).
PACKAGES = {'copilot': '@github/copilot', 'codex': '@openai/codex', 'claude': '@anthropic-ai/claude-code',
            'pi': '@earendil-works/pi-coding-agent'}
# The command of each harness on this system; <HARNESS>_BIN names another.
BINARIES = {'claude': 'claude', 'codex': 'codex', 'copilot': 'copilot', 'pi': 'pi', 'agy': 'agy'}
# Where a harness's latest release is looked up (the package's `latest` tag); HARNESS_REGISTRY names another.
REGISTRY = 'https://registry.npmjs.org'
# The releases this tree was last run with. A newer one may change what its adapter relies on (Claude Code's
# stream-json events, Codex's app-server protocol, Copilot's options, Pi's RPC mode, what agy takes with a session's `_meta`).
VERIFIED_VERSIONS = {'copilot': '1.0.129', 'codex': '0.180.0', 'claude': '2.1.312', 'pi': '1.11.0', 'agy': '1.6.7'}
# What a tool result may hold when no budget is configured: the board's tools return up to a whole board.
MCP_OUTPUT_BYTES = 1048576
VERSION = re.compile(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?'
                     r'(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?')
EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
# One variable per setting. ANTHROPIC_MODEL is deliberately not read here: it is the user's own setting of
# Claude Code, which a worker's session inherits like the rest of the user's configuration.
ENV_FIELDS = {
    'harness': 'AGENT_HARNESS',
    'model': 'LLM_MODEL',
    'reasoning_effort': 'REASONING_EFFORT',
    'prompt_tokens': 'PROMPT_TOKENS',
    'output_tokens': 'OUTPUT_TOKENS', 'tool_output_bytes': 'TOOL_OUTPUT_BYTES',
    'compact_fraction': 'COMPACT_FRACTION',
}
# What a harness sets in the commands it runs for the session it serves: a worker is a session of its own,
# so none of it may reach the workers a team is launched with from inside such a session.
SESSION_VARIABLES = (
    'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_SSE_PORT',
    'CLAUDE_CODE_MESSAGING_SOCKET', 'CLAUDE_CODE_MESSAGING_TOKEN', 'CLAUDE_CODE_CHILD_SESSION',
    'CLAUDE_CODE_EXECPATH', 'CLAUDE_CODE_SESSION_ATTENDED', 'CLAUDE_PID', 'CLAUDE_EFFORT',
    'CODEX_THREAD_ID', 'CODEX_SESSION_ID',
    'COPILOT_CLI', 'COPILOT_AGENT_SESSION_ID',
    'ANTIGRAVITY_AGENT', 'ANTIGRAVITY_AGENTAPI_EXE', 'ANTIGRAVITY_APP_DATA_DIR', 'ANTIGRAVITY_CONVERSATION_ID',
    'ANTIGRAVITY_CSRF_TOKEN', 'ANTIGRAVITY_LS_ADDRESS', 'ANTIGRAVITY_LS_VERSION', 'ANTIGRAVITY_PROJECT_ID',
    'ANTIGRAVITY_ROOT_CONVERSATION_ID', 'ANTIGRAVITY_SOURCE_METADATA', 'ANTIGRAVITY_TRAJECTORY_ID',
)

# What points Git at a repository other than the one a command is run in (a hook's environment has them): every
# worker's Git, the bridge's included, would act on that one. agensh/util.py has the same list for the
# launcher's own commands.
GIT_REPOSITORY_VARIABLES = (
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_COMMON_DIR', 'GIT_NAMESPACE', 'GIT_PREFIX', 'GIT_QUARANTINE_PATH',
)

# What is the user's own of Git's environment and must not become a worker's: whom Git asks for a password (a
# prompt in the user's editor, which nobody answers), and who a commit is by.
GIT_USER_VARIABLES = (
    'GIT_ASKPASS', 'SSH_ASKPASS', 'SSH_ASKPASS_REQUIRE', 'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_AUTHOR_DATE',
    'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL', 'GIT_COMMITTER_DATE',
)

# What configures Git from the environment above every file, or names a program for Git to start: a worker's Git
# would have an identity, a credential helper or a program of the user's, whatever its own configuration says.
# What says how a server is reached and trusted (a proxy, a certificate authority, the ssh command) stays.
GIT_OVERRIDE_VARIABLES = (
    'GIT_CONFIG', 'GIT_CONFIG_COUNT', 'GIT_CONFIG_PARAMETERS', 'GIT_EXTERNAL_DIFF',
    'GIT_EDITOR', 'GIT_SEQUENCE_EDITOR', 'GIT_PAGER', 'GIT_EXEC_PATH', 'GIT_TEMPLATE_DIR',
)
GIT_OVERRIDE_PREFIXES = ('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_')


def not_a_workers(name):
    """Whether a variable of Git's is the user's own and no worker's (the three lists above)."""
    return (name in GIT_REPOSITORY_VARIABLES or name in GIT_USER_VARIABLES or name in GIT_OVERRIDE_VARIABLES
            or name.startswith(GIT_OVERRIDE_PREFIXES))


def exact_version(value):
    if not isinstance(value, str) or VERSION.fullmatch(value) is None:
        raise ValueError('Harness version must be an exact release, such as 1.2.3')
    return value


# The worker's MCP servers (config/mcp.json.tmpl). A prompt names their tools with ${MCP_<SERVER>}.
MCP_SERVERS = ('board', 'gitea', 'mattermost')


def mcp_tool_prefix(kind, server):
    """What the harness puts before an MCP server's tool names, so the model calls `board_write` of the
    board server as `board-board_write` under Copilot and as `mcp__board__board_write` under Claude Code,
    Codex and Pi, and as `mcp_board_board_write` under agy."""
    if kind not in HARNESSES:
        raise ValueError('Harness must be claude, codex, copilot, pi or agy')
    if kind == 'agy':
        return f'mcp_{server}_'
    return f'{server}-' if kind == 'copilot' else f'mcp__{server}__'


def mcp_tool_prefixes(kind):
    """${MCP_BOARD}, ${MCP_GITEA} and ${MCP_MATTERMOST} for the harness, as prompts name them."""
    return {f'MCP_{server.upper()}': mcp_tool_prefix(kind, server) for server in MCP_SERVERS}


def own_tools(environ=None):
    """Whether this session has all of its harness's own tools, sub-agents among them, as the user has them
    (AGENT_HARNESS_TOOLS=all: the run's pack asks for it, skills/infra/config.py `harness_tools`). A worker of
    another pack and a skill's own agent, which has no worker's configuration, have the reduced set."""
    env = os.environ if environ is None else environ
    return env.get('AGENT_HARNESS_TOOLS') == 'all' and bool(env.get('AGENT_CONFIG_DIR'))


def harness_binary(kind, environ=None):
    """The harness's command on this system: <HARNESS>_BIN, else the one on PATH. None when it has none."""
    env = os.environ if environ is None else environ
    named = env.get(kind.upper() + '_BIN')
    if named:
        return shutil.which(named, path=env.get('PATH'))
    return shutil.which(BINARIES[kind], path=env.get('PATH'))


def mcp_clashes(kind, environ=None):
    """What of the user's own harness configuration would be mixed with the team's MCP servers: the file
    and the names of the servers in it that are named as the team's are, or None when nothing is. Codex
    merges its configuration so, and in Pi the user's server takes the place of the team's; agy gives the team's another name: Claude Code is
    given the team's servers alone, and Copilot's additional configuration takes the place of a server of
    the same name."""
    if kind not in ('codex', 'pi', 'agy'):
        return None
    spec = importlib.util.spec_from_file_location(f'agensh_{kind}_config', Path(__file__).resolve().parent / kind / 'config.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path, names = module.clashes(MCP_SERVERS, environ)
    return (path, names) if names else None


# What `agensh gitea use` reads from the user's environment and no process of a team is to have: a worker's
# `env` would print the administrator's token into its session's record.
LAUNCHER_VARIABLES = ('AGENSH_GITEA_TOKEN',)


def clean_environment(environ=None):
    """The environment a team's processes start from: the caller's, without what belongs to the harness
    session the team is launched from (SESSION_VARIABLES), to the launcher alone (LAUNCHER_VARIABLES) or to
    the user's own Git (not_a_workers)."""
    env = dict(os.environ if environ is None else environ)
    for name in SESSION_VARIABLES + LAUNCHER_VARIABLES:
        env.pop(name, None)
    return {name: value for name, value in env.items() if not not_a_workers(name)}


@lru_cache(maxsize=8)
def latest_version(kind):
    """The release the registry's `latest` tag names for the harness's package."""
    package = PACKAGES[kind]
    registry = (os.environ.get('HARNESS_REGISTRY') or REGISTRY).rstrip('/')
    try:
        with urllib.request.urlopen(registry + '/' + package.replace('/', '%2f') + '/latest', timeout=30) as response:
            return exact_version(json.load(response)['version'])
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
        raise ValueError(f'Cannot find the latest release of {package} at {registry} ({error}); '
                         'name a release instead') from None


def positive_integer(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(name + ' must be a positive integer')
    try:
        result = int(value)
    except ValueError:
        raise ValueError(name + ' must be a positive integer') from None
    if result <= 0:
        raise ValueError(name + ' must be a positive integer')
    return result


def write_private(path, text, mode=0o600):
    """Publish a file of a worker's configuration whole: written under an unused name and renamed into place,
    so a session that starts meanwhile never reads half of it."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, 'w') as output:
            output.write(text)
            output.flush()
            os.fchmod(output.fileno(), mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def write_private_json(path, value):
    write_private(path, json.dumps(value, indent=2) + '\n')


@dataclass(frozen=True)
class HarnessConfig:
    harness: str
    model: str | None
    reasoning_effort: str | None
    prompt_tokens: int | None
    output_tokens: int | None
    tool_output_bytes: int | None
    compact_fraction: float | None

    @property
    def compact_tokens(self):
        if self.compact_fraction is None or self.prompt_tokens is None:
            return None
        return int(self.prompt_tokens * self.compact_fraction)

    @property
    def mcp_output_bytes(self):
        """What a result of the team's MCP tools may hold: the configured budget, else a whole board."""
        return self.tool_output_bytes or MCP_OUTPUT_BYTES

    @property
    def mcp_output_tokens(self):
        return max(1, self.mcp_output_bytes // 4)


def load_config(overrides=None, environ=None):
    """The harness settings: the defaults file, then the one HARNESS_CONFIG names, then the environment, then
    `overrides`. The harness itself has no default: the launcher names the one the skill was called from."""
    env = os.environ if environ is None else environ
    defaults = json.loads(DEFAULT_CONFIG.read_text())
    if env.get('HARNESS_CONFIG'):
        supplied = json.loads(Path(env['HARNESS_CONFIG']).expanduser().read_text())
        if not isinstance(supplied, dict):
            raise ValueError('Harness configuration must be a JSON object')
        supplied.pop('version', None)       # Agensh 1.5 had the harness's release there
        unknown = set(supplied) - set(defaults)
        if unknown:
            raise ValueError('Unknown harness configuration fields: ' + ', '.join(sorted(unknown)))
        defaults.update(supplied)
    for key, name in ENV_FIELDS.items():
        if env.get(name):
            defaults[key] = env[name]
    defaults.update({key: value for key, value in (overrides or {}).items() if value is not None})
    harness = defaults['harness']
    if harness not in HARNESSES:
        raise ValueError('AGENT_HARNESS must be claude, codex, copilot, pi or agy'
                         + ('' if harness else ' (none was named or detected)'))
    model = defaults['model']
    if model in (None, ''):
        model = None
    elif not isinstance(model, str) or not model.strip() or any(c in model for c in '\r\n\0'):
        raise ValueError('model must be a single-line string')
    else:
        model = model.strip()
    effort = defaults['reasoning_effort']
    if effort in (None, ''):
        effort = None
    else:
        effort = 'none' if effort == 'off' else effort
        if effort not in EFFORTS:
            raise ValueError('reasoning_effort must be ' + ', '.join(EFFORTS))
        if harness == 'claude' and effort in ('none', 'minimal'):
            raise ValueError('Claude Code supports low, medium, high, xhigh or max effort')
    prompt = defaults['prompt_tokens']
    if isinstance(prompt, bool):
        raise ValueError('prompt_tokens must be a number of tokens')
    prompt = None if prompt in (None, '', 0, '0') else positive_integer('prompt_tokens', prompt)
    if prompt is not None and prompt <= 16384:
        raise ValueError('prompt_tokens must leave more than 16384 tokens of context')
    output = defaults['output_tokens']
    if isinstance(output, bool):
        raise ValueError('output_tokens must be null or a positive integer')
    output = None if output in (None, '', 0, '0') else positive_integer('output_tokens', output)
    if output is not None and prompt is not None and output >= prompt:
        raise ValueError('output_tokens must be smaller than prompt_tokens')
    tool_bytes = defaults['tool_output_bytes']
    if isinstance(tool_bytes, bool):
        raise ValueError('tool_output_bytes must be a number of bytes')
    tool_bytes = None if tool_bytes in (None, '', 0, '0') else positive_integer('tool_output_bytes', tool_bytes)
    fraction = defaults['compact_fraction']
    if fraction in (None, '', 'null'):
        fraction = None
    else:
        if isinstance(fraction, bool):
            raise ValueError('compact_fraction must be null or a number between 0 and 0.95')
        fraction = float(fraction)
        if not math.isfinite(fraction) or not 0 < fraction < 0.95:
            raise ValueError('compact_fraction must be null or a number between 0 and 0.95')
        if prompt is None:
            raise ValueError('compact_fraction needs prompt_tokens: it is a share of that window')
    if harness == 'claude' and fraction is not None and not 100000 <= prompt <= 1000000:
        raise ValueError('Claude Code requires a 100000–1000000-token auto-compaction window')
    if harness == 'pi' and (prompt, output, fraction) != (None, None, None):
        raise ValueError("Pi has its context window, its output limit and its compaction from its own settings "
                         "(models.json, settings.json): prompt_tokens, output_tokens and compact_fraction are not for it")
    if harness == 'agy' and (prompt, output, fraction) != (None, None, None):
        raise ValueError('agy has its context window, its output limit and its compaction from the model: '
                         'prompt_tokens, output_tokens and compact_fraction are not for it')
    return HarnessConfig(harness, model, effort, prompt, output, tool_bytes, fraction)


def instructions_file(harness, config_dir):
    """Where a worker's role is put for a harness that reads its instructions from a directory: Copilot reads
    only *.instructions.md from an extra directory (COPILOT_CUSTOM_INSTRUCTIONS_DIRS), and lists any AGENTS.md
    there as a file to read, so the directory holds only this file. The others are given the role when their
    session starts (claude/acp.py, codex/acp.py, pi/acp.py, agy/acp.py) and need no file of their own."""
    if harness != 'copilot':
        return None
    return Path(config_dir) / 'instructions/.github/instructions/agensh-team.instructions.md'


def install_instructions(harness, source, config_dir):
    """Put the worker's role where its harness reads it, for the harnesses that read it from a file."""
    target = instructions_file(harness, config_dir)
    if target is None:
        return None
    write_private(target, '---\napplyTo: "**"\n---\n' + Path(source).read_text(), 0o644)
    return target


def pi_agent_dir(environ=None):
    """Where Pi keeps the user's configuration."""
    env = os.environ if environ is None else environ
    return Path(env.get('PI_CODING_AGENT_DIR') or Path(env.get('HOME') or Path.home()) / '.pi/agent')


def pi_sessions_dir(environ=None):
    """Where a worker's Pi keeps its sessions (pi/acp.py)."""
    env = os.environ if environ is None else environ
    return Path(env.get('PI_CODING_AGENT_SESSION_DIR') or pi_agent_dir(env) / 'sessions')


def native_sessions(harness, session_ids, environ=None):
    """The files in which a harness recorded the sessions `session_ids`, where it keeps them for the user:
    a worker's generation archives a copy of them beside its ACP traces."""
    env = os.environ if environ is None else environ
    home = Path(env.get('HOME') or Path.home())
    found = []
    for identifier in session_ids:
        if not re.fullmatch(r'[0-9A-Za-z-]{8,64}', str(identifier or '')):
            continue
        if harness == 'claude':
            # The session's record, and beside it those of its sub-agents.
            root = Path(env.get('CLAUDE_CONFIG_DIR') or home / '.claude') / 'projects'
            found += sorted(root.glob(f'*/{identifier}.jsonl')) + sorted(root.glob(f'*/{identifier}/subagents'))
        elif harness == 'codex':
            root = Path(env.get('CODEX_HOME') or home / '.codex') / 'sessions'
            found += sorted(root.glob(f'*/*/*/rollout-*{identifier}*.jsonl'))
        elif harness == 'copilot':
            # One directory per session, holding its event log.
            root = Path(env.get('COPILOT_HOME') or home / '.copilot') / 'session-state'
            found += sorted(root.glob(f'{identifier}*'))
        elif harness == 'pi':
            found += sorted(pi_sessions_dir(env).glob(f'*_{identifier}.jsonl'))
        elif harness == 'agy':
            # A database of the conversation, and its journal while a process has it open.
            found += sorted((home / '.gemini/antigravity-cli/conversations').glob(f'{identifier}.db*'))
    return found


def records_backwards(path, block=4 << 20):
    """The JSON records of a session's file, the last one first. What is looked for is near the end of a file
    that may be large: the end is read first, and the whole only when that did not do."""
    size = path.stat().st_size
    for start in dict.fromkeys((max(0, size - block), 0)):
        with path.open('rb') as stream:
            stream.seek(start)
            lines = stream.read(size - start).split(b'\n')
        for line in reversed(lines[1:] if start else lines):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def session_choice(harness, environ=None):
    """The model and the reasoning effort of the harness session this command is run in, as (model, effort),
    from the harness's record of the session: what its user chose for it may be saved nowhere else. Whatever
    is not found is None: then a worker has the harness's default."""
    env = os.environ if environ is None else environ
    model = effort = None
    named = {'claude': ('CLAUDE_CODE_SESSION_ID',), 'codex': ('CODEX_THREAD_ID', 'CODEX_SESSION_ID'),
             'copilot': ('COPILOT_AGENT_SESSION_ID',)}.get(harness, ())
    identifier = next((env[name] for name in named if env.get(name)), None)
    try:
        for path in native_sessions(harness, [identifier], env)[:1]:
            for record in records_backwards(path / 'events.jsonl' if harness == 'copilot' else path):
                if harness == 'claude':
                    # An answer of the session itself, not of a sub-agent; the model as it was asked for, which
                    # is what `--model` takes (the answer names it in the provider's own way).
                    if record.get('type') != 'assistant' or record.get('isSidechain') or not record.get('requestedModel'):
                        continue
                    model, effort = record['requestedModel'], record.get('effort')
                elif harness == 'copilot':
                    # Written when the session begins, when it is resumed and at every change, with both as
                    # they are from then on; a sub-agent's records name it.
                    data = record.get('data')
                    if (record.get('type') not in ('session.start', 'session.resume', 'session.model_change')
                            or record.get('agentId') or not isinstance(data, dict)
                            or not (data.get('newModel') or data.get('selectedModel'))):
                        continue
                    model, effort = data.get('newModel') or data['selectedModel'], data.get('reasoningEffort')
                else:
                    if record.get('type') != 'turn_context' or not isinstance(record.get('payload'), dict):
                        continue
                    model, effort = record['payload'].get('model'), record['payload'].get('effort')
                break
    except OSError:
        pass
    if harness == 'claude':
        # What Claude Code tells the commands it runs is the effort of this moment.
        effort = env.get('CLAUDE_EFFORT') or effort
    return (model if isinstance(model, str) and model.strip() else None,
            effort if effort in EFFORTS and not (harness == 'claude' and effort in ('none', 'minimal')) else None)
