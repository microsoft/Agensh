"""In-memory stand-ins for the team's infrastructure, to run skills in tests without Docker.

`FakeHost` records what skills do (messages, board notes, interrupts, published artifacts) and lets
a test set the clock, queue events and script the environments and agents a skill opens.

It refuses what the Docker host refuses where that costs nothing to check (a network other than `none`
or `model`, an agent in an environment that cannot run one, a note type the board does not take), and
copies files as it does (links stay links; `put` adds to what a directory holds). It is not the real
host in what needs the stack:

- Commands do not run: a test scripts their results (`env_handlers`), and `pipe` hands the script its
  input as text. An environment needs no image, and `host.agentic_env`/`host.shell_env` do not exist,
  so a pack's recipe gives the test host a plain `EnvSpec` (the packs in `tasks/` show how).
- Calls to the services do not fail: a message, note or chat post is recorded and taken; the Gitea and
  Mattermost APIs answer 404 unless a test gives a handler; `post_chat` answers False only without a
  channel. On the Docker host each of them raises `SkillError` when the service does not take it.
- Nothing is limited or timed: no size cap on `take`, no time limit on a copy, no long note cut down to
  the board's length, no checking of a worker's account beyond `terminate_worker`.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any, Callable

from .host import OUTPUT, Artifact, Conversation, Env, EnvSpec, Host, Reply, SkillError

# The note types the board takes (core/board-service/shared_lessons.py, VALID_TYPES).
BOARD_TYPES = ('FACT', 'OBSERVED', 'FAIL', 'CLAIM', 'PATCH_SUMMARY', 'SUGGESTION', 'ONBOARD', 'RETIRE')


class FakeEnv(Env):
    """In-memory / temp-dir fake environment for deterministic unit tests."""

    def __init__(self, host: 'FakeHost', spec: EnvSpec, handler: Callable | None = None):
        self.host = host
        self.spec = spec
        self.name = spec.name
        self.handler = handler
        self.closed = False
        self.root = Path(tempfile.mkdtemp(prefix=f'skill-env-{spec.name}-', dir=host.root))
        self.commands: list[dict[str, Any]] = []
        self.puts: list[tuple[str, Any]] = []
        if spec.setup is not None:
            spec.setup(self)

    def _local(self, path: str) -> Path:
        clean = str(path).lstrip('/')
        return self.root / clean

    def run(self, command: str, timeout: float = 600, user: str = 'agent', input: str | None = None) -> dict[str, Any]:
        if self.closed:
            raise SkillError(f'environment {self.name} is closed')
        record = dict(command=command, timeout=timeout, user=user, input=input)
        self.commands.append(record)
        self.host.commands.append((self.name, command))
        if self.handler is not None:
            result = self.handler(self, command, timeout=timeout, user=user, input=input)
            if isinstance(result, dict):
                return dict(code=result.get('code', 0), out=result.get('out', ''),
                            timed_out=result.get('timed_out', False), seconds=result.get('seconds', 0.0))
        return dict(code=0, out='', timed_out=False, seconds=0.0)

    def put(self, source: Artifact | str | bytes, path: str) -> None:
        if self.closed:
            raise SkillError(f'environment {self.name} is closed')
        self.puts.append((path, source))
        target = self._local(path)
        if isinstance(source, Artifact):
            # As a real environment's copy (tar into the directory): links stay links, and what the
            # directory already holds stays unless the artifact has a file of the same name.
            shutil.copytree(source.path, target, symlinks=True, dirs_exist_ok=True)
        elif isinstance(source, bytes):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(source), encoding='utf-8')

    def take(self, path: str) -> Artifact:
        if self.closed:
            raise SkillError(f'environment {self.name} is closed')
        source = self._local(path)
        if not source.exists():
            raise SkillError(f'{path} does not exist in environment {self.name}')
        artifact = self.host.new_artifact(Path(path).name or self.name)
        if source.is_dir():
            shutil.copytree(source, artifact.path, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(source, artifact.path / source.name)
        return artifact

    def read(self, path: str, limit: int = 1_000_000) -> str:
        if self.closed:
            raise SkillError(f'environment {self.name} is closed')
        source = self._local(path)
        if not source.is_file():
            raise SkillError(f'{path} is not a readable file in environment {self.name}')
        return source.read_bytes()[:limit].decode('utf-8', 'replace')

    def pipe(self, data: bytes, script: str, *args: str) -> None:
        self.run(script, user='root', input=data.decode('utf-8', 'replace'))

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.host.closed_envs.append(self.name)


class FakeConversation(Conversation):
    """Fake agent conversation driven by a test callback."""

    def __init__(
        self,
        host: 'FakeHost',
        env: FakeEnv,
        owned: bool,
        agent_fn: Callable | None,
        inputs: dict[str, Artifact],
        seed: Artifact | None,
        label: str,
    ):
        self.host = host
        self.env = env
        self.owned = owned
        self.agent_fn = agent_fn
        self.inputs = inputs
        self.seed = seed
        self.label = label
        self.closed = False
        out_dir = env._local(OUTPUT)
        out_dir.mkdir(parents=True, exist_ok=True)
        if seed is not None:
            shutil.copytree(seed.path, out_dir, symlinks=True, dirs_exist_ok=True)
        for path, art in inputs.items():
            env.put(art, path)

    def ask(self, prompt: str, timeout: float) -> Reply:
        self.host.agent_prompts.append(dict(label=self.label, env=self.env.name, prompt=prompt, timeout=timeout,
                                            inputs=list(self.inputs.keys())))
        if self.agent_fn is None:
            return Reply('ok', ok=True, stop='end_turn')
        out_dir = self.env._local(OUTPUT)
        result = self.agent_fn(self.label, prompt, out_dir=out_dir, env=self.env, timeout=timeout,
                               inputs=self.inputs)
        if isinstance(result, Reply):
            return result
        if isinstance(result, tuple):
            text, ok = result
            return Reply(str(text), ok=bool(ok), error=None if ok else 'failed', stop='end_turn' if ok else 'error')
        return Reply(str(result or ''), ok=True, stop='end_turn')

    def collect(self) -> Artifact | None:
        out_dir = self.env._local(OUTPUT)
        if not out_dir.exists() or not any(out_dir.iterdir()):
            return None
        return self.env.take(OUTPUT)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            if self.owned:
                self.env.close()


class FakeHost(Host):
    """Deterministic in-memory host for testing skills, hooks, prompts, and workflows."""

    def __init__(
        self,
        *,
        workers: list[str] | None = None,
        seconds: float = 3600.0,
        board: str = 'team-top',
        channel: str | None = 'team-task',
        root: Path | None = None,
        env_handlers: dict[str, Callable] | None = None,
        agent_fn: Callable | None = None,
    ):
        self._temp = None
        if root is None:
            self._temp = tempfile.TemporaryDirectory(prefix='skills-fake-host-')
            self.root = Path(self._temp.name)
        else:
            self.root = Path(root)
            self.root.mkdir(parents=True, exist_ok=True)
        self.directory = self.root / 'skills'
        self.directory.mkdir(parents=True, exist_ok=True)
        self.workers_list = list(workers if workers is not None else ['team-worker1', 'team-worker2'])
        self.seconds = float(seconds)
        self.board_id = board
        self.channel = channel
        self.watched: set[str] = set()
        self.clock = 0.0
        self.events_queue: deque[dict[str, Any]] = deque()
        self.activities: dict[str, float | None] = {}
        self.queues: dict[str, int] = {}
        self.newest_notes: dict[str, int] = {}
        self.git_head = 'a' * 40
        self.env_handlers = dict(env_handlers or {})
        self.agent_fn = agent_fn
        self.interrupt_result = True
        self.gitea_handler: Callable | None = None
        self.mattermost_handler: Callable | None = None
        self.usage_snapshot: dict[str, Any] | None = None
        self.board_entries_list: list[dict[str, Any]] = []

        # Recorded side effects
        self.dms: list[dict[str, Any]] = []
        self.chats: list[str] = []
        self.board_posts: list[dict[str, Any]] = []
        self.interrupts: list[str] = []
        self.reopened_calls: list[list[str]] = []
        self.terminated: list[dict[str, Any]] = []
        # The account each slot has: its first is the slot's own name (as the identity service gives it).
        self.accounts: dict[str, str] = {}
        self.closed_workers: list[str] = []
        self.retired_workers: set[str] = set()
        self.gitea_calls: list[dict[str, Any]] = []
        self.mattermost_calls: list[dict[str, Any]] = []
        self.stop_requests: list[dict[str, Any]] = []
        self.published: dict[str, Artifact] = {}
        self.opened_envs: list[str] = []
        self.closed_envs: list[str] = []
        self.commands: list[tuple[str, str]] = []
        self.agent_prompts: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._artifact_seq = 0
        self._note_seq = 0

    def now(self) -> float:
        return self.clock

    def slots(self) -> list[str]:
        return list(self.workers_list)

    def push_event(self, event: str, **fields: Any) -> None:
        record = dict(event=event, at=self.clock, at_ms=int(self.clock * 1000), **fields)
        self.events_queue.append(record)

    def poll_events(self) -> list[dict[str, Any]]:
        out = []
        while self.events_queue:
            out.append(self.events_queue.popleft())
        return out

    def activity(self, agent: str) -> float | None:
        return self.activities.get(agent)

    def queue_depth(self, agent: str) -> int:
        return int(self.queues.get(agent, 0))

    def is_retired(self, agent: str) -> bool:
        return agent in self.retired_workers or agent in self.closed_workers

    def post_chat(self, text: str) -> bool:
        if not self.channel:
            return False
        with self._lock:
            self.chats.append(text)
        return True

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
        if not pinned and (str(kind).strip().upper() not in BOARD_TYPES or not str(headline).strip()):
            raise SkillError(f'the board did not take the note (type {kind!r}, headline {headline!r})')
        with self._lock:
            self._note_seq += 1
            label = f'G{self._note_seq}'
            self.board_posts.append(dict(
                label=label, text=text, headline=headline, pinned=pinned, title=title, kind=kind,
                skill=skill, at=self.clock,
            ))
            return label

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
        with self._lock:
            for slot, account in recipients:
                self.dms.append(dict(
                    agent=slot, account=account, text=text, event_id=event_id,
                    kind=kind, prompt=prompt, skill=skill, at=self.clock,
                ))

    def newest_note(self, agent: str) -> int:
        return int(self.newest_notes.get(agent, 0))

    def interrupt(self, agent: str) -> bool:
        with self._lock:
            self.interrupts.append(agent)
        return bool(self.interrupt_result)

    def reopen_workers(self) -> list[str]:
        with self._lock:
            reopened = list(self.closed_workers)
            self.closed_workers.clear()
            for slot in reopened:
                self.retired_workers.discard(slot)
            self.reopened_calls.append(reopened)
        return reopened

    def terminate_worker(self, agent: str, account: str, note: str) -> bool:
        with self._lock:
            if agent in self.retired_workers or agent in self.closed_workers or self.accounts.get(agent, agent) != account:
                return False
            # Retired for good: reopen_workers refills only the slots quick retirement closed.
            self.retired_workers.add(agent)
            self.terminated.append(dict(agent=agent, account=account, note=note, at=self.clock))
        return True

    def head(self) -> str:
        return self.git_head

    def gitea(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        with self._lock:
            self.gitea_calls.append(dict(method=method.upper(), path=path, body=body, at=self.clock))
        if self.gitea_handler is not None:
            return self.gitea_handler(method.upper(), path, body)
        return 404, None

    def mattermost(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        with self._lock:
            self.mattermost_calls.append(dict(method=method.upper(), path=path, body=body, at=self.clock))
        if self.mattermost_handler is not None:
            return self.mattermost_handler(method.upper(), path, body)
        return 404, None

    def usage(self) -> dict[str, Any] | None:
        return self.usage_snapshot

    def read_board_entries(self, *, after: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        items = list(self.board_entries_list)
        if after:
            return [e for e in items if int(e.get('id', 0)) > after][:limit or 500]
        return items if limit is None else items[-max(1, int(limit)):]

    def request_stop(self, mode: str = 'finalize', reason: str = '') -> dict[str, Any]:
        if mode not in ('finalize', 'pause'):
            raise SkillError(f'stop mode must be finalize or pause, got {mode!r}')
        record = dict(mode=mode, reason=str(reason), at=self.clock)
        with self._lock:
            self.stop_requests.append(record)
        return record

    def new_artifact(self, label: str = 'artifact') -> Artifact:
        with self._lock:
            self._artifact_seq += 1
            seq = self._artifact_seq
        clean = ''.join(c if c.isalnum() or c in '._-' else '_' for c in str(label))[:40] or 'artifact'
        path = self.root / 'artifacts' / f'{seq:05d}-{clean}'
        path.mkdir(parents=True, exist_ok=True)
        return Artifact(path, clean)

    def publish(self, artifact: Artifact, namespace: str, name: str) -> str:
        target = self.root / 'shared' / namespace / name
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(artifact.path, target, symlinks=True)
        published_path = f'/opt/skills/{namespace}/{name}'
        with self._lock:
            self.published[published_path] = Artifact(target, name)
        return published_path

    def open_env(self, spec: EnvSpec, label: str | None = None, record: Path | None = None) -> FakeEnv:
        if spec.network not in ('none', 'model'):
            raise SkillError(f'environment {spec.name}: network must be none or model, not {spec.network!r}')
        with self._lock:
            self.opened_envs.append(spec.name)
        handler = self.env_handlers.get(spec.name) or self.env_handlers.get('*')
        return FakeEnv(self, spec, handler=handler)

    def start_agent(
        self,
        env_or_spec: Env | EnvSpec,
        *,
        inputs: dict[str, Artifact] | None = None,
        seed: Artifact | None = None,
        label: str = 'agent',
        record: Path | None = None,
    ) -> FakeConversation:
        owned = isinstance(env_or_spec, EnvSpec)
        env = self.open_env(env_or_spec, label=label, record=record) if owned else env_or_spec
        assert isinstance(env, FakeEnv)
        if not env.spec.agent:
            if owned:
                env.close()
            raise SkillError(f'environment {env.name} cannot run an agent')
        return FakeConversation(self, env, owned, self.agent_fn, dict(inputs or {}), seed, label)

    def shutdown(self) -> None:
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None
