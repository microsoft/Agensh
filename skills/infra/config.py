"""Single-file programmed Python configuration for steering prompts, hooks, and agent workflows."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import inspect
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Callable

from .host import ROOT, SkillError, split_names


DURATION_RE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)\s*$', re.I)
PLACEHOLDER_RE = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')
# The skill every run has (skills/library/worker.py): it has no hooks to select.
ALWAYS_ON = 'worker'
# What an event hook (config.on) can be triggered by: the bridges' events (core/agent/acp_events.py) and the
# host's (skills/infra/docker_host.py).
HOOK_EVENTS = frozenset({'session.begin', 'session.end', 'turn.begin', 'turn.end', 'tool.begin', 'tool.end',
                         'board.entry', 'chat.message', 'repo.push', 'host.error'})
# A skill's text may leave parts to the task: when a skill gives a text with `parts='WORKER'`, each
# ${WORKER_<NAME>} in it is the prompt worker/<name> (tasks/<task>/prompts/worker/<name>.txt), and so on for
# its group. Only the texts that declare a group have parts; a part may name parts of its group in turn.
PART_GROUP_RE = re.compile(r'^[A-Z][A-Z0-9]*$')
PART_DEPTH = 8
# The role's parts before they were the worker skill's: refused, so that none reaches a worker unfilled.
OLD_ROLE_PART_RE = re.compile(r'\$\{ROLE_[A-Z0-9_]+\}')
WORKER_TEXTS = ('agents', 'kickoff')
ENV_KEY_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
PROFILE_SUFFIX_RE = re.compile(r'^[a-z0-9][a-z0-9-]*$')
VALID_HARNESSES = frozenset({'copilot', 'pi', 'codex', 'claude'})
VALID_MODES = frozenset({'single-node'})
VALID_AUTH_STYLES = frozenset({'bearer', 'api-key', 'x-api-key'})
VALID_COPILOT_PROVIDERS = frozenset({'openai', 'anthropic'})
VALID_NETWORKS = frozenset({'offline', 'open', 'allowlist', 'auto'})
VALID_EVENT_CONTEXTS = frozenset({'summary', 'inline'})
VALID_LIFECYCLE_PHASES = frozenset({'prepare', 'sync', 'export', 'evaluate'})

# The fields of `config.setup(...)` / `config.for_task(task, ...)` that every task has, and the environment
# variable each becomes: a task's launch scripts write them into a run's profile, where
# core/agent/harness_config.py and the stack generator (core/tools/gen_compose_prod.py) read them.
# A task's pack declares the fields of its own launch scripts with `config.setup_key(...)`.
SETUP_ENV_MAP: dict[str, str] = {
    # Run & task selection
    'tasks': 'TASKS',
    'hours': 'HOURS',
    'mode': 'MODE',
    'profile_suffix': 'PROFILE_SUFFIX',
    'port_base': 'PORT_BASE',
    'subnet_octet': 'SUBNET_OCTET',
    'skip_eval': 'SKIP_EVAL',
    # Team, and how its workers' wakes are spaced (core/common/wake_schedule.py)
    'workers': 'WORKERS',
    'wake_schedule': 'AGENSH_WAKE_SCHEDULE',
    # Harness, model, limits, provider flags
    'harness': 'AGENT_HARNESS',
    'harness_version': 'HARNESS_VERSION',
    'harness_config': 'HARNESS_CONFIG',
    'model': 'LLM_MODEL',
    'reasoning_effort': 'REASONING_EFFORT',
    'prompt_tokens': 'PROMPT_TOKENS',
    'output_tokens': 'OUTPUT_TOKENS',
    'tool_output_bytes': 'TOOL_OUTPUT_BYTES',
    'compact_fraction': 'COMPACT_FRACTION',
    'code_mode_output_tokens': 'CODE_MODE_OUTPUT_TOKENS',
    'upstream_auth_style': 'UPSTREAM_AUTH_STYLE',
    'upstream_anthropic_model': 'UPSTREAM_ANTHROPIC_MODEL',
    'messages_max_tokens': 'MESSAGES_MAX_TOKENS',
    'copilot_provider_type': 'COPILOT_PROVIDER_TYPE',
    'copilot_provider_wire_model': 'COPILOT_PROVIDER_WIRE_MODEL',
    'copilot_effort_flag': 'COPILOT_EFFORT_FLAG',
    'copilot_no_remote_flag_enabled': 'COPILOT_NO_REMOTE_FLAG_ENABLED',
    'agent_disable_web_search': 'AGENT_DISABLE_WEB_SEARCH',
    'agent_explicit_model': 'AGENT_EXPLICIT_MODEL',
    'agent_shutdown_archive_ignored': 'AGENT_SHUTDOWN_ARCHIVE_IGNORED',
    # Images
    'agent_image_tag': 'AGENT_IMAGE_TAG',
    'mini_router_image': 'MINI_ROUTER_IMAGE',
    'board_image': 'BOARD_IMAGE',
    'bootstrap_image': 'BOOTSTRAP_IMAGE',
    'secret_service_image': 'SECRET_SERVICE_IMAGE',
    # Skill selection
    'skills': 'SKILLS',
    'disable_skills': 'SKILL_DISABLE',
    # Task-neutral network, metering, coordination & lifecycle setup
    'network': 'AGENSH_NETWORK',
    'allow_domains': 'AGENSH_ALLOW_DOMAINS',
    'max_model_tokens': 'AGENSH_MAX_MODEL_TOKENS',
    'agent_models': 'AGENSH_AGENT_MODELS',
    'human': 'AGENSH_HUMAN',
    'event_context': 'AGENSH_EVENT_CONTEXT',
    'ci_gate': 'AGENSH_CI_GATE',
    'required_checks': 'AGENSH_REQUIRED_CHECKS',
    'labels': 'AGENSH_LABELS',
    'model_route': 'AGENSH_MODEL_ROUTE',
    'evaluate_with_services': 'AGENSH_EVALUATE_WITH_SERVICES',
    'worker_memory': 'WORKER_MEMORY',
    'worker_cpus': 'WORKER_CPUS',
    'board_id': 'BOARD_ID',
    'channel': 'CHANNEL_NAME',
    'import_history': 'AGENSH_IMPORT_HISTORY',
    'extra_mounts': 'AGENSH_EXTRA_MOUNTS',
}
VALID_SETUP_KEYS = frozenset(SETUP_ENV_MAP.keys()) | {'extra_env'}
# The kinds of a task's own setup field: single-line text, a whole number from 0 or from 1, or true/false (1/0).
SETUP_KEY_KINDS = ('text', 'count', 'positive', 'flag')


@dataclass(frozen=True)
class SetupKey:
    """A setup field of a task's own (`config.setup_key`): its environment variable and its kind."""

    variable: str
    kind: str = 'text'


def _parse_hours(value: Any) -> str:
    """Normalize `hours` (number in hours, or duration string like '6h', '90m') to a clean hours string."""
    if isinstance(value, bool):
        raise SkillError(f'setup hours must be a positive number or duration string, got {value!r}')
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise SkillError('setup hours must not be empty')
        match = DURATION_RE.match(text)
        if match:
            num = parse_duration(text) / 3600.0
        else:
            try:
                num = float(text)
            except ValueError:
                raise SkillError(f'setup hours must be a positive number or duration string, got {value!r}') from None
    else:
        raise SkillError(f'setup hours must be a positive number or duration string, got {value!r}')
    if num <= 0:
        raise SkillError(f'setup hours must be > 0, got {value!r}')
    if float(num).is_integer():
        return str(int(num))
    return f'{num:g}'


def _wake_schedule_text(value: Any) -> str:
    """A wake schedule as the runners read it from a profile (30:-60,3:61-), after core/common/wake_schedule.py
    has checked it."""
    spec = importlib.util.spec_from_file_location('agensh_wake_schedule', ROOT / 'core/common/wake_schedule.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        return module.text(module.parse(value))
    except (ValueError, TypeError) as error:
        raise SkillError(f'setup wake_schedule: {error}') from None


def _validate_int(name: str, value: Any, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        label = 'positive' if minimum == 1 else 'non-negative' if minimum == 0 else f'>= {minimum}'
        raise SkillError(f'setup {name} must be a {label} integer, got {value!r}')
    return value


def _validate_str_list(name: str, value: Any, *, allow_empty: bool = False) -> list[str]:
    if isinstance(value, str):
        items = split_names(value)
    elif isinstance(value, (list, tuple)):
        items = []
        for entry in value:
            if not isinstance(entry, str) or not entry.strip():
                raise SkillError(f'setup {name} entries must be non-empty strings, got {entry!r}')
            items.append(entry.strip())
    else:
        raise SkillError(f'setup {name} must be a string or list of strings, got {value!r}')
    if not allow_empty and not items:
        raise SkillError(f'setup {name} must not be empty')
    return items


def _normalize_setup_fields(fields: dict[str, Any], own: dict[str, SetupKey] | None = None) -> dict[str, Any]:
    """Validate and normalize fields passed to `config.setup(...)` or `config.for_task(...)`; `own` are
    the fields the config's task declared for itself."""
    own = own or {}
    unknown = sorted(set(fields) - VALID_SETUP_KEYS - set(own))
    if unknown:
        raise SkillError(f'unknown setup key(s): {", ".join(unknown)}; valid: '
                         f'{", ".join(sorted(VALID_SETUP_KEYS | set(own)))}')
    out: dict[str, Any] = {}
    for key, val in fields.items():
        if val is None:
            out[key] = None
            continue
        if key in own:
            kind = own[key].kind
            if kind == 'flag':
                if not isinstance(val, bool):
                    raise SkillError(f'setup {key} must be a boolean, got {val!r}')
                out[key] = val
            elif kind in ('count', 'positive'):
                out[key] = _validate_int(key, val, minimum=1 if kind == 'positive' else 0)
            else:
                if not isinstance(val, str) or not val.strip() or '\n' in val or '\r' in val:
                    raise SkillError(f'setup {key} must be a non-empty single-line string, got {val!r}')
                out[key] = val.strip()
        elif key == 'tasks':
            out[key] = _validate_str_list('tasks', val)
        elif key == 'wake_schedule':
            out[key] = _wake_schedule_text(val)
        elif key == 'hours':
            out[key] = _parse_hours(val)
        elif key == 'mode':
            if val not in VALID_MODES:
                raise SkillError(f'setup mode must be one of {sorted(VALID_MODES)}, got {val!r}')
            out[key] = val
        elif key == 'profile_suffix':
            if not isinstance(val, str):
                raise SkillError(f'setup profile_suffix must be a string, got {val!r}')
            if val and not PROFILE_SUFFIX_RE.fullmatch(val):
                raise SkillError(f'setup profile_suffix must match [a-z0-9][a-z0-9-]*, got {val!r}')
            out[key] = val
        elif key == 'harness':
            if val not in VALID_HARNESSES:
                raise SkillError(f'setup harness must be one of {sorted(VALID_HARNESSES)}, got {val!r}')
            out[key] = val
        elif key in ('workers', 'prompt_tokens', 'output_tokens', 'tool_output_bytes', 'port_base'):
            out[key] = _validate_int(key, val, minimum=1)
        elif key in ('code_mode_output_tokens', 'messages_max_tokens', 'max_model_tokens'):
            out[key] = _validate_int(key, val, minimum=0)
        elif key == 'subnet_octet':
            if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 255):
                raise SkillError(f'setup subnet_octet must be an integer in 0..255, got {val!r}')
            out[key] = val
        elif key == 'compact_fraction':
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0.0 < float(val) < 1.0):
                raise SkillError(f'setup compact_fraction must be a float in (0, 1), got {val!r}')
            out[key] = float(val)
        elif key in ('skip_eval', 'copilot_no_remote_flag_enabled',
                     'agent_disable_web_search', 'agent_explicit_model', 'agent_shutdown_archive_ignored',
                     'ci_gate', 'model_route', 'evaluate_with_services', 'import_history'):
            if not isinstance(val, bool):
                raise SkillError(f'setup {key} must be a boolean, got {val!r}')
            out[key] = val
        elif key == 'network':
            if not isinstance(val, str) or val.strip().lower() not in VALID_NETWORKS:
                raise SkillError(f'setup network must be one of {sorted(VALID_NETWORKS)}, got {val!r}')
            out[key] = val.strip().lower()
        elif key == 'event_context':
            if not isinstance(val, str) or val.strip().lower() not in VALID_EVENT_CONTEXTS:
                raise SkillError(f'setup event_context must be one of {sorted(VALID_EVENT_CONTEXTS)}, got {val!r}')
            out[key] = val.strip().lower()
        elif key in ('allow_domains', 'labels'):
            out[key] = _validate_str_list(key, val, allow_empty=True)
        elif key == 'required_checks':
            if isinstance(val, str):
                out[key] = [item.strip() for item in val.split(';') if item.strip()]
            elif isinstance(val, (list, tuple)):
                items = []
                for entry in val:
                    if not isinstance(entry, str) or not entry.strip():
                        raise SkillError(f'setup {key} entries must be non-empty strings, got {entry!r}')
                    items.append(entry.strip())
                out[key] = items
            else:
                raise SkillError(f'setup {key} must be a semicolon-delimited string or list of strings, got {val!r}')
        elif key == 'agent_models':
            if isinstance(val, dict):
                cleaned_models: dict[str, str] = {}
                for k, v in val.items():
                    key_str = str(k).strip()
                    val_str = str(v).strip()
                    if not key_str or not val_str or ',' in key_str or '=' in key_str or '\n' in val_str:
                        raise SkillError(f'setup agent_models entry {k!r}={v!r} is invalid')
                    cleaned_models[key_str] = val_str
                out[key] = cleaned_models
            elif isinstance(val, str):
                out[key] = val.strip()
            else:
                raise SkillError(f'setup agent_models must be a dict or string, got {val!r}')
        elif key == 'extra_mounts':
            if isinstance(val, str):
                out[key] = [item.strip() for item in val.split(',') if item.strip()]
            elif isinstance(val, (list, tuple)):
                out[key] = [str(item).strip() for item in val if str(item).strip()]
            else:
                raise SkillError(f'setup extra_mounts must be a string or list of mount specs, got {val!r}')
        elif key == 'worker_cpus':
            if isinstance(val, bool):
                raise SkillError(f'setup worker_cpus must be a positive number or "auto", got {val!r}')
            if isinstance(val, (int, float)):
                if float(val) <= 0:
                    raise SkillError(f'setup worker_cpus must be > 0, got {val!r}')
                out[key] = str(val)
            elif isinstance(val, str) and (val.strip() == 'auto' or _positive_number(val)):
                out[key] = val.strip()
            else:
                raise SkillError(f'setup worker_cpus must be a positive number or "auto", got {val!r}')
        elif key == 'upstream_auth_style':
            if not isinstance(val, str) or val.strip().lower() not in VALID_AUTH_STYLES:
                raise SkillError(f'setup upstream_auth_style must be one of {sorted(VALID_AUTH_STYLES)}, got {val!r}')
            out[key] = val.strip().lower()
        elif key == 'copilot_provider_type':
            if not isinstance(val, str) or val.strip().lower() not in VALID_COPILOT_PROVIDERS:
                raise SkillError(f'setup copilot_provider_type must be one of {sorted(VALID_COPILOT_PROVIDERS)}, got {val!r}')
            out[key] = val.strip().lower()
        elif key == 'skills':
            if isinstance(val, str) and val.strip().lower() in ('none', 'off', 'false'):
                out[key] = []
            else:
                out[key] = _validate_str_list('skills', val, allow_empty=True)
        elif key == 'disable_skills':
            out[key] = _validate_str_list('disable_skills', val, allow_empty=True)
        elif key == 'extra_env':
            if not isinstance(val, dict):
                raise SkillError(f'setup extra_env must be a dict[str, str], got {type(val).__name__}')
            cleaned: dict[str, str] = {}
            for env_key, env_val in val.items():
                if not isinstance(env_key, str) or not ENV_KEY_RE.fullmatch(env_key):
                    raise SkillError(f'setup extra_env key {env_key!r} must be a valid env identifier')
                if env_val is None:
                    continue
                text_val = str(env_val)
                if '\n' in text_val or '\r' in text_val:
                    raise SkillError(f'setup extra_env[{env_key!r}] must not contain newlines')
                cleaned[env_key] = text_val
            out[key] = cleaned
        elif key == 'harness_config':
            if not isinstance(val, (str, Path)) or not str(val).strip():
                raise SkillError(f'setup harness_config must be a non-empty path, got {val!r}')
            out[key] = str(val).strip()
        else:
            if not isinstance(val, str) or not val.strip() or '\n' in val or '\r' in val:
                raise SkillError(f'setup {key} must be a non-empty single-line string, got {val!r}')
            out[key] = val.strip()
    return out


def _setup_to_env(resolved: dict[str, Any], own: dict[str, SetupKey] | None = None) -> dict[str, str]:
    """Convert normalized setup values into shell/dotenv environment strings."""
    env: dict[str, str] = {}
    extra = resolved.get('extra_env')
    if isinstance(extra, dict):
        for env_key, env_val in extra.items():
            env[env_key] = str(env_val)
    for key, spec in (own or {}).items():
        val = resolved.get(key)
        if val is not None:
            env[spec.variable] = ('1' if val else '0') if spec.kind == 'flag' else str(val)
    for key, env_name in SETUP_ENV_MAP.items():
        val = resolved.get(key)
        if val is None:
            continue
        if key == 'tasks':
            env[env_name] = ' '.join(val)
        elif key == 'skills':
            env[env_name] = 'none' if not val else ' '.join(val)
        elif key == 'disable_skills':
            # Empty too: a task's for_task(disable_skills=[]) clears the run-wide list.
            env[env_name] = ' '.join(val)
        elif key in ('skip_eval', 'ci_gate', 'model_route', 'evaluate_with_services', 'import_history'):
            env[env_name] = '1' if val else '0'
        elif key in ('copilot_no_remote_flag_enabled', 'agent_disable_web_search',
                     'agent_explicit_model', 'agent_shutdown_archive_ignored'):
            env[env_name] = 'true' if val else 'false'
        elif key in ('allow_domains', 'labels'):
            env[env_name] = ','.join(val)
        elif key == 'required_checks':
            env[env_name] = ';'.join(val)
        elif key == 'agent_models':
            if isinstance(val, dict):
                env[env_name] = ','.join(f'{k}={v}' for k, v in val.items())
            else:
                env[env_name] = str(val)
        elif key == 'extra_mounts':
            env[env_name] = ','.join(val)
        elif key == 'agent_image_tag':
            env[env_name] = str(val)
            env.setdefault('TAG', str(val))
        else:
            env[env_name] = str(val)
    return env


def seconds(value: float) -> float:
    return float(value)


def minutes(value: float) -> float:
    return float(value) * 60.0


def hours(value: float) -> float:
    return float(value) * 3600.0


def parse_duration(value: Any) -> float:
    """Parse a duration value (number of seconds, or string like '20m', '30min', '1.5h', '90s'): a finite
    number of seconds, never negative."""
    seconds = _duration(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise SkillError(f'invalid duration: {value!r} (a duration is a finite, non-negative time)')
    return seconds


def _duration(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        match = DURATION_RE.match(text)
        if match:
            amount = float(match.group(1))
            unit = match.group(2).lower()
            if unit.startswith('h'):
                return amount * 3600.0
            if unit.startswith('m'):
                return amount * 60.0
            return amount
        try:
            return float(text)
        except ValueError:
            pass
    raise SkillError(f'invalid duration: {value!r}')


def evaluate_time(expr: Any, config: 'SkillConfig', end: float) -> float:
    """A hook's time setting in seconds: a number, a duration string, or a function of the config
    (and, when it takes two arguments, of the run's length). A setting given as a value is a duration. What a
    function works out is a time on the run's clock: it may lie before the run began (`end - cutoff` in a run
    shorter than the cutoff: the time has passed) or never come (infinite), but it is a number."""
    if callable(expr):
        # By what the function takes, so that an error inside it is its own, not a call with fewer arguments.
        try:
            takes_end = len(inspect.signature(expr).parameters) >= 2
        except (TypeError, ValueError):
            takes_end = True
        seconds = _duration(expr(config, end) if takes_end else expr(config))
        if math.isnan(seconds):
            raise SkillError('invalid time: it is not a number (nan)')
        return seconds
    return parse_duration(expr)


def parse_override_value(raw: str, template: Any) -> Any:
    """Coerce a CLI/env override string to match a declared parameter's type."""
    text = raw.strip()
    if isinstance(template, bool):
        low = text.lower()
        if low in ('1', 'true', 'yes', 'on'):
            return True
        if low in ('0', 'false', 'no', 'off'):
            return False
        raise SkillError(f'expected boolean value, got {raw!r}')
    if isinstance(template, int):
        # A count. A parameter that takes a duration ('20m') is declared with a float default.
        try:
            return int(text)
        except ValueError:
            raise SkillError(f'expected a whole number, got {raw!r}') from None
    if isinstance(template, float):
        return parse_duration(text)
    if isinstance(template, (list, dict)):
        try:
            parsed = json.loads(text)
        except ValueError as err:
            raise SkillError(f'expected JSON {type(template).__name__}, got {raw!r}: {err}') from None
        if not isinstance(parsed, type(template)):
            raise SkillError(f'expected JSON {type(template).__name__}, got {type(parsed).__name__}')
        return parsed
    if template is None:
        if text.lower() in ('none', 'null', ''):
            return None
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text


def check_override_value(value: Any, template: Any) -> Any:
    """An override given as a value (a JSON object's, or a derived config's): it must be of the declared
    parameter's kind, since a skill would otherwise fail on it in the middle of a run."""
    if template is None:
        return value
    if isinstance(template, bool):
        expected, fits = 'true or false', isinstance(value, bool) or (isinstance(value, int) and value in (0, 1))
        if fits:
            return bool(value)
    elif isinstance(template, int):
        expected, fits = 'a whole number', isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(template, float):
        # Durations are seconds: finite, and never negative.
        expected = 'a number of seconds or a duration'
        fits = (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                and value >= 0)
        if fits:
            return float(value)
    elif isinstance(template, (list, dict, str)):
        kind = type(template)
        expected = {list: 'a list', dict: 'an object', str: 'text'}[kind]
        fits = isinstance(value, kind) or (kind is list and isinstance(value, tuple))
    else:
        return value
    if not fits:
        raise SkillError(f'expected {expected}, got {value!r}')
    return value


def _positive_number(text: str) -> bool:
    try:
        number = float(text)
    except ValueError:
        return False
    return math.isfinite(number) and number > 0


def parse_param_string(spec: str) -> dict[str, str]:
    """Parse comma-or-space-separated key=value overrides (respecting JSON brackets/quotes)."""
    if not spec or not spec.strip():
        return {}
    stripped = spec.strip()
    if stripped.startswith('{'):
        try:
            data = json.loads(stripped)
        except ValueError as error:
            raise SkillError(f'the parameters are not a JSON object: {error}') from None
        if not isinstance(data, dict):
            raise SkillError('SKILL_PARAMS JSON must be an object')
        return data
    items: dict[str, str] = {}
    current = []
    depth = 0
    quote = None

    def add(token: str) -> None:
        if '=' not in token:
            raise SkillError(f'parameter override must be key=value, got {token!r}')
        key, value = token.split('=', 1)
        value = value.strip()
        # key="two words" names the text inside the quotes; JSON values keep theirs.
        if len(value) >= 2 and value[0] in '"\'' and value[-1] == value[0] and value[0] not in value[1:-1]:
            value = value[1:-1]
        items[key.strip()] = value

    for ch in stripped:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'") and (not current or current[-1] == '='):
            # A quote opens a value only where the value starts: the apostrophe of don't is a letter.
            quote = ch
            current.append(ch)
        elif ch in ('[', '{'):
            depth += 1
            current.append(ch)
        elif ch in (']', '}'):
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch in (',', ';', ' ', '\t', '\n') and depth == 0:
            token = ''.join(current).strip()
            current = []
            if token:
                add(token)
        else:
            current.append(ch)
    token = ''.join(current).strip()
    if token:
        add(token)
    return items


@dataclass
class ParamSpec:
    name: str
    default: Any
    description: str = ''


@dataclass
class HookSpec:
    name: str
    kind: str  # 'at' | 'every' | 'on'
    fn: Callable
    # Schedule/event parameters (callables receive SkillConfig)
    when: Any = None
    interval: Any = None
    start: Any = 0.0
    until: Any = None
    event: str | None = None
    predicate: Callable | None = None
    serial: bool = False
    enabled: bool | Callable[['SkillConfig'], bool] = True
    group: str | None = None
    description: str = ''

    def is_enabled(self, config: 'SkillConfig') -> bool:
        if callable(self.enabled):
            return bool(self.enabled(config))
        return bool(self.enabled)


@dataclass
class BriefSpec:
    source: str | Callable[['SkillConfig'], str | None]
    when: bool | Callable[['SkillConfig'], bool] = True
    name: str | None = None

    def render(self, config: 'SkillConfig') -> str | None:
        if callable(self.when):
            if not self.when(config):
                return None
        elif not self.when:
            return None
        text = self.source(config) if callable(self.source) else self.source
        if text is None:
            return None
        stripped = str(text).strip()
        return stripped or None


class SkillConfig:
    """Single-file programmatic steering config for prompts, hooks, state, and agent workflows."""

    def __init__(self, name: str = 'default', *, prompt_dirs: list[str | Path] | None = None):
        self.name = name
        self.prompt_dirs: list[Path] = []
        if prompt_dirs:
            for d in prompt_dirs:
                self.add_prompt_dir(d)
        # The task's own prompt directories; any added later (a run's, a derived config's) change its texts.
        self._own_prompt_dirs = list(self.prompt_dirs)
        self._param_specs: dict[str, ParamSpec] = {}
        self.params: dict[str, Any] = {}
        self._prompts: dict[str, str | Callable] = {}
        # A skill's own texts (skills/library/<skill>.py): what is used when neither the config nor the
        # task's prompt directories have a prompt of that name; and the group of the parts each leaves to
        # the task, whoever's version of the text is used.
        self._prompt_defaults: dict[str, str] = {}
        self._prompt_parts: dict[str, str] = {}
        self._prompt_transforms: dict[str, list[Callable]] = {}
        self._briefs: list[BriefSpec] = []
        self.hooks: list[HookSpec] = []
        self.lifecycle_hooks: dict[str, list[Callable]] = {}
        self.state_defaults: dict[str, Any] = {}
        self.envs: dict[str, Callable] = {}
        self._enabled_filter: set[str] | None = None
        self._disabled_filter: set[str] = set()
        self._explicit_params: set[str] = set()
        self._setup: dict[str, Any] = {}
        self._task_setup: dict[str, dict[str, Any]] = {}
        self._setup_keys: dict[str, SetupKey] = {}

    # ---- task / run / harness / team setup
    def setup_key(self, name: str, variable: str, kind: str = 'text') -> 'SkillConfig':
        """Declare a setup field of the task's own, for `setup()` and `for_task()`: what the task's launch
        scripts read as the environment variable `variable`. `kind` is `text`, `count` (a whole number
        from 0), `positive` (from 1) or `flag` (true/false, written as 1/0)."""
        if not isinstance(name, str) or not name.isidentifier() or name in VALID_SETUP_KEYS:
            raise SkillError(f'setup_key name must be a new identifier, got {name!r}')
        if not isinstance(variable, str) or not ENV_KEY_RE.fullmatch(variable) or variable in SETUP_ENV_MAP.values():
            raise SkillError(f'setup_key {name}: {variable!r} must be an environment variable no setup field has')
        if kind not in SETUP_KEY_KINDS:
            raise SkillError(f'setup_key {name}: kind must be one of {", ".join(SETUP_KEY_KINDS)}, got {kind!r}')
        self._setup_keys[name] = SetupKey(variable, kind)
        return self

    def setup_variables(self) -> list[str]:
        """Every environment variable `setup()` can set: the ones all tasks have and the task's own."""
        return [*SETUP_ENV_MAP.values(), *(spec.variable for spec in self._setup_keys.values())]

    def setup(self, **kwargs: Any) -> 'SkillConfig':
        """Configure run-wide task, team, harness, model, image, and skill defaults.

        Unspecified fields (or values set to None) defer to core/agent/config/harness.json and
        script defaults. Caller environment variables and CLI flags still outrank values
        configured here.
        """
        normalized = _normalize_setup_fields(kwargs, self._setup_keys)
        for key, val in normalized.items():
            if key == 'extra_env' and isinstance(val, dict) and isinstance(self._setup.get('extra_env'), dict):
                merged = dict(self._setup['extra_env'])
                merged.update(val)
                self._setup['extra_env'] = merged
            elif val is None:
                self._setup.pop(key, None)
            else:
                self._setup[key] = val
        return self

    def for_task(self, task_id: str, **kwargs: Any) -> 'SkillConfig':
        """Override setup fields for a specific task ID (e.g. 'jgm__pandoc.5caad90')."""
        if not isinstance(task_id, str) or not task_id.strip():
            raise SkillError(f'for_task task_id must be a non-empty string, got {task_id!r}')
        key_id = task_id.strip()
        normalized = _normalize_setup_fields(kwargs, self._setup_keys)
        if 'tasks' in normalized:
            raise SkillError('for_task() cannot override tasks; set tasks in config.setup(tasks=...)')
        # They name every task's profile: a task with its own would be generated under one name
        # and run under another.
        for key in ('profile_suffix', 'mode'):
            if key in normalized:
                raise SkillError(f'for_task() cannot override {key}; set it in config.setup({key}=...)')
        bucket = self._task_setup.setdefault(key_id, {})
        for key, val in normalized.items():
            if key == 'extra_env' and isinstance(val, dict) and isinstance(bucket.get('extra_env'), dict):
                merged = dict(bucket['extra_env'])
                merged.update(val)
                bucket['extra_env'] = merged
            elif val is None:
                bucket.pop(key, None)
            else:
                bucket[key] = val
        return self

    def resolve_setup(self, task: str | None = None) -> dict[str, Any]:
        """Return merged setup settings (base + optional per-task override)."""
        resolved = dict(self._setup)
        if 'extra_env' in resolved and isinstance(resolved['extra_env'], dict):
            resolved['extra_env'] = dict(resolved['extra_env'])
        if task and task in self._task_setup:
            override = self._task_setup[task]
            for key, val in override.items():
                if key == 'extra_env' and isinstance(val, dict):
                    merged = dict(resolved.get('extra_env') or {})
                    merged.update(val)
                    resolved['extra_env'] = merged
                else:
                    resolved[key] = val
        return resolved

    def setup_env(self, task: str | None = None) -> dict[str, str]:
        """Render resolved setup settings as environment variables."""
        return _setup_to_env(self.resolve_setup(task), self._setup_keys)

    def task_setup_env(self, task: str) -> dict[str, str]:
        """Render only the task-specific overrides for `task` as environment variables."""
        if task not in self._task_setup:
            return {}
        return _setup_to_env(self._task_setup[task], self._setup_keys)

    def add_prompt_dir(self, directory: str | Path) -> None:
        path = Path(directory)
        if not path.is_absolute():
            path = (ROOT / path).resolve()
        if path not in self.prompt_dirs:
            self.prompt_dirs.append(path)

    # ---- parameters
    def param(self, name: str, default: Any, *, description: str = '') -> Any:
        if name not in self._param_specs:
            self._param_specs[name] = ParamSpec(name, default, description)
            self.params[name] = default
        return self.params[name]

    def get(self, name: str, default: Any = None) -> Any:
        return self.params.get(name, default)

    def apply_params(self, overrides: dict[str, Any] | str | None) -> None:
        if not overrides:
            return
        mapping = parse_param_string(overrides) if isinstance(overrides, str) else dict(overrides)
        for key, value in mapping.items():
            if key not in self._param_specs:
                raise SkillError(f'unknown skill parameter {key!r}; known: {", ".join(sorted(self._param_specs))}')
            template = self._param_specs[key].default
            try:
                if isinstance(value, str) and not isinstance(template, str):
                    self.params[key] = parse_override_value(value, template)
                else:
                    self.params[key] = check_override_value(value, template)
            except SkillError as error:
                raise SkillError(f'skill parameter {key}: {error}') from None
            self._explicit_params.add(key)

    def select_hooks(self, *, enabled: list[str] | None = None, disabled: list[str] | None = None) -> None:
        """Restrict active hooks/groups by name (e.g. from SKILLS env var or run.json). The worker skill has no
        hooks and is in every run: naming it selects nothing more, and it cannot be disabled."""
        known = {h.name for h in self.hooks} | {h.group for h in self.hooks if h.group}
        if disabled and ALWAYS_ON in disabled:
            raise SkillError(f'the {ALWAYS_ON} skill cannot be disabled: every worker\'s session begins with it')
        if enabled is not None:
            enabled = [name for name in enabled if name != ALWAYS_ON]
            unknown = sorted(set(enabled) - known)
            if unknown:
                raise SkillError(f'unknown skill(s): {", ".join(unknown)}; known: {", ".join(sorted(known))}')
            self._enabled_filter = set(enabled)
            # A skill named by one of its hooks is switched on as when it is named itself.
            groups = {hook.group for hook in self.hooks if hook.group and hook.name in self._enabled_filter}
            for selected in self._enabled_filter | groups:
                flag_name = f'{selected}_enabled'
                if flag_name in self._param_specs and flag_name not in self._explicit_params:
                    if isinstance(self._param_specs[flag_name].default, bool):
                        self.params[flag_name] = True
        if disabled:
            unknown = sorted(set(disabled) - known)
            if unknown:
                raise SkillError(f'unknown disabled skill(s): {", ".join(unknown)}; known: {", ".join(sorted(known))}')
            self._disabled_filter.update(disabled)

    def active_hooks(self) -> list[HookSpec]:
        known = {h.name for h in self.hooks} | {h.group for h in self.hooks if h.group}
        if self._enabled_filter is not None:
            unknown = sorted(self._enabled_filter - known)
            if unknown:
                raise SkillError(f'unknown skill(s): {", ".join(unknown)}; known: {", ".join(sorted(known))}')
        if self._disabled_filter:
            unknown = sorted(self._disabled_filter - known)
            if unknown:
                raise SkillError(f'unknown disabled skill(s): {", ".join(unknown)}; known: {", ".join(sorted(known))}')
        out = []
        for hook in self.hooks:
            if not hook.is_enabled(self):
                continue
            names = {hook.name} | ({hook.group} if hook.group else set())
            if self._enabled_filter is not None and not (names & self._enabled_filter):
                continue
            if names & self._disabled_filter:
                continue
            out.append(hook)
        return out

    def validate(self) -> None:
        """Reject what a run could not do: every active periodic hook needs a positive interval, and every
        text that leaves parts to the task must find them (the old role parts are refused). Call after the
        parameters, the skill selection and the prompt directories are final."""
        for directory in self.prompt_dirs:
            if (directory / 'role').is_dir():
                raise SkillError(f"{directory / 'role'}: the role's parts are prompts worker/<name> now "
                                 f"({directory / 'worker'}/<name>.txt, ${{WORKER_<NAME>}})")
        for name in sorted(self._prompt_parts):
            if self.has_prompt(name):
                self.render_prompt(name, partial=True)
        for hook in self.active_hooks():
            what = f'skill {hook.group or hook.name}: {hook.name}'
            settings = {'every': (('interval', hook.interval), ('start', hook.start), ('until', hook.until)),
                        'at': (('time', hook.when),)}.get(hook.kind, ())
            times = {}
            for label, setting in settings:
                if setting is None:
                    continue
                try:
                    # A run of two hours, as an example of a run's length. A time worked out from it may lie
                    # before the run (a cutoff longer than two hours), which is no fault of the config.
                    times[label] = evaluate_time(setting, self, 7200.0)
                except Exception as error:
                    raise SkillError(f'{what}: its {label} is not a duration ({error})') from None
            interval = times.get('interval')
            if interval is not None and not 0 < interval < float('inf'):
                raise SkillError(f'{what} would run every {interval:g} s; '
                                 'its interval must be positive (disable the skill instead)')

    # ---- state
    def state(self, name: str | None = None, default: Any = None, **defaults: Any) -> None:
        if name is not None:
            self.state_defaults[name] = default
        for key, val in defaults.items():
            self.state_defaults[key] = val

    # ---- prompts & briefs
    def prompt(self, name: str, template: str | Callable | None = None) -> Callable | None:
        """Register or override a named prompt template (string or callable), or decorate a function."""
        if name.startswith('role/'):
            raise SkillError(f"prompt {name!r}: the role's parts are prompts worker/<name> now")
        if template is not None:
            self._prompts[name] = template
            return None

        def decorator(fn: Callable) -> Callable:
            self._prompts[name] = fn
            return fn

        return decorator

    def prompt_default(self, name: str, text: str, *, parts: str | None = None) -> None:
        """A skill's own text for a prompt: used when neither the config (`prompt`) nor the task's prompt
        directories have one of that name. The first skill to give a name its default keeps it. `parts`
        names the group of the parts the text leaves to the task (${<PARTS>_<NAME>}, the prompt
        <parts>/<name>), in whichever version of the text is used."""
        if not isinstance(text, str):
            raise SkillError(f'prompt_default {name!r} must be a text')
        if parts is not None:
            if not PART_GROUP_RE.fullmatch(parts):
                raise SkillError(f'prompt_default {name!r}: parts must be an upper-case name, not {parts!r}')
            self._prompt_parts.setdefault(name, parts)
        self._prompt_defaults.setdefault(name, text)

    def prompt_defaults(self, texts: dict[str, str], *, parts: dict[str, str] | None = None) -> None:
        """A skill's own texts (`PROMPTS` at the end of its file), each a `prompt_default`; `parts` names the part
        group of each text that leaves parts to the task."""
        for name, text in texts.items():
            self.prompt_default(name, text, parts=(parts or {}).get(name))

    def has_prompt(self, name: str) -> bool:
        """Whether the config, the task's prompt directories or a skill has a prompt of this name."""
        try:
            self._raw_prompt(name)
        except SkillError:
            return False
        return True

    def template(self, name: str) -> str:
        """A prompt's text as it is found, before anything is put in it: the config's own, else the task's
        file, else the skill's default."""
        raw = self._raw_prompt(name)
        if callable(raw):
            raise SkillError(f'prompt {name!r} is a function, not a text')
        return raw

    def prompt_transform(self, name: str) -> Callable:
        """Register a programmatic transform(text, vars, config) -> str for a named prompt (or '*' for all)."""
        def decorator(fn: Callable) -> Callable:
            self._prompt_transforms.setdefault(name, []).append(fn)
            return fn

        return decorator

    def worker_brief(
        self,
        source: str | Callable[['SkillConfig'], str | None] | None = None,
        *,
        when: bool | Callable[['SkillConfig'], bool] = True,
        name: str | None = None,
    ) -> Any:
        """Register a section rendered into ${SKILL_BRIEFS} in the workers' AGENTS.md."""
        if source is not None:
            self._briefs.append(BriefSpec(source=source, when=when, name=name))
            return source

        def decorator(fn: Callable) -> Callable:
            # Named only when the caller names it (a skill's name, which the selection then decides on): the
            # function's own name is no skill's, and the brief would be dropped whenever a selection is in force.
            self._briefs.append(BriefSpec(source=fn, when=when, name=name))
            return fn

        return decorator

    def _raw_prompt(self, name: str) -> str | Callable:
        if name in self._prompts:
            return self._prompts[name]
        candidates = [name] if name.endswith(('.txt', '.md')) else [f'{name}.txt', f'{name}.md']
        # The task's texts first (the config's directories: tasks/<task>/prompts), then the skill's own.
        for directory in self.prompt_dirs:
            for candidate in candidates:
                path = directory / candidate
                if path.is_file():
                    return path.read_text(encoding='utf-8')
        if name in self._prompt_defaults:
            return self._prompt_defaults[name]
        raise SkillError(f'prompt {name!r} is not among the skills\' texts, inline definitions or '
                         f'{[str(d) for d in self.prompt_dirs]}')

    def _with_parts(self, name: str, text: str, values: dict[str, Any]) -> str:
        """Put the task's parts into a text that declares a group of them (prompt_default(parts=...)):
        ${<GROUP>_<NAME>} is the prompt <group>/<name>, and the parts a part names go in too. A part goes in
        without the newlines at its end; one that is empty or blank, on a line of its own, takes that line and
        the empty line before it away (at the top of the text, the empty line after it)."""
        group = self._prompt_parts.get(name)
        if group is None:
            return text
        if group == 'WORKER' and OLD_ROLE_PART_RE.search(text):
            raise SkillError(f"prompt {name!r} has {OLD_ROLE_PART_RE.search(text).group(0)}: the role's parts are "
                             '${WORKER_<NAME>} now (worker/<name>.txt among its prompts)')
        pattern = re.compile(r'\$\{(' + group + r')_([A-Z0-9_]+)\}')

        def part(match: re.Match, depth: int) -> str:
            key, prompt = f'{group}_{match[2]}', f'{group.lower()}/{match[2].lower()}'
            if depth >= PART_DEPTH:
                raise SkillError(f'prompt {name!r}: its parts name parts more than {PART_DEPTH} deep '
                                 f'(does {prompt} name itself?)')
            try:
                raw = self._raw_prompt(prompt)
            except SkillError:
                raise SkillError(f'prompt {name!r} has ${{{key}}}, and the task has no part for it '
                                 f'({prompt}.txt among its prompts)') from None
            return fill(str(raw(values, self) if callable(raw) else raw), depth + 1).rstrip('\n')

        def fill(body: str, depth: int) -> str:
            if not pattern.search(body):
                return body
            lines: list[str] = []
            after_top = False
            for line in body.split('\n'):
                if after_top:
                    after_top = False
                    if not line.strip():
                        continue
                alone = pattern.fullmatch(line.strip())
                if alone is not None:
                    inserted = part(alone, depth)
                    if not inserted.strip():
                        if lines and not lines[-1].strip():
                            lines.pop()
                        after_top = not lines
                        continue
                    lines.append(line.replace(alone.group(0), inserted, 1))
                else:
                    lines.append(pattern.sub(lambda match: part(match, depth), line))
            return '\n'.join(lines)

        return fill(text, 0)

    def render_prompt(self, name: str, variables: dict[str, Any] | None = None, *, partial: bool = False) -> str:
        """Render a named prompt with the task's parts of it (for a text that declares a group of them),
        ${VAR} substitution and any registered transforms."""
        values = dict(variables or {})
        raw = self._raw_prompt(name)
        if callable(raw):
            text = self._with_parts(name, str(raw(values, self)), values)
        else:
            text = self._with_parts(name, str(raw), values)
            if values or not partial:
                def repl(match: re.Match) -> str:
                    key = match.group(1)
                    if key in values:
                        return str(values[key])
                    if partial:
                        return match.group(0)
                    raise SkillError(f'prompt {name!r} is missing template variable ${{{key}}}')

                text = PLACEHOLDER_RE.sub(repl, text)
        for transform in (*self._prompt_transforms.get(name, ()), *self._prompt_transforms.get('*', ())):
            text = str(transform(text, values, self))
        group = self._prompt_parts.get(name)
        left = group and re.search(r'\$\{' + group + r'_[A-Z0-9_]+\}', text)
        if left:
            raise SkillError(f'prompt {name!r} still has {left.group(0)} after its transforms: the task\'s parts go '
                             'in before them')
        return text

    def worker_texts(self) -> dict[str, str]:
        """What a worker's session begins with, as the run's skills give it: the role (`agents`, with the task's
        parts in it), which the session gets as its instructions, and the kickoff (`kickoff`), its first
        message; both with the values only a worker or the runner has left as ${...}. Raises when the
        configuration has not got them: it needs the worker skill (register_worker)."""
        missing = [name for name in WORKER_TEXTS if not self.has_prompt(name)]
        if missing:
            raise SkillError(f'the skill config gives the workers no {" and no ".join(missing)}: it needs the worker '
                             'skill (register_worker(config), skills/library/worker.py)')
        texts = {name: self.render_prompt(name, partial=True) for name in WORKER_TEXTS}
        # As the worker's entrypoint checks the role (core/agent/entrypoint.sh): no part of the task's, or one
        # named the old way, may be left in it, from the role or from a part of it.
        left = sorted(set(re.findall(r'\$\{(?:WORKER|ROLE)_[A-Z0-9_]*\}', texts['agents'])))
        if left:
            raise SkillError(f'the worker\'s role still has {", ".join(left)}: every worker would refuse to start '
                             '(the role\'s parts are prompts worker/<name>, ${WORKER_<NAME>})')
        return texts

    def render_briefs(self) -> str:
        """Render all enabled worker briefs separated by blank lines."""
        active_names = {h.name for h in self.active_hooks()} | {h.group for h in self.active_hooks() if h.group}
        parts = []
        for brief in self._briefs:
            if brief.name and self._enabled_filter is not None and brief.name not in active_names:
                continue
            if brief.name and brief.name in self._disabled_filter:
                continue
            text = brief.render(self)
            if text:
                parts.append(text)
        return '\n\n'.join(parts) + ('\n' if parts else '')

    def export_prompts(self, out_dir: str | Path) -> dict[str, Path]:
        """Export to out_dir what the workers' sessions begin with (worker_texts): briefs.md, the worker's
        role (prompts/agents.md, which core/agent/entrypoint.sh reads) and the kickoff (prompts/kickoff.txt,
        for the runner), and the task's briefs (benchmark_brief.txt, task_brief.txt) when the config changes
        them. The runner does this once, before any worker starts. Raises, writing nothing, when the
        configuration has no role or kickoff. Each file is replaced whole, so a worker that starts meanwhile
        never reads half of one."""
        texts = self.worker_texts()
        out = Path(out_dir)
        # Everything is rendered before anything is written: a text that fails leaves no file of the set.
        files = {'briefs.md': self.render_briefs(), 'prompts/agents.md': texts['agents'],
                 'prompts/kickoff.txt': texts['kickoff']}
        for prompt_name in ('benchmark_brief', 'task_brief'):
            if self._brief_changed(prompt_name):
                files[f'prompts/{prompt_name}.txt'] = self.render_prompt(prompt_name, partial=True)
        written: dict[str, Path] = {}
        for relative, text in files.items():
            path = out / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            staged = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
            staged.write_text(text, encoding='utf-8')
            os.replace(staged, path)
            written[relative] = path
        return written

    def _brief_changed(self, name: str) -> bool:
        """Whether the config changes a task brief: inline, by a transform, or in a prompt directory the task's
        own were not (a run's, a derived config's)."""
        if name in self._prompts or name in self._prompt_transforms or '*' in self._prompt_transforms:
            return True
        for directory in self.prompt_dirs:
            if any((directory / f'{name}{suffix}').is_file() for suffix in ('.txt', '.md')):
                return directory not in self._own_prompt_dirs
        return False

    # ---- hooks
    def _register_hook(self, spec: HookSpec) -> Callable:
        if any(h.name == spec.name for h in self.hooks):
            raise SkillError(f'duplicate hook name {spec.name!r}')
        self.hooks.append(spec)
        return spec.fn

    def at(
        self,
        when: float | str | Callable[['SkillConfig', float], float],
        *,
        name: str | None = None,
        group: str | None = None,
        enabled: bool | Callable[['SkillConfig'], bool] = True,
        description: str = '',
    ) -> Callable:
        """Schedule a one-shot hook at a run-relative time (seconds, duration string, or fn(config, end) -> sec)."""
        def decorator(fn: Callable) -> Callable:
            return self._register_hook(HookSpec(
                name=name or fn.__name__,
                kind='at',
                fn=fn,
                when=when,
                serial=True,
                enabled=enabled,
                group=group,
                description=description or ((fn.__doc__ or '').strip().splitlines()[0] if fn.__doc__ else ''),
            ))

        return decorator

    def every(
        self,
        interval: float | str | Callable[['SkillConfig'], float],
        *,
        start: float | str | Callable[['SkillConfig'], float] = 0.0,
        until: float | str | Callable[['SkillConfig', float], float] | None = None,
        name: str | None = None,
        group: str | None = None,
        serial: bool = True,
        enabled: bool | Callable[['SkillConfig'], bool] = True,
        description: str = '',
    ) -> Callable:
        """Schedule a periodic hook."""
        def decorator(fn: Callable) -> Callable:
            return self._register_hook(HookSpec(
                name=name or fn.__name__,
                kind='every',
                fn=fn,
                interval=interval,
                start=start,
                until=until,
                serial=serial,
                enabled=enabled,
                group=group,
                description=description or ((fn.__doc__ or '').strip().splitlines()[0] if fn.__doc__ else ''),
            ))

        return decorator

    def on(
        self,
        event: str,
        *,
        when: Callable | None = None,
        name: str | None = None,
        group: str | None = None,
        serial: bool = False,
        enabled: bool | Callable[['SkillConfig'], bool] = True,
        description: str = '',
    ) -> Callable:
        """Register an event-driven hook (session.begin, session.end, turn.begin, turn.end, tool.begin, tool.end,
        board.entry, chat.message, repo.push, host.error)."""
        if event not in HOOK_EVENTS:
            raise SkillError(f'no event {event!r} for a hook; the events are {", ".join(sorted(HOOK_EVENTS))}')

        def decorator(fn: Callable) -> Callable:
            return self._register_hook(HookSpec(
                name=name or fn.__name__,
                kind='on',
                fn=fn,
                event=event,
                predicate=when,
                serial=serial,
                enabled=enabled,
                group=group,
                description=description or ((fn.__doc__ or '').strip().splitlines()[0] if fn.__doc__ else ''),
            ))

        return decorator

    # ---- lifecycle hooks (prepare / sync / export / evaluate)
    def lifecycle(self, phase: str) -> Callable:
        """Register a task lifecycle hook for `prepare`, `sync`, `export`, or `evaluate`."""
        key = str(phase).strip().lower()
        if key not in VALID_LIFECYCLE_PHASES:
            raise SkillError(f'unknown lifecycle phase {phase!r}; valid: {", ".join(sorted(VALID_LIFECYCLE_PHASES))}')

        def decorator(fn: Callable) -> Callable:
            self.lifecycle_hooks.setdefault(key, []).append(fn)
            return fn

        return decorator

    def run_lifecycle(self, phase: str, context: dict[str, Any] | None = None) -> list[Any]:
        """Run registered lifecycle hooks for `phase` in registration order."""
        key = str(phase).strip().lower()
        if key not in VALID_LIFECYCLE_PHASES:
            raise SkillError(f'unknown lifecycle phase {phase!r}; valid: {", ".join(sorted(VALID_LIFECYCLE_PHASES))}')
        handlers = self.lifecycle_hooks.get(key) or []
        results = []
        ctx = dict(context or {})
        for fn in handlers:
            results.append(fn(self, ctx))
        return results

    # ---- environments
    def env(self, name: str) -> Callable:
        """Register an environment recipe: fn(host, *args, **kwargs) -> EnvSpec."""
        def decorator(fn: Callable) -> Callable:
            self.envs[name] = fn
            return fn

        return decorator

    def describe(self) -> dict[str, Any]:
        """Return a summary of params, active hooks, prompts, lifecycle hooks, and environments."""
        active = self.active_hooks()
        summary = dict(
            name=self.name,
            setup=self.resolve_setup(),
            params={k: dict(value=self.params[k], default=spec.default, description=spec.description)
                    for k, spec in self._param_specs.items()},
            hooks=[dict(name=h.name, group=h.group, kind=h.kind, event=h.event, serial=h.serial,
                        description=h.description) for h in active],
            lifecycle={phase: [fn.__name__ for fn in fns] for phase, fns in sorted(self.lifecycle_hooks.items())},
            prompts=sorted(self._prompts.keys() | self._prompt_defaults.keys()),  # the skills' texts and its own
            envs=sorted(self.envs.keys()),
        )
        if self._task_setup:
            summary['task_overrides'] = {task: dict(vals) for task, vals in sorted(self._task_setup.items())}
        return summary


# Modules that config files imported and that hold a SkillConfig: what those files build on.
_CONFIG_BASES: set[str] = set()
# A load takes those modules out of the import cache and executes them again, so loads take turns:
# two at once would extend each other's config or lose a module mid-import (a runner loads one in
# each attempt's thread). Re-entrant, since a config file may load another.
_LOADING = threading.RLock()


def _holds_config(module: Any) -> bool:
    return any(isinstance(value, SkillConfig) for value in list(getattr(module, '__dict__', {}).values()))


def _forget_config_bases() -> None:
    """A config file usually extends a task pack's module-level `config`
    (`from tasks.<task>.skill_pack import config`). Drop the packs, and the user's own modules that
    earlier loads built on, from the import cache, so the next load executes them again and extends a
    config of its own. Other modules stay cached; a later `import` of a pack returns the modules of the
    most recent load."""
    for name, module in list(sys.modules.items()):
        if (name in _CONFIG_BASES or name.startswith('tasks.')) and _holds_config(module):
            del sys.modules[name]
            # `from tasks.<task> import skill_pack` reads the package's attribute, not the import cache.
            package, _, child = name.rpartition('.')
            if getattr(sys.modules.get(package), child, None) is module:
                delattr(sys.modules[package], child)


def load_config_file(
    path: str | Path | None = None,
    *,
    params: dict[str, Any] | str | None = None,
    prompt_dirs: list[str | Path] | None = None,
    enabled: list[str] | None = None,
    disabled: list[str] | None = None,
    validate: bool = True,
) -> SkillConfig:
    """Load a single-file Python skill config: a task's pack (tasks/<task>/skill_pack.py) or a file of
    the user's that builds on one. A relative path is relative to the checkout.

    The file may either expose a `config: SkillConfig` attribute or a `configure(config: SkillConfig)` function.
    Every call returns a config of its own, however often the same file (or the pack it extends) is loaded.
    """
    if not path:
        raise SkillError('no skill config named: give the path of a task\'s pack (tasks/<task>/skill_pack.py) '
                         'or of a file that builds on one')
    target = Path(path)
    if not target.is_absolute():
        target = (ROOT / target).resolve()
    if not target.is_file():
        raise SkillError(f'skill config file not found: {target}')
    mod_name = f'_skill_config_{target.stem}_{abs(hash(str(target))) & 0xffffff:x}'
    spec = importlib.util.spec_from_file_location(mod_name, target)
    if spec is None or spec.loader is None:
        raise SkillError(f'cannot load skill config from {target}')
    module = importlib.util.module_from_spec(spec)
    # A config file imports the skills (`skills.*`) and the task packs (`tasks.<task>.skill_pack`) by name.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    with _LOADING:
        _forget_config_bases()
        before = set(sys.modules)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as err:
            sys.modules.pop(mod_name, None)
            if isinstance(err, SkillError):
                raise
            raise SkillError(f'error loading skill config {target}: {err}') from err
        finally:
            _CONFIG_BASES.update(name for name in set(sys.modules) - before - {mod_name}
                                 if _holds_config(sys.modules.get(name)))

    cfg = getattr(module, 'config', None)
    configure = getattr(module, 'configure', None)
    if callable(configure):
        cfg = cfg if isinstance(cfg, SkillConfig) else SkillConfig(target.stem)
        result = configure(cfg)
        if isinstance(result, SkillConfig):
            cfg = result
    if not isinstance(cfg, SkillConfig):
        raise SkillError(f'{target} must define `config = SkillConfig(...)` or `def configure(config): ...`')
    if prompt_dirs:
        # After the config's own directories: what the config names keeps its precedence.
        for d in prompt_dirs:
            cfg.add_prompt_dir(d)
    if params:
        cfg.apply_params(params)
    if enabled is not None or disabled:
        cfg.select_hooks(enabled=enabled, disabled=disabled)
    # A caller that applies the run's parameters and selection itself validates after them (validate=False).
    if validate:
        cfg.validate()
    return cfg
