"""Run configuration, skills selection and planning helpers."""

from __future__ import annotations

import functools
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

from .util import ROOT, canonical_hash, ephemeral_port_range, load_module, sha256, write_json

EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# Harnesses other than Copilot: their display name and the provider whose API they speak.
NATIVE_HARNESSES = dict(claude=("Claude Code", "anthropic"), codex=("Codex", "openai"))
# What a run configuration may hold besides the keys of its defaults (tasks.py's DEFAULTS).
COMMON_KEYS = {"suite", "tasks_dir", "run_dir", "model_env_file", "deadline_seconds", "model", "provider",
               "wire_model", "harness", "harness_version", "copilot_version", "reasoning_effort",
               "max_prompt_tokens", "max_output_tokens", "workers", "max_active_workers", "port_base",
               "subnet_pool", "skills", "skill_config", "skill_params", "skill_disable", "docker", "harbor",
               "images", "worker_memory_mb", "wake_schedule", "prices"}
# The skill settings a task's runner takes from its caller, as ProgramBench's scripts do, by the key a run
# configuration names each under: DeepSWE reads them when it downloads and when it plans a run (--skill-config
# beside SKILL_CONFIG). Later commands run what the plan holds.
SKILL_ENVIRONMENT = dict(skill_config="SKILL_CONFIG", skill_params="SKILL_PARAMS", skills="SKILLS",
                         skill_disable="SKILL_DISABLE")
# The prices of a model the locked price map does not list: US dollars per million tokens of each class.
PRICE_KEYS = ("input", "cached_input", "cache_write", "output")
# A setting whose alternative is gone: a 1-worker attempt is always a team of one. A configuration that
# still says so is accepted; one that asks for the alternative is not.
RETIRED = dict(team_of_one=(True, "the standalone single-agent baseline is gone: one worker is a team of one"))


# An attempt's networks are /24s (networks.py): 253 containers each, and its stack has nine besides the workers and
# their routers (what core/tools/gen_compose_prod.py renders for DeepSWE besides them).
STACK_SERVICES = 9
MAX_TEAM = (253 - STACK_SERVICES) // 2

# DeepSWE's own prompts: its versions of the skills' texts, its parts of them, and its briefs.
PROMPTS = ROOT / "tasks/deepswe/prompts"


def worker_memory_mb(config: dict, task: dict) -> int:
    """A worker's memory limit in MiB (and that of a skill's agent): the task's own allowance, or the run's
    cap (worker_memory_mb) when that is lower, for a host that cannot give every worker the task's."""
    cap = config.get("worker_memory_mb")
    return min(task["memory_mb"], cap) if cap else task["memory_mb"]


def skills_package():
    """This checkout's skills infrastructure (skills/infra/). The skills package is not installed: the
    runners import it by its path, and a skill config imports the task packs (tasks/<task>/skill_pack.py)
    from the same root."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import skills.infra.config
    import skills.infra.host
    return skills.infra


def skill_runtime():
    """The single-file Python skill config loader and its error type (skills/infra/)."""
    package = skills_package()
    return package.config.load_config_file, package.host.SkillError


def name_list(value, key: str) -> list[str]:
    """Skill names as a configuration's `key` gives them: a list, or their names in one line."""
    if isinstance(value, str):
        return skills_package().host.parse_selection(value) or []
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError(f"{key} must be a list of skill names, or their names in one line")
    return [name.strip() for name in value if name.strip()]


def parse_skills_selection(value, skill_params: dict | None,
                           known: set | None = None) -> tuple[list[str] | None, dict]:
    """A configuration's `skills` as (enabled groups or hooks, parameter overrides).

    `skills` is a list of names, their names in one line, or absent (the names are None then). A list
    entry may also be an object {name, params} (`module` is the older spelling of `name`); a param is the
    parameter of that name (`landing_left`, `tester_racers`), else `<name>_<param>` (`racers` of `tester`),
    of the skill config's parameters (`known`)."""
    params = dict(skill_params or {})
    if value is None:
        return None, params
    if isinstance(value, str):
        return name_list(value, "skills"), params
    if not isinstance(value, list):
        raise ValueError("skills must be a list of skill names, or their names in one line")
    names = []
    for item in value:
        if isinstance(item, str):
            if item.strip():
                names.append(item.strip())
        elif isinstance(item, dict):
            name = str(item.get("name") or item.get("module") or "").strip()
            if not name:
                raise ValueError("a skill entry object requires a 'name'")
            names.append(name)
            entry_params = item.get("params") or {}
            if not isinstance(entry_params, dict):
                raise ValueError(f"skill {name!r} params must be an object")
            for key, entry in entry_params.items():
                prefixed = key if key.startswith(f"{name}_") else f"{name}_{key}"
                params[key if known is not None and key in known and prefixed not in known else prefixed] = entry
        else:
            raise ValueError("each skill entry must be a string or an object")
    return names, params


def load_skill_config(skill_config: str, prompt_dirs: list, enabled: list | None, params: dict,
                      disabled: list | None = None, validate: bool = True):
    load_config_file, failure = skill_runtime()
    try:
        return load_config_file(skill_config, prompt_dirs=[str(d) for d in prompt_dirs], params=params,
                                enabled=enabled, disabled=disabled, validate=validate)
    except failure as error:
        raise ValueError(f"skills: {error}") from None


def skill_probe(skill_config: str):
    """The skill config as its file has it, before a run's parameters and selection are applied: it declares the
    parameters, holds the file's own setup, and reads a value as the parameter's kind."""
    return load_skill_config(skill_config, [], None, {}, validate=False)


def attempt_skills(skills, skill_params: dict | None, *, skill_config: str, prompt_dirs: list,
                   disabled: list | None = None):
    """An attempt's skills as (enabled names, parameters, loaded skill config), from what its plan names. The
    plan records what a worker's session begins with from this, and the skill runtime is started with the same."""
    # A plan names its skills. An entry with parameters of its own needs the config's, to tell whose they are.
    known = None
    if any(isinstance(item, dict) for item in skills or ()):
        known = set(skill_probe(skill_config).params)
    enabled, params = parse_skills_selection(skills, skill_params, known)
    return enabled, params, load_skill_config(skill_config, prompt_dirs, enabled, params, disabled)


def skill_config_path(name: str, *beside: Path) -> str:
    """A skill config's absolute path. A relative one is relative to the checkout, as it is for the skills'
    loader and ProgramBench's scripts; a run configuration's may also be beside that file (`beside`)."""
    candidate = Path(name).expanduser()
    if not candidate.is_absolute():
        candidate = next((base / candidate for base in (ROOT, *beside) if (base / candidate).is_file()),
                         ROOT / candidate)
    return str(candidate.resolve())


def skill_environment(skill_config: str | None = None) -> dict:
    """The skill settings the caller names outside a run configuration, under the configuration's keys: the
    skill config (--skill-config and SKILL_CONFIG, which must name one file), the parameter overrides
    (SKILL_PARAMS), and the selection and disable list (SKILLS, SKILL_DISABLE), read as ProgramBench's scripts
    read them. A blank variable is not set, and neither is a disable list of nothing."""
    if skill_config is not None and not skill_config.strip():
        raise ValueError("--skill-config names no file")
    environ = {key: os.environ.get(variable, "").strip() for key, variable in SKILL_ENVIRONMENT.items()}
    if skill_config is None and not any(environ.values()):
        return {}
    package = skills_package()
    value = {}
    files = [skill_config_path(name) for name in (skill_config, environ["skill_config"]) if name]
    if len(set(files)) > 1:
        raise ValueError(f"skill_config: --skill-config names {files[0]}, SKILL_CONFIG {files[1]}; "
                         "name it in one place")
    if files:
        value["skill_config"] = files[0]
    if environ["skill_params"]:
        try:
            value["skill_params"] = package.config.parse_param_string(environ["skill_params"])
        except package.host.SkillError as error:
            raise ValueError(f"SKILL_PARAMS: {error}") from None
    skills, disabled = (package.host.parse_selection(environ[key]) for key in ("skills", "skill_disable"))
    if skills is not None:
        value["skills"] = skills
    if disabled:
        value["skill_disable"] = disabled
    return value


def disable_list(value) -> list[str]:
    """A configuration's skill_disable: a list of names, or their names in one line."""
    return [] if value is None else name_list(value, "skill_disable")


def skill_names(names) -> frozenset:
    """Skill names as a selection reads them: in any order, once each, and without the worker skill, which every
    run has."""
    return frozenset(names) - {skills_package().config.ALWAYS_ON}


def param_value(probe, key: str, value):
    """A parameter's value as the skill config reads it (`probe`: skill_probe): `true`, `True` and 1 are one
    value, and so are `25m` and 1500."""
    _, failure = skill_runtime()
    try:
        probe.apply_params({key: value})
    except failure as error:
        raise ValueError(f"skills: {error}") from None
    return probe.params[key]


def check_skill_agreement(ours: dict, outside: dict, probe, holder: str, advice: str,
                          complete: bool = False) -> None:
    """Refuse the caller's skill settings (`outside`: skill_environment) that differ from the ones `holder` has
    (`ours`, under the same keys): another skill config, another selection or disable list, another value for a
    parameter. Names compare as sets, and parameters as the skill config reads them (`probe`: skill_probe;
    without it they are not compared). Only what both name is compared, unless `ours` is `complete` (a plan's):
    then what it does not have differs too."""
    def conflict(key, mine, theirs, name=""):
        caller = ("--skill-config or " if key == "skill_config" else "") + SKILL_ENVIRONMENT[key]
        return ValueError(f"{key}{name}: {holder} has {mine}, {caller} {theirs}; {advice}")

    if "skill_config" in outside and ours.get("skill_config"):
        if skill_config_path(ours["skill_config"]) != outside["skill_config"]:
            raise conflict("skill_config", ours["skill_config"], outside["skill_config"])
    for key in ("skills", "skill_disable"):
        if key in outside and (complete or ours.get(key) is not None):
            if skill_names(ours.get(key) or []) != skill_names(outside[key]):
                raise conflict(key, ours.get(key) or [], outside[key])
    params = ours.get("skill_params") or {}
    for name, theirs in (outside.get("skill_params", {}) if probe is not None else {}).items():
        if name not in params:
            if complete:
                raise ValueError(f"skill_params {name}: {holder} does not set it, SKILL_PARAMS has {theirs}; {advice}")
        elif param_value(probe, name, params[name]) != param_value(probe, name, theirs):
            raise conflict("skill_params", params[name], theirs, f" {name}")


def skill_settings(value: dict, outside: dict, *, default_skill_config: str, prompt_dirs: list) -> dict:
    """A run's skill settings as its plan records them, from its configuration (`value`) and its caller
    (`outside`: skill_environment): the skill config, the names of the skills the run has, their parameters, and
    the names it leaves out. What both name must agree. A selection nobody names is the skill config's own: its
    `setup(skills=...)`, else the skills it has on, `<skill>_enabled` parameters counted, as for ProgramBench's
    scripts and `python3 -m skills check`; so is the disable list (`setup(disable_skills=...)`)."""
    _, failure = skill_runtime()
    holder, advice = "the run configuration", "name it in one place"
    ours = dict(skill_config=value.get("skill_config") or None)
    check_skill_agreement(ours, outside, None, holder, advice)
    skill_config = ours["skill_config"] or outside.get("skill_config") or default_skill_config
    # What the run changes comes after, and the config is validated with it.
    probe = skill_probe(skill_config)
    # An entry's own parameters are the configuration's, like those under skill_params.
    names, params = parse_skills_selection(value.get("skills"), value.get("skill_params"), set(probe.params))
    ours.update(skills=names, skill_params=params, skill_disable=disable_list(value.get("skill_disable")) or None)
    check_skill_agreement(ours, outside, probe, holder, advice)
    for name, theirs in outside.get("skill_params", {}).items():
        params.setdefault(name, theirs)
    setup = probe.resolve_setup()
    if names is None:
        names = outside.get("skills", setup.get("skills"))
    disabled = ours["skill_disable"] or outside.get("skill_disable") or list(setup.get("disable_skills") or [])
    try:
        if names is None:
            # Nobody names a selection: the skills the config has on, which the plan then names.
            own = load_skill_config(skill_config, prompt_dirs, None, params, disabled, validate=False)
            names = list(dict.fromkeys(hook.group or hook.name for hook in own.active_hooks()))
        config = load_skill_config(skill_config, prompt_dirs, names, params, disabled)
        config.active_hooks()
        config.render_briefs()
        # What a worker's session begins with: the run needs the worker skill's role and kickoff.
        config.worker_texts()
    except failure as error:
        raise ValueError(f"skills: {error}") from None
    return dict(skill_config=skill_config, skills=names, skill_params=params, skill_disable=disabled)


def check_skill_environment(config: dict) -> None:
    """Refuse a command that follows the plan when the caller names skill settings the plan (its `config`) does
    not have: they are read when a run is planned, so naming them now would change nothing."""
    outside = skill_environment()
    if outside:
        probe = skill_probe(config["skill_config"]) if "skill_params" in outside else None
        check_skill_agreement(config, outside, probe, "the plan", "skill settings are read when a run is planned: "
                              "make a fresh plan, or unset them", complete=True)


def same_skill_settings(plan: dict, other: dict) -> bool:
    """Whether two plans run the same skills: one skill config (by its content), one selection and disable list,
    and parameters the skill config reads as the same values."""
    ours, theirs = plan["config"], other["config"]
    if (plan.get("skill_config_sha256") != other.get("skill_config_sha256")
            or any(skill_names(ours.get(key) or []) != skill_names(theirs.get(key) or [])
                   for key in ("skills", "skill_disable"))):
        return False
    mine, yours = ours.get("skill_params") or {}, theirs.get("skill_params") or {}
    if mine == yours:
        return True
    if mine.keys() != yours.keys():
        return False
    probe = skill_probe(ours["skill_config"])
    return all(param_value(probe, key, mine[key]) == param_value(probe, key, yours[key]) for key in mine)


def harness_release(config: dict) -> str:
    return config["copilot_version"] if config["harness"] == "copilot" else config["harness_version"]


@functools.cache
def _harness_config():
    return load_module("agensh_harness_config", ROOT / "core/agent/harness_config.py")


def harness_settings(config: dict):
    """The attempt's harness settings, in the shared harness configuration (core/agent/harness_config.py);
    the harness's own output limit is left to it."""
    return _harness_config().load_config(environ={}, overrides=dict(
        harness=config["harness"], version=harness_release(config), model=config["model"],
        reasoning_effort=config["reasoning_effort"], prompt_tokens=config["max_prompt_tokens"],
        output_tokens=None, tool_output_bytes=1048576, compact_fraction=None))


def check_model_settings(value: dict) -> None:
    """The model, its provider and the release of the selected harness. A release the configuration
    leaves open ("latest", or empty) is the harness's latest one: it is looked up here, so that the
    plan records the exact release its attempts run."""
    if value["provider"] not in ("openai", "anthropic"):
        raise ValueError("provider must be openai or anthropic")
    if value["reasoning_effort"] not in EFFORTS:
        raise ValueError("reasoning_effort must be one of " + ", ".join(EFFORTS))
    if value["harness"] not in ("copilot", *NATIVE_HARNESSES):
        raise ValueError("harness must be copilot, claude or codex")
    key = "copilot_version" if value["harness"] == "copilot" else "harness_version"
    if value[key] in ("", "latest", None):
        value[key] = _harness_config().latest_version(value["harness"])
    if value["harness"] == "copilot":
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(value["copilot_version"])):
            raise ValueError("copilot_version must be latest or an exact release")
        return
    name, provider = NATIVE_HARNESSES[value["harness"]]
    if not re.fullmatch(r"\d+\.\d+\.\d+", str(value["harness_version"])):
        raise ValueError(f"harness_version must be latest or an exact {name} release")
    if value["provider"] != provider:
        raise ValueError(f"{name} requires the {provider} provider")
    if value["harness"] == "claude" and value["reasoning_effort"] in ("none", "minimal"):
        raise ValueError("Claude Code supports low, medium, high, xhigh or max effort")


def read_run_config(path: Path, defaults: dict, *, default_suite: Path, default_skill_config: str,
                    prompt_dirs: list, minimum_deadline: int, skill_config: str | None = None) -> dict:
    """Read a run configuration (JSON or YAML), resolve its paths against the file's directory and
    validate the keys every run configuration has. `defaults` holds the defaults of every other key it accepts.
    Its skill settings are the file's and the caller's, `skill_config` being the --skill-config flag
    (skill_settings)."""
    import yaml
    path = path.expanduser().resolve()
    # JSON as JSON (YAML refuses a tab that JSON allows), anything else as YAML.
    value = json.loads(path.read_text()) if path.suffix == ".json" else yaml.safe_load(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("Run configuration must be an object")
    if any(key in value for key in ("api_key", "token", "upstream_token")):
        raise ValueError("Put model credentials in model_env_file, not in run configuration")
    value = dict(value)
    for key in ("tasks_dir", "run_dir", "model_env_file"):
        if not value.get(key):
            raise ValueError(f"Configuration requires {key}")
        value[key] = str((path.parent / Path(value[key]).expanduser()).resolve())
    value["suite"] = str((path.parent / Path(value.get("suite", default_suite)).expanduser()).resolve())
    for key, (only, reason) in RETIRED.items():
        if value.pop(key, only) is not only:
            raise ValueError(f"{key} is no longer a setting ({reason}); remove it")
    value = defaults | value
    unknown = set(value) - (set(defaults) | COMMON_KEYS)
    if unknown:
        raise ValueError("Unknown configuration keys: " + ", ".join(sorted(unknown)))
    # A skill config is named relative to the checkout, or to the run configuration's directory.
    if value.get("skill_config"):
        value["skill_config"] = skill_config_path(value["skill_config"], path.parent)
    if not isinstance(value.get("skill_params") or {}, dict):
        raise ValueError("skill_params must be an object")
    for key in ("model", "wire_model", "tasks_dir", "run_dir", "model_env_file"):
        if not isinstance(value[key], str) or "\n" in value[key] or "\r" in value[key]:
            raise ValueError(f"{key} must be a single-line string")
    workers = value["workers"]
    if (not isinstance(workers, list) or not workers or len(set(workers)) != len(workers)
            or any(type(n) is not int or n < 1 for n in workers)):
        raise ValueError("workers must be a nonempty list of distinct positive integers")
    for key in ("max_active_workers", "max_prompt_tokens", "max_output_tokens", "port_base"):
        if type(value[key]) is not int or value[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    if max(workers) > value["max_active_workers"]:
        raise ValueError("A team cannot exceed max_active_workers")
    if max(workers) > MAX_TEAM:
        raise ValueError(f"A team of more than {MAX_TEAM} workers does not fit in an attempt's /24 networks")
    if value.get("subnet_pool") is not None:
        try:
            pool = ipaddress.ip_network(value["subnet_pool"])
        except (TypeError, ValueError):
            raise ValueError("subnet_pool must be an IPv4 network such as 10.240.0.0/12") from None
        if pool.version != 4 or pool.prefixlen > 22:
            raise ValueError("subnet_pool must be an IPv4 network of at least a /22 (an attempt takes three /24s)")
    # How far apart the workers' wakes begin, by minute of the ramp (core/common/wake_schedule.py).
    wake = load_module("agensh_wake_schedule", ROOT / "core/common/wake_schedule.py")
    try:
        value["wake_schedule"] = wake.as_json(wake.parse(value.get("wake_schedule")))
    except (ValueError, TypeError) as error:
        raise ValueError(f"wake_schedule: {error}") from None
    prices = value.get("prices")
    if prices is not None and (not isinstance(prices, dict) or set(prices) != set(PRICE_KEYS) or any(
            type(price) not in (int, float) or not math.isfinite(price) or price < 0 for price in prices.values())):
        raise ValueError("prices must be null or an object of " + ", ".join(PRICE_KEYS)
                         + ": US dollars per million tokens")
    cap = value.get("worker_memory_mb")
    if cap is not None and (type(cap) is not int or cap < 1):
        raise ValueError("worker_memory_mb must be null or a positive integer of MiB")
    if not isinstance(value["images"], dict):
        raise ValueError("images must be an object")
    check_model_settings(value)
    try:
        harness_settings(value)
    except (ValueError, TypeError) as error:
        raise ValueError(f"harness settings: {error}") from None
    value.update(skill_settings(value, skill_environment(skill_config), default_skill_config=default_skill_config,
                                prompt_dirs=prompt_dirs))
    for key in ("docker", "harbor"):
        if (not isinstance(value[key], list) or not value[key]
                or not all(isinstance(part, str) and part for part in value[key])):
            raise ValueError(f"{key} must be a command argument list")
    if "deadline_seconds" in value and (type(value["deadline_seconds"]) is not int
                                        or value["deadline_seconds"] <= minimum_deadline):
        raise ValueError(f"deadline_seconds must exceed {minimum_deadline}")
    for path_key in ("run_dir", "model_env_file"):
        if Path(value[path_key]).is_relative_to(Path(value["tasks_dir"])):
            raise ValueError(f"{path_key} must be outside the benchmark task directory")
    return value


def check_ports(config: dict, attempts: list) -> None:
    """Every attempt publishes two loopback ports from port_base; they must be real ports that the
    kernel will not hand out as ephemeral ones."""
    if attempts[-1]["mm_port"] > 65535:
        raise ValueError("port_base and attempt count exceed the available port range")
    low_port, high_port = config["port_base"], attempts[-1]["mm_port"]
    eph_low, eph_high = ephemeral_port_range()
    if low_port <= eph_high and high_port >= eph_low:
        raise ValueError(
            f"port range {low_port}-{high_port} overlaps Linux ephemeral ports {eph_low}-{eph_high}; "
            f"choose port_base outside that range (for example {eph_high + 1001} or below {eph_low})")


# The runtime an attempt runs, besides the runner's own files (tasks.py's SOURCES): a change to any of it after
# planning invalidates the plan.
SOURCE_PATTERNS = (
    "core/agent/Dockerfile*", "core/agent/*.py", "core/agent/*.sh", "core/agent/*/*", "core/common/*.py",
    "core/proxy/*.py", "core/tools/gen_compose_prod.py", ".dockerignore", "skills/**/*.py",
)
SOURCE_DIRECTORIES = ("core/mini-router", "core/board-service", "core/secret-service", "core/docker/bootstrap",
                      "core/docker/nginx-edge", "core/docker/mysql-init")
SKIPPED_PARTS = {"node_modules", "__pycache__", "dist", ".venv", ".pytest_cache"}


def source_hashes(patterns=()) -> dict:
    """Hashes of the runtime and of the runner's own files (`patterns`, globs from the checkout's root)."""
    files = set()
    for pattern in (*SOURCE_PATTERNS, *patterns):
        files.update(p for p in ROOT.glob(pattern) if p.is_file())
    for directory in SOURCE_DIRECTORIES:
        files.update(p for p in (ROOT / directory).rglob("*") if p.is_file())
    # By the parts of a file's path in the checkout: a checkout kept under a directory named dist is hashed.
    return {str(p.relative_to(ROOT)): sha256(p.read_bytes()) for p in sorted(files)
            if not SKIPPED_PARTS & set(p.relative_to(ROOT).parts) and p.suffix not in (".pyc", ".log")}


def source_revision() -> str | None:
    """The checkout's commit, or None for a checkout that is not a Git repository (a release archive):
    the plan's source hashes pin the sources either way."""
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True, capture_output=True)
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def skill_config_hash(config: dict) -> str:
    path = Path(config["skill_config"])
    return sha256((path if path.is_absolute() else ROOT / path).read_bytes())


def seal_plan(run_dir: Path, value: dict) -> dict:
    value["skill_config_sha256"] = skill_config_hash(value["config"])
    value["plan_sha256"] = canonical_hash(value)
    write_json(run_dir / "plan.json", value)
    return value


def read_plan(run_dir: Path) -> dict:
    """plan.json with its checksum and location verified; the caller verifies sources, tasks and prompts."""
    value = json.loads((run_dir / "plan.json").read_text())
    if canonical_hash({k: v for k, v in value.items() if k != "plan_sha256"}) != value["plan_sha256"]:
        raise ValueError("Plan checksum mismatch")
    if Path(value["config"]["run_dir"]).resolve() != run_dir.resolve():
        raise ValueError("Run state was moved; mounts and project names are locked to its original path")
    return value


def verify_prompts(run_dir: Path, plan: dict) -> None:
    if plan.get("skill_config_sha256") != skill_config_hash(plan["config"]):
        raise ValueError("The skill config changed after planning; make a fresh plan")
    for attempt in plan["attempts"]:
        # By path in the attempt's directory: prompts/ (the task's briefs) and worker/ (what a session begins with).
        directory = run_dir / attempt["directory"]
        if any(sha256((directory / name).read_bytes()) != digest for name, digest in attempt["prompt_hashes"].items()):
            raise ValueError("Rendered prompts changed after planning")
