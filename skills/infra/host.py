"""Host interface, environment specifications and artifacts (skills/infra/testing.py has an in-memory host)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


INPUT = '/skills/in'
OUTPUT = '/skills/out'
AGENT_UID = 10000
ROOT = Path(__file__).resolve().parents[2]


class SkillError(Exception):
    """A configuration, prompt, or runtime error in the skills system."""


class HostFailure(SkillError):
    """A failure from the host infrastructure (Docker, relay, container startup)."""


class Cancelled(BaseException):
    """Raised when a running hook or agent is cancelled on shutdown."""


def split_names(text: str) -> list[str]:
    """Names written in one line, separated by spaces or commas."""
    return [item for item in text.replace(',', ' ').split() if item]


def parse_selection(raw: Any) -> list[str] | None:
    """A selection of skills written in one line: None when unset (the configuration's own selection
    applies), an empty list for `none`, `off` or `false`, otherwise the names."""
    text = '' if raw is None else str(raw).strip()
    if not text:
        return None
    if text.lower() in ('none', 'off', 'false'):
        return []
    return split_names(text)


@dataclass
class Artifact:
    """A directory of files stored by the host (e.g. a test suite, build, or log bundle)."""

    path: Path
    label: str = 'artifact'

    def __post_init__(self):
        self.path = Path(self.path)

    def files(self) -> list[str]:
        if not self.path.exists():
            return []
        return sorted(str(p.relative_to(self.path)) for p in self.path.rglob('*') if p.is_file())

    def read_text(self, relpath: str) -> str:
        return (self.path / relpath).read_text(encoding='utf-8', errors='replace')


@dataclass
class Reply:
    """Result of one round with an agent."""

    text: str
    ok: bool = True
    error: str | None = None
    stop: str | None = 'end_turn'


@dataclass
class AgentResult:
    """Result of a single-shot agent invocation."""

    text: str
    out: Artifact | None
    ok: bool = True
    error: str | None = None
    stop: str | None = 'end_turn'


@dataclass
class EnvSpec:
    """Specification for opening a container environment."""

    name: str
    image: str | None = None
    agent: bool = False
    network: str = 'none'
    workdir: str = '/workspace'
    user: str = f'{AGENT_UID}:{AGENT_UID}'
    cpus: float | None = 4
    memory: str | None = '8g'
    pids: int | None = 4096
    environment: dict[str, str] = field(default_factory=dict)
    mounts: list[tuple[str, str, str]] = field(default_factory=list)
    entrypoint: list[str] | None = None
    setup: Callable[[Any], None] | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunConfig:
    """Runtime settings for one team run (usually serialized as <data>/skills/run.json). A task's runner
    names the task, its organization, board and channel; `cgroup_parent` is the stack's slice (core/)."""

    task: str = 'task'
    project: str = 'agensh-test'
    data: Path = field(default_factory=lambda: Path('.'))
    directory: Path = field(default_factory=lambda: Path('.'))
    start_ms: int = 0
    seconds: float = 3600.0
    org: str = 'team'
    repository: str = 'main'
    board: str = 'team-top'
    channel: str | None = None
    workers: list[str] = field(default_factory=list)
    docker: list[str] = field(default_factory=lambda: ['docker'])
    prompts: list[str] = field(default_factory=list)
    config_file: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    enabled: list[str] | None = None
    disabled: list[str] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)
    agent: dict[str, Any] = field(default_factory=dict)
    cgroup_parent: str | None = None
    agent_slots: int = 8
    poll: float = 0.5
    watch: float = 5.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'RunConfig':
        if not isinstance(data, dict):
            raise SkillError('run configuration must be a JSON object')
        data_path = Path(data.get('data', '.'))
        directory = Path(data.get('directory') or (data_path / 'skills'))
        docker = data.get('docker', ['docker'])
        if isinstance(docker, str):
            docker = docker.split()
        prompts = data.get('prompts') or []
        if isinstance(prompts, str):
            prompts = [prompts]
        enabled = data.get('enabled')
        if isinstance(enabled, str):
            enabled = split_names(enabled)
        disabled = data.get('disabled', [])
        if isinstance(disabled, str):
            disabled = split_names(disabled)
        params = data.get('params') or {}
        if not isinstance(params, dict):
            raise SkillError('run configuration params must be an object')
        return cls(
            task=str(data.get('task', 'task')),
            project=str(data.get('project', 'agensh')),
            data=data_path,
            directory=directory,
            start_ms=int(data.get('start_ms', 0)),
            seconds=float(data.get('seconds', 3600.0)),
            org=str(data.get('org', 'team')),
            repository=str(data.get('repository', 'main')),
            board=str(data.get('board', 'team-top')),
            channel=data.get('channel') or None,
            workers=list(data.get('workers') or []),
            docker=list(docker),
            prompts=list(prompts),
            config_file=data.get('config_file') or None,
            params=dict(params),
            enabled=list(enabled) if enabled is not None else None,
            disabled=list(disabled),
            options=dict(data.get('options') or {}),
            agent=dict(data.get('agent') or {}),
            cgroup_parent=data.get('cgroup_parent') or None,
            agent_slots=int(data.get('agent_slots', 8)),
            poll=float(data.get('poll', 0.5)),
            watch=float(data.get('watch', 5.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return dict(
            task=self.task,
            project=self.project,
            data=str(self.data),
            directory=str(self.directory),
            start_ms=self.start_ms,
            seconds=self.seconds,
            org=self.org,
            repository=self.repository,
            board=self.board,
            channel=self.channel,
            workers=list(self.workers),
            docker=list(self.docker),
            prompts=list(self.prompts),
            config_file=self.config_file,
            params=dict(self.params),
            enabled=list(self.enabled) if self.enabled is not None else None,
            disabled=list(self.disabled),
            options=dict(self.options),
            agent=dict(self.agent),
            cgroup_parent=self.cgroup_parent,
            agent_slots=self.agent_slots,
            poll=self.poll,
            watch=self.watch,
        )


class Env:
    """Abstract container environment."""

    name: str
    closed: bool = False

    def run(self, command: str, timeout: float = 600, user: str = 'agent', input: str | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def put(self, source: Artifact | str | bytes, path: str) -> None:
        raise NotImplementedError

    def take(self, path: str) -> Artifact:
        raise NotImplementedError

    def read(self, path: str, limit: int = 1_000_000) -> str:
        raise NotImplementedError

    def pipe(self, data: bytes, script: str, *args: str) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> 'Env':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class Conversation:
    """Abstract running agent conversation."""

    def ask(self, prompt: str, timeout: float) -> Reply:
        raise NotImplementedError

    def collect(self) -> Artifact | None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class Host:
    """Interface between the skills runtime and the team infrastructure."""

    watched: set[str]
    seconds: float
    board_id: str

    def now(self) -> float:
        raise NotImplementedError

    def slots(self) -> list[str]:
        raise NotImplementedError

    def poll_events(self) -> list[dict[str, Any]]:
        return []

    def activity(self, agent: str) -> float | None:
        return None

    def queue_depth(self, agent: str) -> int:
        return 0

    def is_retired(self, agent: str) -> bool:
        return False

    def post_chat(self, text: str) -> bool:
        raise NotImplementedError

    def post_board(
        self,
        text: str,
        headline: str,
        *,
        pinned: bool = False,
        title: str | None = None,
        kind: str = 'FACT',
        skill: str | None = None,
    ) -> str | None:
        raise NotImplementedError

    def send_dm(
        self,
        recipients: list[tuple[str, str]],
        text: str,
        event_id: str,
        *,
        kind: str = 'skill',
        prompt: bool = False,
        skill: str | None = None,
    ) -> None:
        raise NotImplementedError

    def newest_note(self, agent: str) -> int:
        return 0

    def interrupt(self, agent: str) -> bool:
        return False

    def reopen_workers(self) -> list[str]:
        return []

    def terminate_worker(self, agent: str, account: str, note: str) -> bool:
        """End the session of the worker in slot `agent` now, recording `note` as its RETIRE on the board, and
        retire its account `account` without a replacement: the slot stays closed, and nothing reopens it.
        False when the slot no longer has that account."""
        raise NotImplementedError

    def head(self) -> str:
        return '0' * 40

    def gitea(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        raise NotImplementedError

    def mattermost(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        raise NotImplementedError

    def usage(self) -> dict[str, Any] | None:
        return None

    def read_board_entries(self, *, after: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        return []

    def request_stop(self, mode: str = 'finalize', reason: str = '') -> dict[str, Any]:
        raise NotImplementedError

    def new_artifact(self, label: str = 'artifact') -> Artifact:
        raise NotImplementedError

    def publish(self, artifact: Artifact, namespace: str, name: str) -> str:
        raise NotImplementedError

    def open_env(self, spec: EnvSpec, label: str | None = None, record: Path | None = None) -> Env:
        raise NotImplementedError

    def start_agent(
        self,
        env_or_spec: Env | EnvSpec,
        *,
        inputs: dict[str, Artifact] | None = None,
        seed: Artifact | None = None,
        label: str = 'agent',
        record: Path | None = None,
    ) -> Conversation:
        raise NotImplementedError

    def shutdown(self) -> None:
        pass
