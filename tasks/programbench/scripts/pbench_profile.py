#!/usr/bin/env python3
"""A ProgramBench profile (.env.pbench-<mode>-<task>): what it holds and what a launch expects of it.

    pbench_profile.py generate OUT MODE TASK INDEX PORT_BASE SUBNET_OCTET WORKERS [HARNESS FLAGS]
        write the task's profile (pbench_gen_env.sh calls this)
    pbench_profile.py expect --task TASK [--profile FILE] [-- HARNESS FLAGS]
        shell assignments of the harness, release, model, team size and worker image expected for
        the task; with --profile, fail when the profile holds other harness settings
    pbench_profile.py probe --profile FILE
        shell assignments describing the model request the profile's harness makes through the proxy
    pbench_profile.py stack --profile FILE
        shell assignments of the profile's board and task channel
    pbench_profile.py shadowed --profile FILE --stack FILE
        the caller's variables that the rendered stack takes from the profile instead

Settings come, lowest precedence first, from core/agent/config/harness.json, the skill config
(setup(), then for_task()), the caller's environment (CALLER_ENV_KEYS names what the caller set;
without it every variable counts as the caller's) and the harness flags.
"""

import argparse
from dataclasses import asdict, replace
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import string
import sys
import urllib.parse

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'core/agent'))
sys.path.insert(0, str(ROOT / 'core/common'))
import harness_config as hc  # noqa: E402
import wake_schedule  # noqa: E402

# The settings the wake schedule replaced: refused rather than ignored.
RETIRED_WAKE_SETTINGS = ('PBENCH_WAKE_STAGGER_S', 'PBENCH_WAKE_FAST_STAGGER_S', 'PBENCH_WAKE_RAMP_SUBJ_S')
# ProgramBench's skill pack and its prompts (the skills' own texts are in the skills).
DEFAULT_SKILL_CONFIG = 'tasks/programbench/skill_pack.py'
PROMPT_DIRS = [str(ROOT / 'tasks/programbench/prompts')]
# The worker-visible address of the model proxy; a profile may append a path such as /v1 to it.
PROXY_URL = 'http://egress-proxy:4180'
MARKER = ('# Local additions: lines below this one are kept when the profile is regenerated, '
          'and replace the generated keys they name.')
PASSWORDS = (('GITEA_ADMIN_PASSWORD', 22), ('MYSQL_ROOT_PASSWORD', 64), ('MYSQL_PASSWORD', 64),
             ('SECRET_SERVICE_INTERNAL_AUTH', 64), ('MATTERMOST_ADMIN_PASSWORD', 23))
# Setup variables that decide which profile is written or are written under another name.
GENERATION_ONLY = frozenset({'TASKS', 'MODE', 'PROFILE_SUFFIX', 'PORT_BASE', 'SUBNET_OCTET', 'WORKERS',
                             'AGENT_IMAGE_TAG', 'SKILLS', 'SKILL_DISABLE'})
# Written only for the harness that reads them: the proxy would otherwise apply one harness's
# model name to another's requests.
COPILOT_KEYS = ('COPILOT_PROVIDER_WIRE_MODEL', 'COPILOT_EFFORT_FLAG', 'COPILOT_NO_REMOTE_FLAG_ENABLED',
                'AGENT_DISABLE_WEB_SEARCH', 'AGENT_EXPLICIT_MODEL', 'MESSAGES_MAX_TOKENS')
CLAUDE_KEYS = ('UPSTREAM_ANTHROPIC_MODEL', 'MESSAGES_MAX_TOKENS')
HARNESS_KEYS = frozenset({'COPILOT_PROVIDER_TYPE', *COPILOT_KEYS, *CLAUDE_KEYS})
# Optional run settings, from the caller's environment or the skill config.
RUN_KEYS = ('MINI_ROUTER_IMAGE', 'BOARD_IMAGE', 'BOOTSTRAP_IMAGE', 'SECRET_SERVICE_IMAGE',
            'CODE_MODE_OUTPUT_TOKENS', 'AGENT_SHUTDOWN_ARCHIVE_IGNORED',
            'HOURS', 'PBENCH_REPO', 'PBENCH_BRINGUP_SETTLE_S', 'PBENCH_STAGGERED_BRINGUP',
            'KICKOFF_WAIT_MS', 'PBENCH_EVAL_SLOTS', 'SKIP_EVAL')
SKILL_KEYS = ('SKILL_CONFIG', 'SKILL_PARAMS', 'SKILL_DISABLE')
# Stack settings without a setup key; Compose reads them from the profile only, so the caller's
# value is recorded when the profile is generated.
STACK_TUNABLES = ('PBENCH_PUBLIC_PORT', 'EDGE_BIND', 'UPSTREAM_RESPONSE_VERBOSITY', 'UPSTREAM_RETRY_ATTEMPTS',
                  'UPSTREAM_CONNECT_TIMEOUT_SECONDS', 'STRIP_REASONING', 'MM_MAX_USERS_PER_TEAM',
                  'MM_SQL_MAX_OPEN_CONNS', 'MM_SQL_MAX_IDLE_CONNS', 'MM_NOFILE', 'GITEA_NOFILE',
                  'MYSQL_MAX_CONNECTIONS', 'MYSQL_INNODB_BUFFER_POOL_SIZE', 'ACT_CAPACITY', 'ACT_JOB_LIMITS',
                  'ACT_JOB_NETWORK', 'ACT_JOB_TIMEOUT')
# What a runner sets while a run is in progress (core/scripts/compose.py forwards these).
RUN_VARIABLES = frozenset({'PBENCH_BIN', 'AGENSH_RUN_START_MS', 'KICKOFF_WAIT_MS'})


def read_profile(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        key, separator, value = line.partition('=')
        if separator and not key.startswith('#'):
            values[key] = value
    return values


def caller_keys(environ):
    recorded = environ.get('CALLER_ENV_KEYS')
    return set(json.loads(recorded)) if recorded else set(environ)


def harness_flags(arguments):
    """(overrides, configuration file) from --agent-harness, --harness-version and --harness-config,
    as core/agent/harness_config.py takes them; other arguments are ignored."""
    names = {'--agent-harness': 'harness', '--harness-version': 'version', '--harness-config': None}
    overrides, config, position = {}, None, 0
    while position < len(arguments):
        flag, separator, value = arguments[position].partition('=')
        if flag in names:
            if not separator:
                position += 1
                if position == len(arguments):
                    break
                value = arguments[position]
            if names[flag] is None:
                config = value
            else:
                overrides[names[flag]] = value
        position += 1
    return overrides, config


def load_skills(environ):
    from skills.infra.config import load_config_file
    return load_config_file(environ.get('SKILL_CONFIG', '').strip() or DEFAULT_SKILL_CONFIG, prompt_dirs=PROMPT_DIRS)


def setup_variables(environ):
    """Every variable a skill config's setup() can give a profile: those of the caller's skill config, or,
    when that cannot be loaded, of ProgramBench's pack."""
    from skills.infra.host import SkillError
    try:
        return load_skills(environ).setup_variables()
    except SkillError:
        return load_skills({}).setup_variables()


def expected_harness(setup, flags, environ, caller, resolve=True):
    """The harness settings a task's profile holds, and the configuration file they start from.
    `setup` is the skill config's environment for the task: its run-wide setup with the task's overrides.
    A release nobody named is the harness's latest, looked up now; with `resolve` false it stays `latest`."""
    overrides, config = harness_flags(flags)
    names = [name for group in hc.ENV_FIELDS.values() for name in group]
    names += [kind.upper() + '_CLI_VERSION' for kind in hc.DEFAULT_VERSIONS]
    values = {}
    for name in names:
        if name in caller and name in environ:
            values[name] = environ[name]
        elif name in setup:
            values[name] = setup[name]
    if not config:
        config = environ.get('HARNESS_CONFIG') if 'HARNESS_CONFIG' in caller else setup.get('HARNESS_CONFIG')
    return hc.load_config(config or None, overrides, environ=values, resolve=resolve), config or None


def task_slug(task):
    return re.sub(r'[^a-z0-9-]', '', task.split('__', 1)[-1].split('.', 1)[0])


def task_environment(cfg, task, environ, caller):
    """The environment a task's profile is made from: the caller's, with the task's for_task() overrides
    and the skill config's extra_env for whatever the caller left unset. Also returns that extra_env."""
    values, extra = dict(environ), {}
    for key, value in cfg.task_setup_env(task).items():
        if key not in caller:
            values[key] = value
    for key, value in (cfg.resolve_setup(task).get('extra_env') or {}).items():
        if key not in caller:
            extra[key] = values[key] = str(value)
    return values, extra


def image_name(task, harness, values):
    """The task's worker image, as pbench_build_pertask_images.sh tags it."""
    return f"agensh-agent-{task_slug(task)}-{harness}:{values.get('AGENT_IMAGE_TAG') or values.get('TAG') or 'pbench'}"


def stack_slice():
    """The cgroup parent of the stack's containers (core/tools/gen_compose_prod.py); the containers of the
    run's skills join it."""
    spec = importlib.util.spec_from_file_location('pbench_stack_generator', ROOT / 'core/tools/gen_compose_prod.py')
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    return generator.load_profile('programbench')['slice']


def stack_names(values):
    """The profile's board and task channel: its own, else ProgramBench's (compose_profile.py)."""
    spec = importlib.util.spec_from_file_location('pbench_compose_profile', ROOT / 'tasks/programbench/compose_profile.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return dict(BOARD_ID=(values.get('BOARD_ID') or module.PROFILE['board']).strip(),
                CHANNEL_NAME=(values.get('CHANNEL_NAME') or module.PROFILE['channel']).strip())


def model_request(values):
    """The request a worker's harness sends through the proxy, which appends its path to the upstream:
    Copilot posts to <base>/responses (or <base>/v1/messages with its Anthropic provider), Pi and Codex
    to <base>/v1/responses, and Claude Code to <base>/v1/messages, where <base> is the path of the
    profile's ANTHROPIC_BASE_URL and a trailing /v1 of it is not repeated."""
    harness = values.get('AGENT_HARNESS') or 'copilot'
    base = urllib.parse.urlsplit(values.get('ANTHROPIC_BASE_URL') or PROXY_URL).path.rstrip('/')
    versioned = base if base.endswith('/v1') else base + '/v1'
    model = values.get('LLM_MODEL') or values.get('ANTHROPIC_MODEL') or ''
    if harness == 'copilot':
        model = values.get('COPILOT_PROVIDER_WIRE_MODEL') or model
        if values.get('COPILOT_PROVIDER_TYPE') == 'anthropic':
            wire, path = 'messages', base + '/v1/messages'
        else:
            wire, path = 'responses', base + '/responses'
    elif harness == 'claude':
        wire, path = 'messages', versioned + '/messages'
    else:
        wire, path = 'responses', versioned + '/responses'
    if wire == 'messages':
        # The proxy sends the gateway's name in place of the harness's.
        model = values.get('UPSTREAM_ANTHROPIC_MODEL') or model
    effort = values.get('REASONING_EFFORT') or 'high'
    limit = 2000
    configured = values.get('OUTPUT_TOKENS') or ''
    if configured.isdigit() and 0 < int(configured) < limit:
        limit = int(configured)
    schema = {'type': 'object', 'properties': {'p': {'type': 'string'}}}
    if wire == 'messages':
        body = {'model': model, 'messages': [{'role': 'user', 'content': 'ok'}],
                'output_config': {'effort': effort}, 'max_tokens': limit,
                'tools': [{'name': 'read_file', 'description': 'r', 'input_schema': schema}]}
    else:
        body = {'model': model, 'input': 'ok', 'reasoning': {'effort': effort}, 'max_output_tokens': limit,
                'tools': [{'type': 'function', 'name': 'read_file', 'description': 'r', 'parameters': schema}]}
    return dict(path=path, wire=wire, model=model, effort=effort, body=body)


def render_stack(values):
    """The stack of a profile with these values, as `make compose-file` renders it."""
    spec = importlib.util.spec_from_file_location('pbench_stack_generator', ROOT / 'core/tools/gen_compose_prod.py')
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    return generator.build(benchmark='programbench', environ=dict(values))


def shadowed(values, stack, environ, render=render_stack):
    """The settings the caller exported that the stack takes from the profile with another value.
    Compose runs without the caller's environment and the stack is rendered from the profile alone,
    so the caller's value has no effect: neither where Compose reads the setting (${NAME} in the
    stack) nor where the generator did (the stack would be another one with the caller's value)."""
    settings = (set(setup_variables(environ)) | set(STACK_TUNABLES) | set(RUN_KEYS) | HARNESS_KEYS) - RUN_VARIABLES
    interpolated = set(re.findall(r'(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)', stack))
    differing = sorted(name for name in settings & caller_keys(environ)
                       if environ.get(name) is not None and environ[name] != values.get(name))

    def rendered(overrides):
        try:
            return render(dict(values) | overrides)
        except (ValueError, OSError) as error:
            return f'not a stack: {error}'

    generated = None
    names = []
    for name in differing:
        if name not in interpolated:
            generated = rendered({}) if generated is None else generated
            if rendered({name: environ[name]}) == generated:
                continue
        names.append(name)
    return names


def previous(path):
    """An existing profile's generated values and its local additions (the lines after MARKER)."""
    generated, local = {}, []
    if not os.path.exists(path):
        return generated, local, False
    lines = Path(path).read_text().splitlines()
    marked = MARKER in lines
    if marked:
        position = lines.index(MARKER)
        lines, local = lines[:position], lines[position + 1:]
    for line in lines:
        key, separator, value = line.partition('=')
        if separator and not key.startswith('#'):
            generated[key] = value
    return generated, local, marked


def generate(out, mode, task, index, port_base, octet, workers, flags, environ=None):
    from skills.infra.config import parse_param_string
    from skills.infra.host import SkillError, parse_selection
    environ = os.environ if environ is None else environ
    caller = caller_keys(environ)
    skill_config = environ.get('SKILL_CONFIG', '').strip()
    skill_params = environ.get('SKILL_PARAMS', '').strip()
    short = task_slug(task)
    try:
        cfg = load_skills(environ)
        task_env, extra = task_environment(cfg, task, environ, caller)
        overrides = cfg.task_setup_env(task)
        if 'WORKERS' in overrides and 'WORKERS' not in caller:
            workers = int(overrides['WORKERS'])
        if 'PORT_BASE' in overrides and 'PORT_BASE' not in caller:
            port_base = int(overrides['PORT_BASE'])
        if 'SUBNET_OCTET' in overrides and 'SUBNET_OCTET' not in caller:
            octet = overrides['SUBNET_OCTET']
        setup = cfg.setup_env(task)
        # The caller's SKILLS outranks the skill config's; pbench_gen_env.sh passes it as PBENCH_SKILLS.
        skills = (environ.get('PBENCH_SKILLS', '') if 'SKILLS' in caller
                  else task_env.get('SKILLS', environ.get('PBENCH_SKILLS', ''))).strip()
        skill_disable = task_env.get('SKILL_DISABLE', '').strip()
        if workers < 1:
            sys.exit('FATAL: WORKERS must be a positive integer')
        if skill_params:
            cfg.apply_params(parse_param_string(skill_params))
        enabled, disabled = parse_selection(skills), parse_selection(skill_disable) or []
        if enabled is not None or disabled:
            cfg.select_hooks(enabled=enabled, disabled=disabled)
        cfg.render_briefs()
    except (SkillError, ValueError, OSError, TypeError) as error:
        sys.exit(f'FATAL: SKILLS: {error}')
    try:
        settings, config = expected_harness(setup, flags, environ, caller)
    except (ValueError, OSError, TypeError) as error:
        sys.exit(f'FATAL: harness settings for {task}: {error}')
    task_env.update(settings.environment())
    task_env['HARNESS_CONFIG'] = str(Path(config).expanduser().resolve() if config else hc.DEFAULT_CONFIG)
    # The wake ramp as the runner reads it, checked here; the settings it replaced are refused, not ignored.
    for retired in RETIRED_WAKE_SETTINGS:
        if environ.get(retired):
            sys.exit(f'FATAL: {retired} is no longer a setting: the wake ramp is AGENSH_WAKE_SCHEDULE '
                     '(setup(wake_schedule=...)), such as 30:-60,3:61-')
    if task_env.get('AGENSH_WAKE_SCHEDULE'):
        try:
            task_env['AGENSH_WAKE_SCHEDULE'] = wake_schedule.text(wake_schedule.parse(task_env['AGENSH_WAKE_SCHEDULE']))
        except ValueError as error:
            sys.exit(f"FATAL: AGENSH_WAKE_SCHEDULE={task_env['AGENSH_WAKE_SCHEDULE']!r}: {error}")

    profile = f'pbench-{mode}-{short}'
    suffix = task_env.get('PROFILE_SUFFIX', '')
    if suffix:
        profile += f'-{suffix}'
    http = port_base + index * 10
    mm = http + 2
    if not 1 <= http <= 65533 or not 0 <= int(octet) <= 255:
        sys.exit('FATAL: PORT_BASE or SUBNET_OCTET produces an invalid port/subnet')

    prefix = 24
    # A worker and its router each, and the services. The agents of skills are not on this network: theirs
    # is the upper half of the egress range, which holds the model proxy alone.
    need = 2 * workers + 8 + 6
    while (1 << (32 - prefix)) - 2 < need and prefix > 16:
        prefix -= 1
    units = 1 << (24 - prefix)
    stride = 3 if units == 1 else 2 * units
    sub = index * stride
    if sub + units + 1 > 255:
        sys.exit(f'FATAL: {profile}: {workers} workers at task index {index} runs past 10.{octet}.255')

    old, local, marked = previous(out)
    alphabet = string.ascii_letters + string.digits

    def password(key, length):
        if re.fullmatch(r'[A-Za-z0-9]{20,}', old.get(key, '')):
            return old[key]
        return ''.join(secrets.choice(alphabet) for _ in range(length))

    passwords = {key: password(key, length) for key, length in PASSWORDS}
    # The generator never writes a path here, so one in the old profile was put there by hand
    # (a gateway that serves the Responses API under /v1 only needs it).
    base_url = old.get('ANTHROPIC_BASE_URL', '')
    if not base_url.startswith(PROXY_URL + '/'):
        base_url = PROXY_URL
    harness = task_env['AGENT_HARNESS']
    keys = [
        ('ORG_NAME', 'pbench'),
        ('PROFILE', profile),
        ('EDGE_HTTP_PORT', http),
        ('EDGE_MM_PORT', mm),
        ('EDGE_DOMAIN', 'localhost'),
        ('MATTERMOST_SITE_URL', f'http://localhost:{mm}'),
        ('DATA_ROOT', f'{ROOT}/.claude-team-data'),
        ('PBENCH_CLEANROOM_TAG', task_env.get('PBENCH_CLEANROOM_TAG') or 'task_cleanroom_v6'),
        ('GITEA_ADMIN_USER', 'chairman'),
        ('GITEA_ADMIN_PASSWORD', passwords['GITEA_ADMIN_PASSWORD']),
        ('MYSQL_ROOT_PASSWORD', passwords['MYSQL_ROOT_PASSWORD']),
        ('MYSQL_PASSWORD', passwords['MYSQL_PASSWORD']),
        ('SECRET_SERVICE_INTERNAL_AUTH', passwords['SECRET_SERVICE_INTERNAL_AUTH']),
        ('MATTERMOST_ADMIN_USER', 'mmadmin'),
        ('MATTERMOST_ADMIN_PASSWORD', passwords['MATTERMOST_ADMIN_PASSWORD']),
        ('ANTHROPIC_BASE_URL', base_url),
        ('PBENCH_LLM_UPSTREAM', task_env['LLM_UPSTREAM']),
        ('AGENT_HARNESS', harness),
        ('HARNESS_VERSION', task_env['HARNESS_VERSION']),
        ('HARNESS_CONFIG', task_env['HARNESS_CONFIG']),
        ('LLM_MODEL', task_env['LLM_MODEL']),
        ('REASONING_EFFORT', task_env['REASONING_EFFORT']),
        ('PROMPT_TOKENS', task_env['PROMPT_TOKENS']),
        ('OUTPUT_TOKENS', task_env['OUTPUT_TOKENS']),
        ('TOOL_OUTPUT_BYTES', task_env['TOOL_OUTPUT_BYTES']),
        ('COMPACT_FRACTION', task_env['COMPACT_FRACTION']),
        ('ANTHROPIC_MODEL', task_env['LLM_MODEL']),
        ('ANTHROPIC_API_KEY', 'local-proxy-no-auth'),
        ('UPSTREAM_AUTH_TOKEN', task_env['LLM_UPSTREAM_TOKEN']),
        ('PBENCH_WORKERS_PER_TEAM', workers),
        ('PBENCH_SKILLS', skills),
        ('REPOS', task_env.get('PBENCH_REPO') or 'main'),
        ('AGENT_IMAGE', image_name(task, harness, task_env)),
        ('PBENCH_SUBNET_DEFAULT', f'10.{octet}.{sub}.0/{prefix}'),
        ('PBENCH_SUBNET_EGRESS', f'10.{octet}.{sub + units}.0/25'),
        ('PBENCH_SUBNET_SKILLS', f'10.{octet}.{sub + units}.128/25'),
        ('PBENCH_SUBNET_EDGE', f'10.{octet}.{sub + units + 1}.0/24'),
        ('UPSTREAM_AUTH_STYLE', task_env.get('UPSTREAM_AUTH_STYLE') or 'bearer'),
    ]
    family = harness.upper()
    keys.extend([(f'{family}_CLI_VERSION', task_env['HARNESS_VERSION']),
                 (f'{family}_PROVIDER_WIRE_API', 'messages' if harness == 'claude' else 'responses')])
    optional = ()
    if harness == 'copilot':
        # OpenAI Responses by default; COPILOT_PROVIDER_TYPE=anthropic selects the Messages API, with the
        # gateway's model name (COPILOT_PROVIDER_WIRE_MODEL) and the installed release's flag names.
        provider = task_env.get('COPILOT_PROVIDER_TYPE') or 'openai'
        if provider not in ('openai', 'anthropic'):
            sys.exit('FATAL: COPILOT_PROVIDER_TYPE must be openai or anthropic')
        keys.append(('COPILOT_PROVIDER_TYPE', provider))
        optional = COPILOT_KEYS
    elif harness == 'claude':
        # Claude Code names the model as Anthropic does; the egress proxy can send the gateway's name for it
        # (UPSTREAM_ANTHROPIC_MODEL) and raise each Messages output limit (MESSAGES_MAX_TOKENS).
        optional = CLAUDE_KEYS
    written = {key for key, _ in keys}
    if not marked:
        # A profile from before local additions had a place: what its generator could not have
        # written was added by hand.
        managed = written | HARNESS_KEYS | set(RUN_KEYS) | set(SKILL_KEYS) | set(extra)
        managed |= {kind.upper() + suffix for kind in hc.DEFAULT_VERSIONS for suffix in ('_CLI_VERSION', '_PROVIDER_WIRE_API')}
        local = [f'{key}={value}' for key, value in old.items() if key not in managed]
    # Then every other setup variable the stack or the runner reads, and the stack's tunables.
    optional += RUN_KEYS + tuple(name for name in cfg.setup_variables()
                                 if name not in GENERATION_ONLY and name not in HARNESS_KEYS) + STACK_TUNABLES
    for key in optional:
        if key not in written and task_env.get(key):
            keys.append((key, task_env[key]))
            written.add(key)
    for key, value in zip(SKILL_KEYS, (skill_config, skill_params, skill_disable)):
        if value and key not in written:
            keys.append((key, value))
            written.add(key)
    for key, value in sorted(extra.items()):
        if key not in written:
            keys.append((key, value))
            written.add(key)

    kept = [line.partition('=')[0] for line in local if '=' in line and not line.startswith('#')]
    for key, value in keys:
        check_profile_value(key, str(value))
    body = ''.join(f'{key}={value}\n' for key, value in keys if key not in kept)
    body += MARKER + '\n' + ''.join(line + '\n' for line in local)
    temporary = f'{out}.tmp.{os.getpid()}'
    with open(temporary, 'w') as stream:
        stream.write(body)
    os.chmod(temporary, 0o600)
    os.replace(temporary, out)
    print(f'wrote {out}' + (f' (kept local additions: {", ".join(kept)})' if kept else ''))
    # A chain that died while it held rewritten ports left a backup of the profile this one replaces.
    stale = Path(f'{out}.chain-orig')
    if stale.exists():
        stale.unlink()
        print(f'removed {stale}: the backup a chain left of the previous profile')


def check_profile_value(key, value):
    """A profile's values are written as they are, and read so by the scripts (awk, grep) and by Compose, which
    interpolates `$`, strips quotes and drops what follows ` #`: a value they would read apart is refused."""
    problem = ('a line break' if '\n' in value or '\r' in value else
               '`$`, which Compose would read as a variable' if '$' in value else
               '` #`, after which Compose reads a comment' if re.search(r'\s#', value) else
               'quotes around it, which Compose would remove' if len(value) > 1 and value[0] == value[-1] and value[0] in '"\'' else
               'blanks around it' if value != value.strip() else None)
    if problem:
        sys.exit(f'FATAL: the value of {key} holds {problem}; the profile cannot hold it as Compose and the scripts '
                 'both read it')


def expect(task, profile, flags, environ=None):
    environ = os.environ if environ is None else environ
    caller = caller_keys(environ)
    cfg = load_skills(environ)
    task_env, _ = task_environment(cfg, task, environ, caller)
    settings, _ = expected_harness(cfg.setup_env(task), flags, environ, caller, resolve=not profile)
    if profile:
        fields = read_profile(profile)
        missing = set(settings.environment()) - fields.keys()
        if missing:
            sys.exit(f'{profile} is missing settings; regenerate it: ' + ', '.join(sorted(missing)))
        fields.pop('HARNESS_CONFIG', None)
        actual = hc.load_config(environ=fields)
        if settings.version == 'latest':
            # Nobody named a release: the profile's, the latest when it was generated, is the run's.
            settings = replace(settings, version=actual.version)
        different = [name for name, value in asdict(settings).items() if getattr(actual, name) != value]
        if different:
            sys.exit(f'{profile} differs from the requested harness configuration; regenerate it: ' + ', '.join(different))
    return dict(expected_harness=settings.harness, expected_version=settings.version, expected_model=settings.model,
                expected_workers=task_env.get('WORKERS', ''), expected_image=image_name(task, settings.harness, task_env))


def assignments(values):
    return '\n'.join(f'{name}={shlex.quote(str(value))}' for name, value in values.items())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('generate')
    for name in ('out', 'mode', 'task', 'index', 'port_base', 'octet', 'workers'):
        command.add_argument(name)
    command.add_argument('flags', nargs=argparse.REMAINDER)
    command = commands.add_parser('expect')
    command.add_argument('--task', required=True)
    command.add_argument('--profile')
    command.add_argument('flags', nargs=argparse.REMAINDER)
    for name in ('probe', 'stack', 'shadowed'):
        command = commands.add_parser(name)
        command.add_argument('--profile', required=True)
        if name == 'shadowed':
            command.add_argument('--stack', required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'generate':
            generate(args.out, args.mode, args.task, int(args.index), int(args.port_base), args.octet,
                     int(args.workers), [flag for flag in args.flags if flag != '--'])
        elif args.command == 'expect':
            print(assignments(expect(args.task, args.profile, [flag for flag in args.flags if flag != '--'])))
        elif args.command == 'probe':
            request = model_request(read_profile(args.profile))
            print(assignments(dict(probe_path=request['path'], probe_wire=request['wire'], probe_model=request['model'],
                                   probe_effort=request['effort'], probe_body=json.dumps(request['body']))))
        elif args.command == 'stack':
            print(assignments(stack_names(read_profile(args.profile))))
        else:
            for name in shadowed(read_profile(args.profile), Path(args.stack).read_text(), os.environ):
                print(name)
    except (ValueError, OSError, TypeError) as error:
        sys.exit(f'pbench_profile: {error}')


if __name__ == '__main__':
    main()
