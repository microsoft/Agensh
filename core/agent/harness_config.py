#!/usr/bin/env python3
"""Resolve shared harness settings and prepare native runtime output limits."""

import argparse
from dataclasses import asdict, dataclass
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import urllib.request
from functools import lru_cache

DEFAULT_CONFIG = Path(__file__).resolve().parent / 'config/harness.json'
# Every harness defaults to its latest release. `latest` is looked up when a profile or a plan is
# made, which then records the exact release; an image names the one it was built with.
DEFAULT_VERSIONS = dict.fromkeys(('copilot', 'pi', 'codex', 'claude'), 'latest')
PACKAGES = {'copilot': '@github/copilot', 'pi': '@earendil-works/pi-coding-agent',
            'codex': '@openai/codex', 'claude': '@anthropic-ai/claude-code'}
# Where a harness's latest release is looked up (the package's `latest` tag); HARNESS_REGISTRY names another.
REGISTRY = 'https://registry.npmjs.org'
# The releases this tree was last run with. A newer one may change what its adapter relies on (Pi's
# modules, Codex's model catalog, Copilot's options): the harness check then says so, and one of these,
# named as the release, still works.
VERIFIED_VERSIONS = {'copilot': '1.0.124', 'pi': '1.8.0', 'codex': '0.174.0', 'claude': '2.1.341'}
PROFILE = 'agensh-config-v4'
CRITICAL_FRACTION = 0.95
REQUEST_TIMEOUT_MS = 600000
INFERENCE_MAX_RETRIES = 5
RETRY_BASE_DELAY_MS = 500
RETRY_MAX_DELAY_MS = 60000
VERSION = re.compile(r'\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?'
                     r'(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?')
# One variable per setting. ANTHROPIC_MODEL is deliberately not read: a shell that exports it for
# another tool must not change the model of a run.
ENV_FIELDS = {
    'harness': ('AGENT_HARNESS',), 'version': ('HARNESS_VERSION',),
    'model': ('LLM_MODEL',),
    'reasoning_effort': ('REASONING_EFFORT',),
    'prompt_tokens': ('PROMPT_TOKENS',),
    'output_tokens': ('OUTPUT_TOKENS',), 'tool_output_bytes': ('TOOL_OUTPUT_BYTES',),
    'compact_fraction': ('COMPACT_FRACTION',),
}


def exact_version(value):
    if not isinstance(value, str) or VERSION.fullmatch(value) is None:
        raise ValueError('Harness version must be latest or an exact release, such as 1.2.3')
    return value


# The worker's MCP servers (config/mcp.json.tmpl). A prompt names their tools with ${MCP_<SERVER>}.
MCP_SERVERS = ('board', 'gitea', 'mattermost')


def mcp_tool_prefix(kind, server):
    """What the harness puts before an MCP server's tool names, so the model calls `board_write` of the
    board server as `board-board_write` under Copilot and as `mcp__board__board_write` under Claude Code,
    Pi and Codex."""
    if kind not in DEFAULT_VERSIONS:
        raise ValueError('Harness must be copilot, pi, codex or claude')
    return f'{server}-' if kind == 'copilot' else f'mcp__{server}__'


def mcp_tool_prefixes(kind):
    """${MCP_BOARD}, ${MCP_GITEA} and ${MCP_MATTERMOST} for the harness, as prompts name them."""
    return {f'MCP_{server.upper()}': mcp_tool_prefix(kind, server) for server in MCP_SERVERS}


def selected_version(kind, value=None, resolve=True):
    """The harness's release: the one named, else the latest. Inside an image the latest is the one
    installed; elsewhere it is looked up, unless the caller only compares with a recorded release
    (`resolve` false) and takes `latest` for "none named"."""
    if kind not in DEFAULT_VERSIONS:
        raise ValueError('Harness must be copilot, pi, codex or claude')
    specification = value or DEFAULT_VERSIONS[kind]
    if specification == 'latest':
        installed = Path('/opt/agensh') / kind / 'release.json'
        if installed.is_file():
            return exact_version(json.loads(installed.read_text())['version'])
        return latest_version(kind) if resolve else 'latest'
    return exact_version(specification)


def version_argument(value):
    return value if value == 'latest' else exact_version(value)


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


def reported_version(output):
    match = re.search(r'(?<![\w.])(' + VERSION.pattern + r')(?![\w+-])', output)
    if match is None:
        raise ValueError('Cannot read installed harness version: ' + output)
    return match.group(1)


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


def open_private_directory(directory):
    """Open a directory for a worker's configuration, making it if it is missing, without
    following a link at any component of its path."""
    parts = Path(os.path.abspath(directory)).parts[1:]
    descriptor = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, part in enumerate(parts):
            try:
                entered = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            except FileNotFoundError:
                os.mkdir(part, 0o700 if index == len(parts) - 1 else 0o777, dir_fd=descriptor)
                entered = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = entered
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def write_private(path, text, mode=0o600):
    """Publish a native config atomically and hand it to the worker user.

    Root writes into the worker's own tree, where the worker may have left links: the directory
    is then reached without following any, and the file is created under an unused name and
    renamed into place, so nothing outside that tree is written or changes owner."""
    path = Path(path)
    privileged = os.getuid() == 0
    if privileged:
        directory = open_private_directory(path.parent)
    else:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        uid = int(os.environ.get('ACP_CHILD_UID', '10000'))
        gid = int(os.environ.get('ACP_CHILD_GID', '10000'))
        temporary = f'.{path.name}.{secrets.token_hex(4)}.tmp'
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                             dir_fd=directory)
        try:
            with os.fdopen(descriptor, 'w') as output:
                output.write(text)
                output.flush()
                os.fchmod(output.fileno(), mode)
                if privileged:
                    os.fchown(output.fileno(), uid, gid)
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
        if privileged:
            os.fchown(directory, uid, gid)
    finally:
        os.close(directory)


def write_private_json(path, value):
    write_private(path, json.dumps(value, indent=2) + '\n')


@dataclass(frozen=True)
class HarnessConfig:
    harness: str
    version: str
    model: str
    reasoning_effort: str
    prompt_tokens: int
    output_tokens: int | None
    tool_output_bytes: int
    compact_fraction: float | None

    @property
    def effective_prompt_tokens(self):
        return int(self.prompt_tokens * CRITICAL_FRACTION)

    @property
    def compact_tokens(self):
        return None if self.compact_fraction is None else int(self.prompt_tokens * self.compact_fraction)

    @property
    def tool_output_tokens(self):
        return max(1, self.tool_output_bytes // 4)

    def environment(self):
        values = asdict(self)
        return {names[0]: str(values[key]) if values[key] is not None else ''
                for key, names in ENV_FIELDS.items()}


def load_config(path=None, overrides=None, environ=None, resolve=True):
    env = os.environ if environ is None else environ
    defaults = json.loads(DEFAULT_CONFIG.read_text())
    selected = path or env.get('HARNESS_CONFIG')
    if selected:
        supplied = json.loads(Path(selected).expanduser().read_text())
        if not isinstance(supplied, dict):
            raise ValueError('Harness configuration must be a JSON object')
        unknown = set(supplied) - set(defaults)
        if unknown:
            raise ValueError('Unknown harness configuration fields: ' + ', '.join(sorted(unknown)))
        if supplied.get('harness', defaults['harness']) != defaults['harness'] and 'version' not in supplied:
            defaults['version'] = DEFAULT_VERSIONS.get(supplied['harness'], defaults['version'])
        defaults.update(supplied)
    configured_harness = defaults['harness']
    configured_version = version_argument(defaults['version'])
    version_override = None
    for key, names in ENV_FIELDS.items():
        for name in names:
            if name in env and (env[name] != '' or key in ('output_tokens', 'compact_fraction')):
                defaults[key] = env[name]
                if key == 'version':
                    version_override = env[name]
                break
    defaults.update({key: value for key, value in (overrides or {}).items()
                     if value is not None or key in ('output_tokens', 'compact_fraction')})
    version_override = (overrides or {}).get('version') or version_override
    harness = defaults['harness']
    if harness not in DEFAULT_VERSIONS:
        raise ValueError('AGENT_HARNESS must be copilot, pi, codex or claude')
    version = selected_version(harness, version_override or env.get(harness.upper() + '_CLI_VERSION') or
                               (configured_version if harness == configured_harness else None), resolve)
    model = defaults['model']
    if not isinstance(model, str) or not model.strip() or any(c in model for c in '\r\n\0'):
        raise ValueError('model must be a nonempty single-line string')
    effort = defaults['reasoning_effort']
    if effort == 'off':
        effort = 'none'
    if effort not in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
        raise ValueError('reasoning_effort must be none, minimal, low, medium, high, xhigh or max')
    if harness == 'claude' and effort in ('none', 'minimal'):
        raise ValueError('Claude Code supports low, medium, high, xhigh or max effort')
    prompt = positive_integer('prompt_tokens', defaults['prompt_tokens'])
    if int(prompt * CRITICAL_FRACTION) <= 16384:
        raise ValueError('prompt_tokens must leave more than 16384 tokens inside the effective context window')
    output = defaults['output_tokens']
    if isinstance(output, bool):
        raise ValueError('output_tokens must be null or a positive integer')
    output = None if output in (None, '', 0, '0') else positive_integer('output_tokens', output)
    if output is not None and output >= int(prompt * CRITICAL_FRACTION):
        raise ValueError('output_tokens must be smaller than the effective prompt window')
    tool_bytes = positive_integer('tool_output_bytes', defaults['tool_output_bytes'])
    fraction = defaults['compact_fraction']
    if fraction in (None, '', 'null'):
        fraction = None
    else:
        if isinstance(fraction, bool):
            raise ValueError('compact_fraction must be null or a number between 0 and 0.95')
        fraction = float(fraction)
        if not math.isfinite(fraction) or not 0 < fraction < CRITICAL_FRACTION:
            raise ValueError('compact_fraction must be null or a number between 0 and 0.95')
    if harness == 'claude' and fraction is not None and not 100000 <= prompt <= 1000000:
        raise ValueError('Claude Code requires a 100000–1000000-token auto-compaction window')
    return HarnessConfig(harness, version, model.strip(), effort, prompt, output, tool_bytes, fraction)


def patch_pi(package, budget):
    """Adjust reviewed JS constants in the container's writable runtime layer."""
    package = Path(package)
    version = json.loads((package / 'package.json').read_text())['version']
    manifest_path = package / 'agensh-limits.json'
    previous = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    if (previous.get('profile') == PROFILE and previous.get('pi_version') == version
            and previous.get('tool_output_bytes') == budget
            and all(hashlib.sha256((package / name).read_bytes()).hexdigest() == record['after_sha256']
                    for name, record in previous.get('files', {}).items()) and previous.get('files')):
        return
    dist = package / 'dist'
    edits = {}
    truncate = dist / 'core/tools/truncate.js'
    text = truncate.read_text()
    text, lines = re.subn(r'export const DEFAULT_MAX_LINES = (?:2000|Number\.MAX_SAFE_INTEGER);',
                         'export const DEFAULT_MAX_LINES = Number.MAX_SAFE_INTEGER;', text)
    text, bytes_count = re.subn(r'export const DEFAULT_MAX_BYTES = (?:50 \* 1024|\d+);[^\n]*',
                               f'export const DEFAULT_MAX_BYTES = {budget}; // Agensh resource policy', text)
    if lines != 1 or bytes_count != 1:
        raise ValueError('Pi tool modules changed; cannot apply configured output budget')
    edits[truncate] = text
    # The limit on an MCP result's text is in the agent's MCP extension or, from Pi 1.8, in its MCP client package.
    limit = re.compile(r'export const MCP_OUTPUT_MAX_BYTES = (?:20 \* 1024|\d+);')
    for mcp in (dist / 'extensions/mcp/tools.js', package.parent / 'pi-mcp/dist/output-limit.js'):
        if mcp.is_file() and len(limit.findall(mcp.read_text())) == 1:
            break
    else:
        raise ValueError('Pi MCP modules changed; cannot apply configured output budget')
    text = limit.sub(f'export const MCP_OUTPUT_MAX_BYTES = {budget};', mcp.read_text())
    edits[mcp] = re.sub(r'Text over (?:20KB|1MB|\d+ bytes)', f'Text over {budget} bytes', text)
    description = re.compile(r'((?:[Oo]utput is truncated to (?:last )?))\$\{DEFAULT_MAX_LINES\} lines or '
                             r'(\$\{DEFAULT_MAX_BYTES\s*/\s*1024\}KB) \(whichever is hit first\)\.')
    for name in ('read.js', 'bash.js'):
        path = dist / 'core/tools' / name
        text, count = description.subn(r'\1\2.', path.read_text())
        if count:
            edits[path] = text
    manifest = {'profile': PROFILE, 'pi_version': version, 'tool_output_bytes': budget,
                'mcp_output_bytes': budget, 'entrypoint': 'dist/rpc-entry.js', 'files': {}}
    for path, text in edits.items():
        before = path.read_bytes()
        manifest['files'][os.path.relpath(path, package)] = {
            'before_sha256': hashlib.sha256(before).hexdigest(),
            'after_sha256': hashlib.sha256(text.encode()).hexdigest()}
    for path, text in edits.items():
        if path.read_text() != text:
            path.write_text(text)
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')


def prepare_native(config):
    if config.harness == 'pi':
        patch_pi('/opt/pi-cli/node_modules/@earendil-works/pi-coding-agent', config.tool_output_bytes)
    elif config.harness == 'codex':
        path = Path('/opt/agensh/codex/models.json')
        catalog = json.loads(path.read_text())
        changed = False
        for model in catalog['models']:
            policy = {'mode': 'bytes', 'limit': config.tool_output_bytes}
            if model.get('truncation_policy') != policy or model.get('effective_context_window_percent') != 95:
                model['truncation_policy'] = policy
                model['effective_context_window_percent'] = 95
                changed = True
        if changed:
            path.write_text(json.dumps(catalog) + '\n')


def instructions_file(harness, environ=None):
    """Where a harness reads instructions that apply in every directory."""
    env = os.environ if environ is None else environ
    home = Path(env['HOME'])
    if harness == 'copilot':
        # Copilot reads only *.instructions.md from an extra directory, and lists any AGENTS.md
        # there as a file to read, so the directory holds only this file.
        directory = Path(env.get('COPILOT_CUSTOM_INSTRUCTIONS_DIRS') or '/opt/agensh-instructions')
        return directory / '.github/instructions/agensh-team.instructions.md'
    if harness == 'codex':
        return Path(env.get('CODEX_HOME') or home / '.codex') / 'AGENTS.md'
    if harness == 'claude':
        return Path(env.get('CLAUDE_CONFIG_DIR') or home / '.claude') / 'CLAUDE.md'
    return Path(env.get('PI_CODING_AGENT_DIR') or home / '.pi/agent') / 'AGENTS.md'


def install_instructions(harness, source, environ=None):
    """Give a session that starts outside the role prompt's directory the same instructions.

    Sessions read AGENTS.md from where they start. A task repository used as the workspace
    has its own, so the worker's role prompt goes where the harness reads it from anywhere."""
    text = Path(source).read_text()
    if harness == 'copilot':
        text = '---\napplyTo: "**"\n---\n' + text
    target = instructions_file(harness, environ)
    write_private(target, text, 0o644)
    return target


def main():
    shell = len(sys.argv) > 1 and sys.argv[1] == 'shell'
    # No abbreviations: the scripts that pass these flags on read them by their full names only.
    parser = argparse.ArgumentParser(description=__doc__, add_help=not shell, allow_abbrev=False)
    if shell:
        parser.add_argument('-h', '--help', action='store_true', help='Show this help and exit')
    parser.add_argument('--agent-harness', choices=DEFAULT_VERSIONS)
    parser.add_argument('--harness-version', type=version_argument, metavar='VERSION')
    parser.add_argument('--harness-config', type=Path, help='JSON settings file; default: core/agent/config/harness.json')
    parser.add_argument('--keep-latest', action='store_true',
                        help='Print a release nobody named as "latest" instead of looking it up')
    args = parser.parse_args(sys.argv[2:] if shell else None)
    if shell and args.help:
        print("printf '%s\\n' " + shlex.quote(parser.format_help()) + '\nexit 0')
        return
    try:
        config = load_config(args.harness_config, {'harness': args.agent_harness, 'version': args.harness_version},
                             resolve=not args.keep_latest)
    except (ValueError, OSError, TypeError) as error:
        parser.error(str(error))
    if shell:
        selected_path = args.harness_config or os.environ.get('HARNESS_CONFIG') or DEFAULT_CONFIG
        # The MCP tool prefixes are derived from the harness, so a profile does not hold them.
        values = (config.environment() | {'HARNESS_CONFIG': str(Path(selected_path).expanduser().resolve())}
                  | mcp_tool_prefixes(config.harness))
        print('\n'.join('export ' + name + '=' + shlex.quote(value) for name, value in values.items()))
    else:
        print(json.dumps(asdict(config), indent=2))


if __name__ == '__main__':
    main()
