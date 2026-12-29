"""A DeepSWE task as its Harbor package defines it (DeepSWE v1.1, datacurve/deep-swe-1-1).

    <task>/task.toml          its name, repository and base commit, its image, the agent's budget and resources
    <task>/instruction.md     what is asked: the team's request
    <task>/environment/       how the task's image was built (the image itself is prebuilt: docker_image)
    <task>/tests/             the verifier's hidden tests: Harbor's, for grading; never given to a team
    <task>/solution/          the reference solution: never read here, never given to a team

A task's image has its repository at /app, at the base commit, with its dependencies installed; the task is
offline, and it is graded in a container of the verifier's own from the patch that the team's work is.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import tomllib

NAME = re.compile(r'[a-z0-9_-]+/[a-z0-9][a-z0-9_-]*')
# Lines that mark benchmark data, at the top of an instruction: Harbor removes them before an agent sees it
# (harbor.models.task.task.strip_canary), and so does this.
CANARY = re.compile(r'^(<!--.*canary.*-->|#.*canary.*)$', re.IGNORECASE)


class TaskError(ValueError):
    """The directory is no task this runner can run."""


def strip_canary(text: str) -> str:
    """The instruction without its leading canary lines and the blank lines after them."""
    lines = text.split('\n')
    index = 0
    while index < len(lines) and CANARY.match(lines[index].strip()):
        index += 1
    while index < len(lines) and lines[index].strip() == '':
        index += 1
    return '\n'.join(lines[index:])


def budget_text(seconds: float) -> str:
    """The budget as the task's description states it. Every DeepSWE task's own is over an hour, and it says
    only that; a shorter one that a run is given is stated exactly."""
    return 'more than 1h' if seconds > 3600 else f'{max(1, round(seconds / 60))} minutes'


def task_hashes(path: Path) -> dict[str, str]:
    """The task's files by content: its definition, its instruction, its environment and its tests."""
    files = [path / 'task.toml', path / 'instruction.md']
    for directory in ('environment', 'tests'):
        files.extend(entry for entry in (path / directory).rglob('*') if entry.is_file())
    return {str(entry.relative_to(path)): hashlib.sha256(entry.read_bytes()).hexdigest() for entry in sorted(files)}


def task_name(path: Path, raw: dict | None = None) -> str:
    raw = tomllib.loads((path / 'task.toml').read_text()) if raw is None else raw
    return raw.get('task', {}).get('name') or 'datacurve/' + raw.get('metadata', {}).get('task_id', path.name)


@dataclass(frozen=True)
class Task:
    name: str               # datacurve/termenv-preserve-ansi-resets
    path: Path
    base_commit: str
    image: str              # the task's prebuilt image, with the repository at /app
    repository: str
    budget: int             # the agent's seconds
    cpus: int               # one agent's CPUs and memory
    memory_mb: int
    environment: dict       # what the task sets in the agent's environment

    @property
    def id(self) -> str:
        """The name without its organization: termenv-preserve-ansi-resets."""
        return self.name.split('/')[-1]

    @property
    def instruction(self) -> str:
        return strip_canary((self.path / 'instruction.md').read_text())

    @classmethod
    def load(cls, path: Path) -> 'Task':
        path = Path(path).resolve()
        if not (path / 'task.toml').is_file():
            raise TaskError(f'{path} has no task.toml')
        raw = tomllib.loads((path / 'task.toml').read_text())
        metadata, environment, agent = raw.get('metadata', {}), raw.get('environment', {}), raw.get('agent', {})
        name = task_name(path, raw)
        base, image = metadata.get('base_commit_hash', ''), environment.get('docker_image', '')
        if not NAME.fullmatch(name):
            raise TaskError(f'{path}: {name!r} is no task name')
        if not re.fullmatch(r'[0-9a-f]{40,64}', base) or not image:
            raise TaskError(f'{name}: a base commit (its full hash) and a prebuilt docker_image are expected')
        network = agent.get('network_mode', environment.get('network_mode'))
        if network != 'no-network' and not (network is None and environment.get('allow_internet') is False):
            raise TaskError(f'{name}: this runner runs offline tasks only')
        if raw.get('verifier', {}).get('environment_mode') != 'separate':
            raise TaskError(f'{name}: DeepSWE v1.1\'s separate verifier is expected')
        for required in ('instruction.md', 'tests/test.sh'):
            if not (path / required).is_file():
                raise TaskError(f'{name}: {required} is missing')
        budget = int(agent.get('timeout_sec', 0))
        cpus, memory = environment.get('cpus', 0), environment.get('memory_mb', 0)
        if budget <= 60 or not cpus or not memory:
            raise TaskError(f'{name}: the task\'s time, CPUs and memory must be set')
        if (environment.get('workdir') or '/app') != '/app':
            raise TaskError(f'{name}: the repository is expected at /app')
        variables = environment.get('env') or {}
        if not all(isinstance(key, str) and isinstance(value, (str, int, float)) for key, value in variables.items()):
            raise TaskError(f'{name}: [environment.env] is not a table of text')
        return cls(name, path, base, image, metadata.get('repository_url', ''), budget, int(cpus), int(memory),
                   {key: str(value) for key, value in variables.items()})


def find_tasks(directory: Path) -> dict[str, Path]:
    """The task directories under `directory` (itself one, or a directory of them), by task name."""
    directory = Path(directory)
    candidates = [directory] if (directory / 'task.toml').is_file() else sorted(
        {entry.parent for entry in directory.rglob('task.toml')})
    found: dict[str, Path] = {}
    for path in candidates:
        try:
            name = task_name(path)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if name in found:
            raise TaskError(f'{name} is in {found[name]} and in {path}')
        found[name] = path
    return found


def find_task(directory: Path, name: str) -> Task:
    """The task `name` (with or without its organization) under `directory`."""
    found = find_tasks(directory)
    matches = [task for task in found if task == name or task.split('/')[-1] == name]
    if not matches:
        raise TaskError(f'{directory} has no task {name}' + (f' (it has {", ".join(sorted(found))})' if found else ''))
    if len(matches) > 1:
        raise TaskError(f'{name} names {", ".join(matches)}: give the full name')
    return Task.load(found[matches[0]])
