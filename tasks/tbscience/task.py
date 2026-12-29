"""A Terminal-Bench or Terminal-Bench-Science task as its Harbor package defines it.

    <task>/task.toml          its name, the agent's budget, resources and network, and its graded outputs (`artifacts`)
    <task>/instruction.md     what is asked: the team's request
    <task>/environment/       the image an agent works in: its working directory is the task's workspace
    <task>/tests/             the verifier: an image of its own, which grades the outputs offline; never given to a team
    <task>/solution/          the reference solution: never read here, never given to a team

The team's repository is the workspace. A graded output outside it has its place in the repository under `_outside/`,
by its own path. The whole workspace can be the output (its place is `.`), also where the task takes the difference
from its first commit: the workspace is then that Git repository. What a task's service has recorded (`records`) is
graded as the service has it, and is not in the repository.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import tomllib

from tasks.deepswe.task import NAME, TaskError, strip_canary, task_hashes

# Docker may give a build step 1,024 open files, and Mathlib's cache, which the Lean tasks' images unpack, needs more.
BUILD_ULIMIT = 'nofile=524288:524288'
OUTSIDE = '_outside'
# Harbor's convention directory: a task names it only to change what is collected from it.
CONVENTION = '/logs/artifacts'
# The command of a [[verifier.collect]] that writes a workspace's changes into a file: the workspace, and the file.
PATCH = re.compile(r'\bcd (/\S+) && git add -A\b.*\bgit diff\b.*\bmv \S+ (/\S+)', re.S)


def budget_text(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    return f'{hours} hour{"" if hours == 1 else "s"}' if not rest and hours else f'{max(1, round(seconds / 60))} minutes'


def dockerfile_workdir(dockerfile: Path) -> str | None:
    """The working directory that the last stage of a Dockerfile ends in."""
    workdir = None
    for line in re.sub(r'\\\r?\n', ' ', dockerfile.read_text()).splitlines():
        words = line.split(None, 1)         # (in capitals: a here-document may have Python's `from`)
        if len(words) == 2 and words[0] == 'FROM':
            workdir = None
        elif len(words) == 2 and words[0] == 'WORKDIR':
            workdir = str(PurePosixPath(workdir or '/') / shlex.split(words[1])[0])
    return workdir


def network_mode(table: dict) -> str | None:
    """The network that a table of a task.toml names; `allow_internet = false` is how it was said before."""
    return table.get('network_mode') or ('no-network' if table.get('allow_internet') is False else None)


@dataclass(frozen=True)
class Task:
    name: str               # terminal-bench-science/tess-transit-vetting
    path: Path
    workspace: str          # the task's working directory
    outputs: tuple          # of each graded output: its path, and its place in the repository
    records: tuple          # of each graded record of a service: the service, and the record's path in it
    hooks: tuple            # the commands that leave what is graded, of `main` and of the services: service, command, seconds
    tool_servers: tuple     # the MCP servers the task gives its agent
    prebuilt: dict          # the `environment` and `verifier` images the task names, if it does
    budget: int             # the agent's seconds
    cpus: int               # one agent's CPUs and memory
    memory_mb: int
    internet: bool
    verifier_internet: bool
    environment: dict       # what the task sets in the agent's environment
    patches: dict           # of each graded file that has a workspace's changes: its path, and the workspace

    @property
    def id(self) -> str:
        return self.name.split('/')[-1]

    @property
    def instruction(self) -> str:
        return strip_canary((self.path / 'instruction.md').read_text())

    def image_name(self, kind: str) -> str:
        """The task's `environment` or `verifier` image: the one it names, or one built here, named by what it is built from."""
        if self.prebuilt.get(kind):
            return self.prebuilt[kind]
        folder = dict(environment='environment', verifier='tests')[kind]
        source = {name: value for name, value in task_hashes(self.path).items() if name.startswith(folder + '/')}
        tag = hashlib.sha256(json.dumps(source | dict(ulimit=BUILD_ULIMIT), sort_keys=True, separators=(',', ':')).encode())
        return f'agensh-tbscience-{kind}:{self.id}-{tag.hexdigest()[:20]}'

    @property
    def image(self) -> str:
        return self.image_name('environment')

    @property
    def has_program(self) -> bool:
        """Whether the environment starts a program of the task's beside its agent."""
        return bool(re.search(r'^ENTRYPOINT\s+(?!\[\s*\])\S', (self.path / 'environment/Dockerfile').read_text(), re.M))

    @property
    def compose(self) -> Path | None:
        """The services beside the environment, when the task has some."""
        file = self.path / 'environment/docker-compose.yaml'
        return file if file.is_file() else None

    @classmethod
    def load(cls, path: Path) -> 'Task':
        path = Path(path).resolve()
        if not (path / 'task.toml').is_file():
            raise TaskError(f'{path} has no task.toml')
        raw = tomllib.loads((path / 'task.toml').read_text())
        environment, agent, verifier = raw.get('environment', {}), raw.get('agent', {}), raw.get('verifier', {})
        name = raw.get('task', {}).get('name') or ''
        if not NAME.fullmatch(name):
            raise TaskError(f'{path}: {name!r} is no task name')
        for required in ('instruction.md', 'environment/Dockerfile', 'tests/Dockerfile'):
            if not (path / required).is_file():
                raise TaskError(f'{name}: {required} is missing')
        if verifier.get('environment_mode') != 'separate' or environment.get('gpus'):
            raise TaskError(f'{name}: this runner takes tasks with a separate verifier and without GPUs')
        network = agent.get('network_mode', network_mode(environment) or 'public')
        if network not in ('public', 'no-network'):
            raise TaskError(f'{name}: unknown network mode {network!r}')
        budget, cpus, memory = int(agent.get('timeout_sec', 0)), environment.get('cpus', 0), environment.get('memory_mb', 0)
        if budget <= 60 or not cpus or not memory:
            raise TaskError(f'{name}: the task\'s time, CPUs and memory must be set')
        # A task may have its workspace's difference from the first commit taken before it is graded.
        patched = {found[2]: found[1] for hook in verifier.get('collect', []) if (found := PATCH.search(hook['command']))}
        workspace = next(iter(patched.values()), None) or environment.get('workdir') \
            or dockerfile_workdir(path / 'environment/Dockerfile')
        if not workspace or not workspace.startswith('/') or PurePosixPath(workspace) == PurePosixPath('/'):
            raise TaskError(f'{name}: the environment has no working directory of its own')
        outputs, records = [], []
        for item in raw.get('artifacts', []):
            item = dict(source=item) if isinstance(item, str) else item
            source = PurePosixPath(item['source'])
            if '*' in (item.get('exclude') or []) or str(source) == CONVENTION:
                continue                            # an entry that collects nothing
            if not source.is_absolute() or '..' in source.parts or re.search(r'[\s*?\[\]|]', str(source)):
                raise TaskError(f'{name}: the graded output {item} is not one this runner can take')
            if item.get('service') not in (None, 'main'):
                records.append((item['service'], str(source)))
                continue
            source = PurePosixPath(patched.get(str(source), source))
            inside = source.is_relative_to(workspace)
            outputs.append((str(source), str(source.relative_to(workspace) if inside else OUTSIDE / source.relative_to('/'))))
        hooks = tuple((hook.get('service') or 'main', hook['command'], float(hook.get('timeout_sec') or 60))
                      for hook in verifier.get('collect', []) if not PATCH.search(hook['command']))
        if not outputs and not records:
            raise TaskError(f'{name}: nothing of it is graded')
        # (services.py runs them; grading.py puts all records into one container.)
        if any(hook[0] == 'main' for hook in hooks) and not (path / 'environment/docker-compose.yaml').is_file():
            raise TaskError(f'{name}: this runner runs a command in the agent\'s container only for a task with services')
        if any(PurePosixPath(one[1]).is_relative_to(other[1]) for one in records for other in records if one is not other):
            raise TaskError(f'{name}: two of its services have what is graded at one path')
        prebuilt = dict(environment=environment.get('docker_image'), verifier=verifier.get('environment', {}).get('docker_image'))
        return cls(name, path, str(PurePosixPath(workspace)), tuple(outputs), tuple(records), hooks,
                   tuple(environment.get('mcp_servers') or ()), prebuilt, budget, int(cpus),
                   int(memory), network == 'public',
                   (network_mode(verifier.get('environment', {})) or network_mode(verifier)) != 'no-network',
                   {str(key): str(value) for key, value in (environment.get('env') or {}).items()}, patched)
