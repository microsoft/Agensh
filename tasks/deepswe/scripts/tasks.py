"""Resolve and freeze benchmark inputs without making any model requests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import re
import tomllib

import yaml

from . import settings
from .util import ROOT, sha256, write_json

# DeepSWE-specific files; shared code stays under ROOT. The task's prompts and its skill pack are beside
# the runner (tasks/deepswe/prompts, tasks/deepswe/skill_pack.py); the skills themselves are in skills/.
TASK = ROOT / "tasks/deepswe"
PROMPTS = settings.PROMPTS
DEFAULT_SKILL_CONFIG = "tasks/deepswe/skill_pack.py"
HARBOR_VERSION = "0.24.0"
DEFAULT_SUITE = TASK / "configs/deepswe-hard.yaml"
# What the harness does around a team's loop is steered by one Python skill config file, the task's pack
# or a file that builds on it (skills/README.md). A run that names no selection has the skills that file
# has on: in DeepSWE's pack the deadline reminders and publish_nudge; "tester" adds independent testers.
# A 1-worker attempt is a team of one; it may have its own number of trials, for pass@k. The harness's
# release is its latest unless the configuration names one; the plan records which it was.
DEFAULTS = dict(model="gpt-6.2-sol", provider="openai", wire_model="", harness="copilot", harness_version="",
                copilot_version="latest", reasoning_effort="high", max_prompt_tokens=272000,
                max_output_tokens=128000, workers=[1, 2, 4], single_trials=5, team_trials=3,
                max_active_workers=16, port_base=62000, docker=["sudo", "-n", "docker"],
                harbor=["uv", "run", "harbor"], images={})
SOURCES = ("tasks/deepswe/scripts/*.py", "tasks/deepswe/docker/*", "tasks/deepswe/compose_profile.py",
           "tasks/deepswe/pyproject.toml", "tasks/deepswe/uv.lock", "tasks/deepswe/skill_pack.py",
           "tasks/deepswe/tester/*", "tasks/deepswe/prompts/**/*")


def read_config(path: Path, skill_config: str | None = None) -> dict:
    value = settings.read_run_config(
        path, DEFAULTS, default_suite=DEFAULT_SUITE, default_skill_config=DEFAULT_SKILL_CONFIG,
        prompt_dirs=[PROMPTS], minimum_deadline=60, skill_config=skill_config)
    for key in ("single_trials", "team_trials"):
        if type(value[key]) is not int or value[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    if value["harness"] == "copilot" and value["harness_version"]:
        raise ValueError("Copilot's release is copilot_version; leave harness_version empty")
    return value


def read_suite(path: Path) -> dict:
    value = yaml.safe_load(path.read_text())
    datasets = value.get("datasets", []) if isinstance(value, dict) else []
    if len(datasets) != 1:
        raise ValueError("Select one pinned Harbor dataset")
    dataset = datasets[0]
    if not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9][a-z0-9_-]*", dataset.get("name", "")):
        raise ValueError("Use a Harbor org/dataset name")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", dataset.get("ref", "")):
        raise ValueError("The dataset must have an immutable sha256 ref")
    names = dataset.get("task_names", [])
    if not names or len(names) != len(set(names)):
        raise ValueError("List distinct exact task names in the suite")
    if any(not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9][a-z0-9_-]*", name) for name in names):
        raise ValueError("Use exact org/task task names, without wildcard filters")
    return dataset


def task_hashes(path: Path) -> dict:
    # Never read solution/; it is neither an agent input nor a grading dependency.
    files = [path / "task.toml", path / "instruction.md"]
    for directory in ("environment", "tests"):
        files.extend(p for p in (path / directory).rglob("*") if p.is_file())
    return {str(p.relative_to(path)): sha256(p.read_bytes()) for p in sorted(files)}


@dataclass(frozen=True)
class Task:
    name: str
    path: Path
    base_commit: str
    image: str
    repository: str
    budget: int
    cpus: int
    memory_mb: int
    environment: dict
    hashes: dict

    @classmethod
    def load(cls, path: Path) -> "Task":
        path = path.resolve()
        raw = tomllib.loads((path / "task.toml").read_text())
        metadata, environment = raw.get("metadata", {}), raw.get("environment", {})
        name = raw.get("task", {}).get("name") or "datacurve/" + metadata.get("task_id", path.name)
        base = metadata.get("base_commit_hash", "")
        image = environment.get("docker_image", "")
        if not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9][a-z0-9_-]*", name):
            raise ValueError(f"Invalid task name in {path}")
        if not re.fullmatch(r"[0-9a-f]{7,64}", base) or not image:
            raise ValueError(f"{name}: expected base_commit_hash and prebuilt docker_image")
        agent = raw.get("agent", {})
        network = agent.get("network_mode", environment.get("network_mode"))
        if network != "no-network" and not (network is None and environment.get("allow_internet") is False):
            raise ValueError(f"{name}: this adapter requires a no-network task")
        if raw.get("verifier", {}).get("environment_mode") != "separate":
            raise ValueError(f"{name}: expected DeepSWE v1.1's separate verifier")
        for required in ("instruction.md", "tests/test.sh"):
            if not (path / required).is_file():
                raise ValueError(f"{name}: missing {required}")
        budget = int(agent.get("timeout_sec", 0))
        cpus, memory = environment.get("cpus", 0), environment.get("memory_mb", 0)
        if budget <= 60 or not cpus or not memory:
            raise ValueError(f"{name}: task time, CPU and memory limits must be set")
        if (environment.get("workdir") or "/app") != "/app":
            raise ValueError(f"{name}: this DeepSWE adapter expects the repository at /app")
        return cls(name, path, base, image, metadata.get("repository_url", ""),
                   budget, int(cpus), int(memory), environment.get("env", {}), task_hashes(path))

    def lock(self) -> dict:
        return dict(name=self.name, path=str(self.path), base_commit=self.base_commit,
                    image=self.image, repository=self.repository, budget=self.budget,
                    cpus=self.cpus, memory_mb=self.memory_mb, environment=self.environment,
                    hashes=self.hashes)


def selected_tasks(directory: Path, suite: dict) -> list[Task]:
    wanted = suite["task_names"]
    found = {}
    candidates = [directory] if (directory / "task.toml").is_file() else sorted(
        {p.parent for p in directory.rglob("task.toml")})
    for path in candidates:
        raw = tomllib.loads((path / "task.toml").read_text())
        name = raw.get("task", {}).get("name") or "datacurve/" + raw.get("metadata", {}).get("task_id", path.name)
        if name in wanted:
            if name in found:
                raise ValueError("Duplicate task: " + name)
            found[name] = Task.load(path)
    missing = set(wanted) - found.keys()
    if missing:
        raise ValueError("Missing selected tasks: " + ", ".join(sorted(missing)))
    return [found[name] for name in wanted]


def source_hashes() -> dict:
    return settings.source_hashes(SOURCES)


# The longest post Mattermost stores on MySQL (its message column's 65,535 bytes, four to a character).
MAX_POST_CHARS = 16383


def budget_text(seconds: int) -> str:
    """The budget as the task brief states it. Every DeepSWE task's own budget is over an hour and the
    brief says only that; a shorter deadline_seconds is stated exactly."""
    return "more than 1h" if seconds > 3600 else f"{max(1, round(seconds / 60))} minutes"


def render_attempt(task: Task, attempt: dict, directory: Path, config: dict) -> dict:
    """What the attempt's workers are given, recorded with the plan in the attempt's directory; the run verifies
    the records before it starts, and the runner gives the workers these copies. In prompts/ the task's briefs
    with the attempt's values (the stack mounts benchmark_brief.txt into every worker); in worker/ what the
    run's skills begin a worker's session with, as `SkillConfig.export_prompts` writes it: the role, the
    kickoff and what the skills tell the workers. Returns their hashes, by path in the attempt's directory."""
    from harbor.models.task.task import strip_canary
    _, failure = settings.skill_runtime()
    skills = settings.attempt_skills(config["skills"], config.get("skill_params"),
                                     skill_config=config["skill_config"], prompt_dirs=[PROMPTS],
                                     disabled=config.get("skill_disable"))[2]
    prompts, worker = directory / "prompts", directory / "worker"
    prompts.mkdir(parents=True)
    try:
        # Through the run's skill config, so that its versions and transforms of the briefs are the ones given;
        # in one pass, so task text containing placeholder-shaped strings is never read as a template.
        task_brief = skills.render_prompt("task_brief", dict(
            TASK=task.name, REPOSITORY=task.repository, BASE_COMMIT=task.base_commit,
            BUDGET=budget_text(attempt["budget"]),
            INSTRUCTION=strip_canary((task.path / "instruction.md").read_text())))
        benchmark_brief = skills.render_prompt("benchmark_brief", dict(TASK_BRIEF=task_brief)).rstrip("\n") + "\n"
        skills.export_prompts(worker)
    except failure as error:
        raise ValueError(f"skills: {error}") from None
    (prompts / "task_brief.txt").write_text(task_brief)
    (prompts / "benchmark_brief.txt").write_text(benchmark_brief)
    # The kickoff is a direct message: Mattermost takes posts of up to 16,383 characters on MySQL. The team and
    # channel IDs the brief gets later are 26 characters each.
    kickoff = (worker / "prompts/kickoff.txt").read_text().replace("${TASK_BRIEF}", task_brief)
    if len(kickoff) + 2 * 26 > MAX_POST_CHARS:
        raise ValueError(f"{task.name}: the kickoff would be {len(kickoff) + 2 * 26} characters, and a Mattermost "
                         f"post holds {MAX_POST_CHARS}; shorten the task brief")
    # The stack mounts the briefs rendered above: the copies export_prompts writes for a config that changes
    # them are the templates, without this attempt's values.
    for name in ("benchmark_brief.txt", "task_brief.txt"):
        (worker / "prompts" / name).unlink(missing_ok=True)
    return {str(path.relative_to(directory)): sha256(path.read_bytes())
            for path in sorted((*prompts.rglob("*"), *worker.rglob("*"))) if path.is_file()}


def trials(config: dict, workers: int) -> int:
    return config["single_trials"] if workers == 1 else config["team_trials"]


def plan(config_path: Path, skill_config: str | None = None) -> dict:
    config = read_config(config_path, skill_config)
    suite = read_suite(Path(config["suite"]))
    tasks = selected_tasks(Path(config["tasks_dir"]), suite)
    download_lock = Path(config["tasks_dir"]) / "dataset-lock.json"
    dataset_verified = False
    if download_lock.is_file():
        lock = json.loads(download_lock.read_text())
        if (lock["dataset"]["name"] != suite["name"] or lock["dataset"]["ref"] != suite["ref"]
                or any(lock.get("task_hashes", {}).get(task.name) != task.hashes for task in tasks)):
            raise ValueError("Local tasks differ from the pinned download lock")
        dataset_verified = True
    run_dir = Path(config["run_dir"])
    if run_dir.exists():
        raise ValueError("Refusing to reuse run state: " + str(run_dir))
    # Validate all inputs and port allocations before creating run state.
    attempts = []
    run_id = sha256(str(run_dir).encode())[:12]
    for workers in config["workers"]:
        for repeat in range(1, trials(config, workers) + 1):
            for task in tasks:
                index = len(attempts)
                attempts.append(dict(task=task.name, workers=workers, repeat=repeat,
                                     directory=f"{task.name.split('/')[-1]}/n{workers}/trial-{repeat:03d}",
                                     project=f"agensh-deepswe-{run_id}-{index:04d}",
                                     budget=config.get("deadline_seconds", task.budget),
                                     http_port=config["port_base"] + 2 * index,
                                     mm_port=config["port_base"] + 2 * index + 1))
    settings.check_ports(config, attempts)
    run_dir.mkdir(parents=True, mode=0o700)
    try:
        for attempt in attempts:
            task = next(task for task in tasks if task.name == attempt["task"])
            attempt["prompt_hashes"] = render_attempt(task, attempt, run_dir / attempt["directory"], config)
        return settings.seal_plan(run_dir, dict(
            schema_version=2, harbor_version=HARBOR_VERSION, source_revision=settings.source_revision(),
            source_hashes=source_hashes(), config=config, dataset=suite, dataset_verified=dataset_verified,
            tasks=[task.lock() for task in tasks], attempts=attempts))
    except BaseException:
        # Preserve a partial plan for inspection; do not make it look launchable.
        (run_dir / "PLAN_FAILED").touch()
        raise


def load_plan(run_dir: Path, verify: bool = True) -> dict:
    value = settings.read_plan(run_dir)
    if verify:
        if value["source_hashes"] != source_hashes():
            raise ValueError("Runtime source or prompts changed after planning; make a fresh plan")
        for task in value["tasks"]:
            if Task.load(Path(task["path"])).lock() != task:
                raise ValueError("Task changed after planning: " + task["name"])
        settings.verify_prompts(run_dir, value)
    return value


def download_suite(config_path: Path, skill_config: str | None = None) -> None:
    """Use Harbor's package resolver, retaining task refs in a local download lock."""
    from harbor.models.job.config import DatasetConfig
    from harbor.tasks.client import TaskClient

    config = read_config(config_path, skill_config)
    suite = read_suite(Path(config["suite"]))
    directory = Path(config["tasks_dir"])
    if directory.exists():
        raise ValueError("Refusing to overwrite task data: " + str(directory))

    async def resolve():
        dataset = DatasetConfig.model_validate(suite)
        configs = await dataset.get_task_configs()
        directory.mkdir(parents=True)
        result = await TaskClient().download_tasks([item.get_task_id() for item in configs],
                                                   output_dir=directory, export=True)
        selected = selected_tasks(directory, suite)
        write_json(directory / "dataset-lock.json", dict(
            dataset=suite, tasks=[item.model_dump(mode="json") for item in configs],
            downloads=[item.model_dump(mode="json") for item in result.results],
            task_hashes={task.name: task.hashes for task in selected}))

    asyncio.run(resolve())
