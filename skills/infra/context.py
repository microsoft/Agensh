"""Execution context passed to every hook in a SkillConfig."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import threading
import uuid
from typing import Any, Callable, Iterable

from .host import (
    AgentResult,
    Artifact,
    Cancelled,
    Conversation,
    Env,
    EnvSpec,
    Host,
    Reply,
    SkillError,
)

# How long hooks that run at the same moment share a listing of the open pull requests.
OPEN_PULLS_SECONDS = 5.0


class AgentHandle:
    """Live view of one worker slot in the team."""

    def __init__(self, runtime: Any, name: str):
        self._runtime = runtime
        self.name = name

    @property
    def account(self) -> str:
        return self._runtime.worker_account(self.name)

    def account_at(self, at: float) -> str:
        """The account the slot had at `at` (seconds on the run's clock), as its sessions began."""
        return self._runtime.worker_account_at(self.name, at)

    @property
    def session(self) -> str | None:
        return self._runtime.worker_session(self.name)

    @property
    def in_turn(self) -> bool:
        return self._runtime.worker_in_turn(self.name)

    @property
    def retired(self) -> bool:
        return self._runtime.worker_retired(self.name)

    @property
    def idle(self) -> float:
        return self._runtime.worker_idle(self.name)

    @property
    def pending(self) -> int:
        return self._runtime.host.queue_depth(self.name)

    def __repr__(self) -> str:
        return f'AgentHandle({self.name!r}, account={self.account!r}, in_turn={self.in_turn})'


class AgentSession:
    """Multi-round conversation with a spawned skill agent."""

    def __init__(self, ctx: 'SkillContext', conv: Conversation, release: Callable[[], None]):
        self._ctx = ctx
        self._conv = conv
        self._release = release
        self._closed = False
        self._out: Artifact | None = None

    @property
    def paths(self) -> dict[str, str]:
        """The agent's directories: `out`, where it leaves what the skill collects, and one for each input."""
        return dict(self._conv.paths)

    def ask(self, prompt: str, timeout: float | Callable[[], float] = 600) -> Reply:
        """One round. A `timeout` given as a function says how many seconds are left whenever it is asked: they may
        become fewer while the agent is at work."""
        if self._closed:
            raise SkillError('agent session is closed')
        self._ctx.check_cancelled()
        return self._conv.ask(prompt, timeout if callable(timeout) else float(timeout))

    def collect(self) -> Artifact | None:
        if self._closed:
            return self._out
        self._out = self._conv.collect()
        return self._out

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._conv.close()
        finally:
            self._release()

    def __enter__(self) -> 'AgentSession':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


class SkillContext:
    """Context object given to every hook invocation."""

    def __init__(
        self,
        runtime: Any,
        *,
        hook_name: str,
        group: str | None = None,
        event: dict[str, Any] | None = None,
        run_id: str | None = None,
    ):
        self._runtime = runtime
        self.hook_name = hook_name
        self.group = group or hook_name
        self.event: dict[str, Any] = dict(event or {})
        self.run_id = run_id or f'{hook_name}-{uuid.uuid4().hex[:8]}'
        self._executors: list[ThreadPoolExecutor] = []
        self._lock = threading.Lock()
        self._seq = 0

    # ---- clock & metadata
    @property
    def now(self) -> float:
        return self._runtime.now()

    @property
    def start(self) -> float:
        return 0.0

    @property
    def end(self) -> float:
        return self._runtime.end

    @property
    def remaining(self) -> float:
        return max(0.0, self.end - self.now)

    @property
    def config(self):
        return self._runtime.config

    @property
    def run_config(self):
        return self._runtime.run_config

    @property
    def params(self) -> dict[str, Any]:
        return self._runtime.config.params

    @property
    def state(self) -> dict[str, Any]:
        return self._runtime.state

    @property
    def request(self) -> str:
        """What the user asked the team for, with what they told it since (`agensh tell`)."""
        path = Path(self._runtime.run_config.data) / 'control/task_brief.md'
        try:
            return path.read_text(encoding='utf-8').strip()
        except OSError as error:
            raise SkillError(f"the run's request cannot be read: {error}") from None

    @property
    def board_id(self) -> str:
        return self._runtime.host.board_id

    @property
    def host(self) -> Host:
        return self._runtime.host

    @property
    def workers(self) -> list[AgentHandle]:
        return [AgentHandle(self._runtime, name) for name in self._runtime.host.slots()]

    @property
    def agent(self) -> AgentHandle | None:
        name = self.event.get('agent')
        if not name:
            return None
        return AgentHandle(self._runtime, name)

    def check_cancelled(self) -> None:
        if self._runtime.cancelled.is_set():
            raise Cancelled()

    # ---- prompts & logging
    def prompt(self, name: str, **variables: Any) -> str:
        # Every prompt may name MCP tools as the workers' harness does: `${MCP_BOARD}board_write`.
        return self._runtime.config.render_prompt(name, {**self._runtime.mcp_tool_prefixes, **variables})

    def log(self, message: str) -> None:
        self._runtime.log(self.hook_name, str(message))

    # ---- team communication & control
    def _resolve_recipients(self, target: AgentHandle | str | Iterable[AgentHandle | str]) -> list[tuple[str, str]]:
        if isinstance(target, (str, AgentHandle)):
            items = [target]
        else:
            items = list(target)
        out = []
        for item in items:
            if isinstance(item, AgentHandle):
                out.append((item.name, item.account))
            else:
                out.append((str(item), self._runtime.worker_account(str(item))))
        return out

    def dm(
        self,
        target: AgentHandle | str | Iterable[AgentHandle | str],
        text: str,
        *,
        kind: str = 'skill',
        prompt: bool = False,
        event_id: str | None = None,
    ) -> None:
        recipients = self._resolve_recipients(target)
        if not recipients:
            return
        with self._lock:
            self._seq += 1
            eid = event_id or f'skill:{self.run_id}:{self._seq}'
        self._runtime.host.send_dm(
            recipients, str(text), eid, kind=kind, prompt=prompt, skill=self.group,
        )

    def dm_all(self, text: str, *, kind: str = 'skill', prompt: bool = False) -> None:
        self.dm(self.workers, text, kind=kind, prompt=prompt)

    def chat(self, text: str) -> bool:
        return self._runtime.host.post_chat(str(text))

    def tell(self, text: str) -> None:
        """Give every worker a message as the user's own (`agensh tell`): it ends the turn a worker is in, and the
        next one begins with it. A worker that begins later has it in its kickoff."""
        self._runtime.host.tell(str(text))

    def board(
        self,
        text: str,
        *,
        headline: str | None = None,
        pinned: bool = False,
        title: str | None = None,
        kind: str = 'FACT',
    ) -> str | None:
        body = str(text)
        short = headline or (body.strip().splitlines()[0][:100] if body.strip() else title or self.hook_name)
        return self._runtime.host.post_board(
            body, short, pinned=pinned, title=title, kind=kind, skill=self.group,
        )

    def board_newest(self, agent: AgentHandle | str) -> int:
        name = agent.name if isinstance(agent, AgentHandle) else str(agent)
        return self._runtime.host.newest_note(name)

    def interrupt(self, agent: AgentHandle | str) -> bool:
        name = agent.name if isinstance(agent, AgentHandle) else str(agent)
        return self._runtime.host.interrupt(name)

    def terminate(self, worker: AgentHandle | str, note: str, *, account: str | None = None) -> bool:
        """End a worker's session now and retire its account without a replacement: its slot stays closed for
        the rest of the run. `note` is its RETIRE on the board; `account` (by default the slot's current one) is
        the account meant. False when the slot holds another account by then, or retired already."""
        handle = worker if isinstance(worker, AgentHandle) else AgentHandle(self._runtime, worker)
        account = account or handle.account
        done = self._runtime.host.terminate_worker(handle.name, account, str(note))
        if done:
            self.log(f'{handle.name} (@{account}) terminated: {note}')
        return done

    def reopen_workers(self) -> list[str]:
        """Bring back the workers that left because they found nothing to do, before the run's last 15 minutes: as many
        new ones (as `agensh add` adds them), who go on from `main` and the board. Returns their names."""
        return self._runtime.host.reopen_workers()

    def add_worker(self, kickoff: str, *, limit: int, once: str) -> str:
        """Add one worker to the team, as `agensh add` does, before the run's last 15 minutes and while it has fewer than
        `limit`. The message its session begins with ends with `kickoff`. `once` names what it is for: asked for the
        same again, by a skill that was stopped before it had the answer, the launcher adds no other. Returns its name;
        raises SkillError, which says why, when it is not added. The board says it when one that was added cannot be
        started."""
        return self._runtime.host.add_worker(str(kickoff), limit, once)

    def repo_head(self) -> str:
        return self._runtime.host.head()

    def gitea(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        """Call the team's Gitea REST API (/api/v1 prefix implied).

        If `path` does not start with `/repos/`, `/orgs/`, `/users/`, `/user`, `/admin/`, `/version`
        or `/settings/`, it is resolved relative to the run's repository (`/repos/<org>/<repo><path>`).
        """
        raw = str(path)
        if not raw.startswith('/'):
            raw = '/' + raw
        top_prefixes = ('/repos/', '/orgs/', '/users/', '/user/', '/user', '/admin/', '/version', '/settings/')
        if not raw.startswith(top_prefixes):
            org = getattr(self._runtime.run_config, 'org', '') or ''
            repo = getattr(self._runtime.run_config, 'repository', '') or 'main'
            if org:
                raw = f'/repos/{org}/{repo}{raw}'
        return self._runtime.host.gitea(method.upper(), raw, body, timeout=timeout)

    def gitea_list(self, path: str, *, pages: int = 100, per_page: int = 50,
                   partial: bool = False) -> list[Any] | None:
        """A Gitea listing (`path` as for `gitea`), every page of it, `per_page` a page; None when Gitea did not
        answer one of them with a list, or when the listing is longer than `pages` pages, so that a failed or
        partial read is never taken for the whole listing. With `partial`, a listing longer than that is its
        first `pages` pages (the newest, for a listing sorted so)."""
        items: list[Any] = []
        separator = '&' if '?' in path else '?'
        for page in range(1, pages + 1):
            code, batch = self.gitea('GET', f'{path}{separator}limit={per_page}&page={page}')
            if code == 200 and batch is None:
                batch = []          # what Gitea says of an issue's timeline on a page past its end
            if code != 200 or not isinstance(batch, list):
                return None
            items.extend(batch)
            if len(batch) < per_page:
                return items
        return items if partial else None

    def open_pulls(self) -> list[dict[str, Any]] | None:
        """The repository's open pull requests (None when Gitea does not answer). Hooks that run at the same
        moment share one listing: it is kept for a few seconds."""
        return self._runtime.cached('open_pulls', OPEN_PULLS_SECONDS, lambda: self.gitea_list('/pulls?state=open'))

    def commit_statuses(self, context: str, wanted: dict[str, tuple[str, str]]) -> None:
        """Post the commit status `context` on each head of `wanted` ({sha: (state, description)}) where it is
        not what was last posted there, and forget the heads that are not wanted any more (state
        `commit_statuses`, by context)."""
        posted: dict[str, list[str]] = self.state.setdefault('commit_statuses', {}).setdefault(context, {})
        for head in [head for head in posted if head not in wanted]:
            del posted[head]
        for head, (state, description) in wanted.items():
            if posted.get(head) == [state, description]:
                continue
            code, _ = self.gitea('POST', f'/statuses/{head}', {'state': state, 'context': context,
                                                                'description': description[:250]})
            if 200 <= code < 300:
                posted[head] = [state, description]

    def mattermost(self, method: str, path: str, body: Any = None, *, timeout: float = 30.0) -> tuple[int, Any]:
        """Call the team's Mattermost REST API (/api/v4 prefix implied)."""
        raw = str(path)
        if not raw.startswith('/'):
            raw = '/' + raw
        return self._runtime.host.mattermost(method.upper(), raw, body, timeout=timeout)

    def usage(self) -> dict[str, Any] | None:
        """The model proxy's live `/usage` snapshot (tokens per worker and totals), in a run whose model calls
        pass one (a benchmark's); None otherwise."""
        return self._runtime.host.usage()

    def board_entries(self, *, after: int | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """Read board entries: the board's current view (the entries it retains, with CLAIM expirations; its
        newest `limit` when one is given), or with `after` the next ones of its whole history after that id,
        each with its `id` (0 for all of it; at most `limit`, 500 by default). A change gives a note a new id there:
        who wrote it and when (`thread`, `written`) stay, and `changed_by` is who changed it last. Raises SkillError
        when the board does not answer."""
        return self._runtime.host.read_board_entries(after=after, limit=limit)

    def request_stop(self, mode: str = 'finalize', reason: str = '', finished: bool = False) -> dict[str, Any]:
        """Ask the launcher to end the run cleanly, and record the request: the host writes
        <data>/control/stop.json, which the run's supervisor acts on. `finalize`: the run has come to its end
        by a rule of its own (a budget that is spent) and ends as `done`, with its result, as one that reached
        its time limit does. `pause`: the run ends as `stopped`, as one its user stopped; its result is
        collected all the same, and the task can be gone on with. `finished`: the team has done what it was asked for,
        and the run ends once the hooks of `team.finished` have run."""
        record = self._runtime.host.request_stop(mode=mode, reason=reason, finished=finished)
        self._runtime.note_stop_requested(record)
        return record

    # ---- artifacts & publishing
    def files(self, mapping: dict[str, str | bytes], *, label: str = 'files') -> Artifact:
        artifact = self._runtime.host.new_artifact(label)
        for rel, content in mapping.items():
            dest = (artifact.path / rel).resolve()
            if not dest.is_relative_to(artifact.path.resolve()):
                raise SkillError(f'illegal artifact path: {rel!r}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                dest.write_bytes(content)
            else:
                dest.write_text(str(content), encoding='utf-8')
        return artifact

    def overlay(self, *artifacts: Artifact | None, label: str = 'overlay') -> Artifact:
        """One artifact of several, each laid over the ones before it: a later file (or link) of a name replaces
        an earlier one of that name. Links are copied as links."""
        merged = self._runtime.host.new_artifact(label)
        for art in artifacts:
            if art is not None and art.path.exists():
                overlay_tree(art.path, merged.path)
        return merged

    def publish(self, artifact: Artifact, name: str, *, namespace: str | None = None) -> str:
        """Put an artifact where every worker can read it; returns that directory, to tell the workers."""
        return self._runtime.host.publish(artifact, namespace or self.group, name)

    # ---- environments & agents
    def resolve_env(self, name: str, *args: Any, **kwargs: Any) -> EnvSpec:
        recipe = self._runtime.config.envs.get(name)
        if recipe is None:
            known = sorted(self._runtime.config.envs.keys())
            raise SkillError(f'unknown environment {name!r}; registered: {", ".join(known)}')
        spec = recipe(self._runtime.host, *args, **kwargs)
        if not isinstance(spec, EnvSpec):
            raise SkillError(f'environment recipe {name!r} must return an EnvSpec')
        return spec

    def open_env(self, name: str, *args: Any, label: str | None = None, **kwargs: Any) -> Env:
        self.check_cancelled()
        spec = self.resolve_env(name, *args, **kwargs)
        record = self._runtime.run_directory(self.run_id) / (label or spec.name)
        return self._runtime.host.open_env(spec, label=label or spec.name, record=record)

    def _agent_env(self, env: str | Env | None, label: str, env_args: tuple, env_kwargs: dict[str, Any] | None):
        """The environment an agent works in: one already open, the config's recipe of that name, or (without a
        name) a plain one of its own."""
        if isinstance(env, Env):
            return env
        if env is None:
            return EnvSpec(label, agent=True)
        return self.resolve_env(env, *env_args, **(env_kwargs or {}))

    def open_agent(
        self,
        env: str | Env | None = None,
        *,
        env_args: tuple = (),
        env_kwargs: dict[str, Any] | None = None,
        inputs: dict[str, Artifact | None] | None = None,
        seed: Artifact | None = None,
        label: str = 'agent',
    ) -> AgentSession:
        """Start one of the skill's own agents: a session of the run's harness in an environment, with `inputs`
        (each in a directory of its name) to read and `seed` as what its output directory starts with."""
        self.check_cancelled()
        release = self._runtime.acquire_agent_slot()
        try:
            env_or_spec = self._agent_env(env, label, env_args, env_kwargs)
            given = {str(key): art for key, art in (inputs or {}).items() if art is not None}
            record = self._runtime.run_directory(self.run_id) / label
            conv = self._runtime.host.start_agent(
                env_or_spec, inputs=given, seed=seed, label=label, record=record,
            )
            return AgentSession(self, conv, release)
        except BaseException:
            release()
            raise

    def run_agent(
        self,
        prompt: str | Callable[[dict[str, str]], str],
        *,
        env: str | Env | None = None,
        env_args: tuple = (),
        env_kwargs: dict[str, Any] | None = None,
        inputs: dict[str, Artifact | None] | None = None,
        seed: Artifact | None = None,
        timeout: float | Callable[[], float] = 1800,
        label: str = 'agent',
    ) -> AgentResult:
        """Run a single-shot skill agent; what it left in its output directory is collected even when it times
        out. A prompt given as a function is called with the agent's directories (`out`, and each input's)."""
        self.check_cancelled()
        with self.open_agent(
            env, env_args=env_args, env_kwargs=env_kwargs, inputs=inputs, seed=seed, label=label,
        ) as session:
            text = str(prompt(session.paths)) if callable(prompt) else str(prompt)
            reply = session.ask(text, timeout=timeout)
            out = session.collect()
            return AgentResult(text=reply.text, out=out, ok=reply.ok, error=reply.error, stop=reply.stop)

    # ---- structured concurrency
    def submit(self, fn: Callable, *args: Any, **kwargs: Any) -> Future:
        """Run a background task and return its Future (tracked and cleaned up when the hook finishes)."""
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f'skill-{self.hook_name}')
        with self._lock:
            self._executors.append(pool)
        return pool.submit(fn, *args, **kwargs)

    def parallel(self, calls: list[Callable[[], Any]], *, max_workers: int | None = None) -> list[Any]:
        """Run a list of zero-arg callables concurrently and return their results in order."""
        if not calls:
            return []
        workers = max_workers or len(calls)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f'skill-{self.hook_name}') as pool:
            futures = [pool.submit(fn) for fn in calls]
            return [f.result() for f in futures]

    def cleanup(self) -> None:
        with self._lock:
            pools, self._executors = self._executors, []
        for pool in pools:
            pool.shutdown(wait=True)

    # ---- state save helper
    def save_state(self) -> None:
        self._runtime.save_state()


def overlay_tree(source: Path, target: Path) -> None:
    """Copy `source`'s tree over `target`'s, replacing what is there under each name (copytree's dirs_exist_ok
    cannot put a link where a link or file already is)."""
    def clear(path: Path) -> None:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)

    def fail(error: OSError) -> None:
        raise error

    for directory, names, files in os.walk(source, onerror=fail):
        here = Path(directory)
        there = target / here.relative_to(source)
        if there.is_symlink() or (there.exists() and not there.is_dir()):
            clear(there)
        there.mkdir(parents=True, exist_ok=True)
        shutil.copymode(here, there)
        for name in [*names, *files]:
            item, copy = here / name, there / name
            if item.is_symlink():
                clear(copy)
                os.symlink(os.readlink(item), copy)
            elif name in files:
                if copy.is_symlink() or copy.is_dir():
                    clear(copy)
                shutil.copy2(item, copy)
        # A linked directory is copied as the link above, not walked.
        names[:] = [name for name in names if not (here / name).is_symlink()]


def parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + '…'


def format_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    if secs >= 3600:
        return f'{secs // 3600}h{(secs % 3600) // 60:02d}m'
    if secs >= 60:
        return f'{secs // 60}m{secs % 60:02d}s'
    return f'{secs}s'
