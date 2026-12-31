"""Host interface, environment specifications and artifacts (skills/infra/native_host.py is the host of a
team on this system)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


# An agent's directories inside its environment: what a skill gives it to read, and what it leaves behind.
INPUT = 'in'
OUTPUT = 'out'
ROOT = Path(__file__).resolve().parents[2]


class SkillError(Exception):
    """A configuration, prompt, or runtime error in the skills system."""


class HostFailure(SkillError):
    """A failure of what the skills run on (a service that does not answer, an agent that does not start)."""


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
    """A directory of files stored by the host (e.g. a report, a build, or a log bundle)."""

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
    """What a skill opens an environment with. An environment is a directory of its own on this system, where
    the skill's commands run; with `agent`, a session of the run's harness can work there."""

    name: str
    agent: bool = False
    environment: dict[str, str] = field(default_factory=dict)
    setup: Callable[[Any], None] | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunConfig:
    """Runtime settings for one team run (the launcher writes them as <data>/skills/run.json): the task, its
    Gitea organization and repository, its board and channel, its workers and where its services answer."""

    task: str = 'task'
    data: Path = field(default_factory=lambda: Path('.'))
    directory: Path = field(default_factory=lambda: Path('.'))
    start_ms: int = 0
    # The run's time limit; None for a run that lasts until its workers have finished.
    seconds: float | None = None
    org: str = 'team'
    repository: str = 'main'
    # The commit the task started from in it; None for a task that started from no repository.
    base: str | None = None
    board: str = 'team-top'
    channel: str | None = None
    workers: list[str] = field(default_factory=list)
    # The harness the workers run (claude, codex, copilot or pi): a skill's own agents run it too.
    harness: str | None = None
    # Where each worker's bridge keeps its records (<acp>/<worker>/), and the file that says where the run's
    # services answer and with which credentials (the launcher writes it, for this user only).
    acp: Path | None = None
    services: Path | None = None
    # The checkout every worker's own began as a copy of (`agensh start --workspace-from`), when the run has one.
    workspace_from: Path | None = None
    prompts: list[str] = field(default_factory=list)
    config_file: str | None = None
    # The task's id where its pack has settings for that task alone (config.for_task).
    task_id: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    enabled: list[str] | None = None
    disabled: list[str] = field(default_factory=list)
    agent_slots: int = 8
    poll: float = 0.5
    watch: float = 5.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'RunConfig':
        if not isinstance(data, dict):
            raise SkillError('run configuration must be a JSON object')
        data_path = Path(data.get('data', '.'))
        directory = Path(data.get('directory') or (data_path / 'skills'))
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
        seconds = data.get('seconds')
        return cls(
            task=str(data.get('task', 'task')),
            data=data_path,
            directory=directory,
            start_ms=int(data.get('start_ms', 0)),
            seconds=None if seconds is None else float(seconds),
            org=str(data.get('org', 'team')),
            repository=str(data.get('repository', 'main')),
            base=data.get('base') or None,
            board=str(data.get('board', 'team-top')),
            channel=data.get('channel') or None,
            workers=list(data.get('workers') or []),
            harness=data.get('harness') or None,
            acp=Path(data['acp']) if data.get('acp') else None,
            services=Path(data['services']) if data.get('services') else None,
            workspace_from=Path(data['workspace_from']) if data.get('workspace_from') else None,
            prompts=list(prompts),
            config_file=data.get('config_file') or None,
            task_id=data.get('task_id') or None,
            params=dict(params),
            enabled=list(enabled) if enabled is not None else None,
            disabled=list(disabled),
            agent_slots=int(data.get('agent_slots', 8)),
            poll=float(data.get('poll', 0.5)),
            watch=float(data.get('watch', 5.0)),
        )


class Env:
    """An environment a skill opened: a directory of its own. Paths are relative to it."""

    name: str
    root: Path
    closed: bool = False

    def run(self, command: str, timeout: float = 600, input: str | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def put(self, source: Artifact | str | bytes, path: str) -> None:
        raise NotImplementedError

    def take(self, path: str) -> Artifact:
        raise NotImplementedError

    def read(self, path: str, limit: int = 1_000_000) -> str:
        raise NotImplementedError

    def checkout(self, commit: str, path: str = 'repository') -> Path:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> 'Env':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class Conversation:
    """A running agent conversation. `paths` are the agent's directories: `out`, and one for each input."""

    paths: dict[str, str]

    def ask(self, prompt: str, timeout: float | Callable[[], float]) -> Reply:
        raise NotImplementedError

    def collect(self) -> Artifact | None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class Host:
    """Interface between the skills runtime and the team infrastructure."""

    watched: set[str]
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

    def tell(self, text: str) -> None:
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

    def terminate_worker(self, agent: str, account: str, note: str) -> bool:
        """End the session of the worker in slot `agent` now, recording `note` as its RETIRE on the board, and
        retire its account `account` without a replacement: the slot stays closed, and nothing reopens it.
        False when the slot no longer has that account."""
        raise NotImplementedError

    def reopen_workers(self) -> list[str]:
        """Bring back the workers that left with nothing to do: as many new ones, whose names are returned."""
        raise NotImplementedError

    def add_worker(self, kickoff: str, limit: int, once: str) -> str:
        """Add a worker, whose kickoff ends with `kickoff`, to a team that has fewer than `limit`, one for each `once`;
        returns its name."""
        raise NotImplementedError

    def answer_finished(self, number: int, hook: str, more: bool) -> None:
        """A hook of `team.finished` has run: whether it gave the team more to do."""

    def head(self) -> str:
        return '0' * 40

    def gitea(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        raise NotImplementedError

    def mattermost(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        raise NotImplementedError

    def usage(self) -> dict[str, Any] | None:
        return None

    def read_board_entries(self, *, after: int | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        return []

    def request_stop(self, mode: str = 'finalize', reason: str = '', finished: bool = False) -> dict[str, Any]:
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
