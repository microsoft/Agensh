"""Event loop, timer scheduler, worker state tracking, persistence, and audit log for SkillConfig."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import copy
import datetime
import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
import traceback
from typing import Any, Callable

from .config import HookSpec, SkillConfig, evaluate_time
from .context import SkillContext
from .host import ROOT, Artifact, Cancelled, Host, RunConfig, SkillError
from .run_state import RunStateError, write_json_atomic


WATCHED_INFRA_EVENTS = frozenset({'board.entry', 'chat.message', 'repo.push'})
# A one-time hook that fails is tried again, this many times in all and this much later each time: a
# board that cannot be reached for a moment must not cost the team its deadline notice.
AT_ATTEMPTS = 3
AT_RETRY_SECONDS = 30.0


def mcp_tool_prefixes(run_config: RunConfig) -> dict[str, str]:
    """What the workers' harness puts before each MCP server's tool names (core/agent/harness_config.py):
    the prompts a skill renders name the tools as the workers call them (${MCP_BOARD}, ${MCP_GITEA},
    ${MCP_MATTERMOST})."""
    spec = importlib.util.spec_from_file_location('agensh_harness_config', ROOT / 'core/agent/harness_config.py')
    harness_config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness_config)
    harness = ((run_config.agent.get('environment') or {}).get('AGENT_HARNESS') or os.environ.get('AGENT_HARNESS')
               or harness_config.load_config(resolve=False).harness)
    return harness_config.mcp_tool_prefixes(harness)


def _encode_state(value: Any) -> Any:
    # Each level is copied in one step (list() of a dict's items does not let another thread in): a hook that
    # adds a key meanwhile does not break the save.
    if isinstance(value, Artifact):
        return {'__artifact__': str(value.path), 'label': value.label}
    if isinstance(value, dict):
        return {str(k): _encode_state(v) for k, v in list(value.items())}
    if isinstance(value, list):
        return [_encode_state(v) for v in list(value)]
    if isinstance(value, tuple):
        return [_encode_state(v) for v in value]
    return value


def _decode_state(value: Any) -> Any:
    if isinstance(value, dict):
        if '__artifact__' in value and len(value) <= 2:
            return Artifact(Path(value['__artifact__']), value.get('label', 'artifact'))
        return {k: _decode_state(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode_state(v) for v in value]
    return value


class _WorkerTracker:
    """Tracks live session/account/turn/idle state derived from worker events and activity files."""

    def __init__(self, slot: str):
        self.slot = slot
        self.account = slot
        # (when its session began, the account) for each account the slot has had, oldest first.
        self.accounts: list[tuple[float, str]] = []
        self.session: str | None = None
        self.in_turn = False
        self.retired = False
        self.last_event_at: float | None = None


class Runtime:
    """Runs a SkillConfig against a Host (DockerHost in production, skills.infra.testing.FakeHost in tests)."""

    def __init__(
        self,
        config: SkillConfig,
        host: Host,
        *,
        run_config: RunConfig | None = None,
        directory: Path | str | None = None,
    ):
        self.config = config
        self.host = host
        self.run_config = run_config or RunConfig(seconds=getattr(host, 'seconds', 3600.0),
                                                  board=getattr(host, 'board_id', 'team-top'),
                                                  workers=host.slots())
        self.end = float(self.run_config.seconds)
        self.mcp_tool_prefixes = mcp_tool_prefixes(self.run_config)
        self.directory = Path(directory or getattr(host, 'directory', self.run_config.directory))
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / 'runs').mkdir(parents=True, exist_ok=True)

        self.state_file = self.directory / 'state.json'
        self.schedule_file = self.directory / 'schedule.json'
        self.log_file = self.directory / 'skills.log'

        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}
        self._state_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self.logs: list[tuple[str, str]] = []
        self._agent_sem = threading.Semaphore(max(1, int(self.run_config.agent_slots)))

        # Active hooks
        self.config.validate()
        self.hooks: list[HookSpec] = self.config.active_hooks()
        self.host.watched = {h.event for h in self.hooks if h.kind == 'on' and h.event in WATCHED_INFRA_EVENTS}

        # State (loaded from disk if resuming)
        self.state: dict[str, Any] = copy.deepcopy(self.config.state_defaults)
        if self.state_file.is_file():
            try:
                loaded = _decode_state(json.loads(self.state_file.read_text(encoding='utf-8')))
                if not isinstance(loaded, dict):
                    raise ValueError('not a JSON object')
                self.state.update(loaded)
            except (OSError, ValueError) as error:
                self._set_aside(self.state_file, error)

        # Schedule cursors: hook_name -> {'fired': bool} for `at`, {'next': float} for `every`
        self.schedule: dict[str, dict[str, Any]] = {}
        if self.schedule_file.is_file():
            try:
                loaded_sched = json.loads(self.schedule_file.read_text(encoding='utf-8'))
                if not isinstance(loaded_sched, dict):
                    raise ValueError('not a JSON object')
                self.schedule.update(loaded_sched)
            except (OSError, ValueError) as error:
                self._set_aside(self.schedule_file, error)
        # A one-time hook that was running when an earlier runtime stopped did not finish: it fires again.
        for entry in self.schedule.values():
            if isinstance(entry, dict):
                entry.pop('running', None)

        # Workers
        self._workers: dict[str, _WorkerTracker] = {slot: _WorkerTracker(slot) for slot in self.host.slots()}

        # Concurrency & serialization
        self._pool = ThreadPoolExecutor(max_workers=max(8, self.run_config.agent_slots + 4),
                                        thread_name_prefix='skills-hook')
        self._in_flight: dict[Future, str] = {}
        self._serial_running: set[str] = set()
        self._serial_pending: dict[str, list[tuple[HookSpec, dict[str, Any] | None]]] = {}
        # A restarted runtime numbers its runs after the ones already recorded.
        self._run_seq = max((int(path.name.split('-', 1)[0]) for path in (self.directory / 'runs').iterdir()
                             if path.name.split('-', 1)[0].isdigit()), default=0)
        self._schedule_errors: dict[str, str] = {}
        self.errors: list[tuple[str, str]] = []
        self.runs: list[dict[str, Any]] = []
        self.stop_requested: dict[str, Any] | None = None

    # ---- clock & worker queries
    def now(self) -> float:
        return float(self.host.now())

    def _tracker(self, slot: str) -> _WorkerTracker:
        with self._lock:
            tracker = self._workers.get(slot)
            if tracker is None:
                tracker = _WorkerTracker(slot)
                self._workers[slot] = tracker
            return tracker

    def worker_account(self, slot: str) -> str:
        return self._tracker(slot).account

    def worker_account_at(self, slot: str, at: float) -> str:
        """The account the slot had at `at` (seconds on the run's clock): that of the last session begun by then."""
        tracker = self._tracker(slot)
        account = tracker.accounts[0][1] if tracker.accounts else tracker.account
        for began, name in tracker.accounts:
            if began <= at:
                account = name
        return account

    def worker_session(self, slot: str) -> str | None:
        return self._tracker(slot).session

    def worker_in_turn(self, slot: str) -> bool:
        return self._tracker(slot).in_turn

    def worker_retired(self, slot: str) -> bool:
        if self._tracker(slot).retired:
            return True
        return bool(self.host.is_retired(slot))

    def worker_idle(self, slot: str) -> float:
        now = self.now()
        tracker = self._tracker(slot)
        activity = self.host.activity(slot)
        candidates = [t for t in (activity, tracker.last_event_at) if t is not None]
        if not candidates:
            # Not started yet (the wake ramp has not reached it): not idle.
            return 0.0
        return max(0.0, now - max(candidates))

    def acquire_agent_slot(self):
        self._agent_sem.acquire()
        released = False

        def release():
            nonlocal released
            if not released:
                released = True
                self._agent_sem.release()

        return release

    def run_directory(self, run_id: str) -> Path:
        path = self.directory / 'runs' / run_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def note_stop_requested(self, record: dict[str, Any]) -> None:
        with self._lock:
            if self.stop_requested is None:
                self.stop_requested = dict(record)
        self.log('runtime', f'stop requested: mode={record.get("mode")} reason={record.get("reason") or "-"}')

    # ---- logging & persistence
    def log(self, source: str, message: str) -> None:
        stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        line = f'{stamp} [skills/{source}] {message}\n'
        with self._log_lock:
            self.logs.append((source, message))
            try:
                with self.log_file.open('a', encoding='utf-8') as f:
                    f.write(line)
            except OSError:
                pass
            sys.stderr.write(line)
            sys.stderr.flush()

    def cached(self, key: str, seconds: float, read: Callable[[], Any]) -> Any:
        """What `read` gives, kept for `seconds` on the runtime's clock (a None answer is not kept)."""
        with self._lock:
            kept = self._cache.get(key)
        if kept is not None and self.now() - kept[0] < seconds:
            return kept[1]
        value = read()
        if value is not None:
            with self._lock:
                self._cache[key] = (self.now(), value)
        return value

    def _set_aside(self, path: Path, error: Exception) -> None:
        """An unreadable state or schedule file is kept (as <name>.unreadable) and said, not overwritten
        silently: the runtime starts without it, and one-time hooks it records as fired may fire again."""
        kept = path.with_name(path.name + '.unreadable')
        try:
            os.replace(path, kept)
        except OSError:
            kept = path
        self.log('runtime', f'WARN: {path.name} could not be read ({error}); starting without it (kept as {kept.name})')

    def save_state(self) -> None:
        with self._state_lock:
            write_json_atomic(
                self.state_file,
                _encode_state(self.state),
                on_warning=lambda msg: self.log('state', msg),
                sort_keys=True,
            )

    def _save_schedule(self) -> None:
        with self._state_lock:
            write_json_atomic(
                self.schedule_file,
                self.schedule,
                on_warning=lambda msg: self.log('schedule', msg),
                sort_keys=True,
            )

    # ---- schedule evaluation helpers
    def _eval_time(self, expr: Any) -> float:
        return evaluate_time(expr, self.config, self.end)

    # ---- event tracking
    def _apply_event(self, record: dict[str, Any]) -> None:
        kind = record.get('event')
        slot = record.get('agent')
        if not slot:
            return
        tracker = self._tracker(slot)
        at = record.get('at')
        if isinstance(at, (int, float)):
            tracker.last_event_at = float(at)
        else:
            tracker.last_event_at = self.now()
        if record.get('account'):
            tracker.account = str(record['account'])
        if record.get('session'):
            tracker.session = str(record['session'])
        if kind == 'session.begin':
            tracker.in_turn = False
            tracker.retired = False
            if not tracker.accounts or tracker.accounts[-1][1] != tracker.account:
                tracker.accounts.append((tracker.last_event_at, tracker.account))
        elif kind == 'session.end':
            tracker.in_turn = False
            if record.get('reason') in ('retire', 'shutdown'):
                tracker.retired = True
        elif kind == 'turn.begin':
            tracker.in_turn = True
            tracker.retired = False
        elif kind == 'turn.end':
            tracker.in_turn = False

    # ---- hook dispatch
    def _dispatch_hook(self, hook: HookSpec, event: dict[str, Any] | None = None, *, sync: bool = False) -> Future | None:
        if hook.serial and not sync:
            with self._lock:
                if hook.name in self._serial_running:
                    self._serial_pending.setdefault(hook.name, []).append((hook, event))
                    return None
                self._serial_running.add(hook.name)

        if sync:
            self._execute_hook(hook, event)
            return None

        future = self._pool.submit(self._execute_hook_async, hook, event)
        with self._lock:
            self._in_flight[future] = hook.name
        future.add_done_callback(self._on_future_done)
        return future

    def _on_future_done(self, future: Future) -> None:
        with self._lock:
            self._in_flight.pop(future, None)

    def _execute_hook_async(self, hook: HookSpec, event: dict[str, Any] | None) -> None:
        try:
            self._execute_hook(hook, event)
        finally:
            if hook.serial:
                next_item = None
                with self._lock:
                    queue = self._serial_pending.get(hook.name)
                    if queue:
                        # Coalesce multiple queued serial triggers for periodic hooks; preserve all for event hooks
                        if hook.kind in ('every', 'at'):
                            next_item = queue[-1]
                            queue.clear()
                        else:
                            next_item = queue.pop(0)
                    else:
                        self._serial_running.discard(hook.name)
                if next_item is not None and not self.cancelled.is_set():
                    next_hook, next_event = next_item
                    future = self._pool.submit(self._execute_hook_async, next_hook, next_event)
                    with self._lock:
                        self._in_flight[future] = next_hook.name
                    future.add_done_callback(self._on_future_done)
                elif next_item is not None:
                    with self._lock:
                        self._serial_pending.pop(hook.name, None)
                        self._serial_running.discard(hook.name)

    def _execute_hook(self, hook: HookSpec, event: dict[str, Any] | None) -> str | None:
        with self._lock:
            self._run_seq += 1
            run_id = f'{self._run_seq:04d}-{hook.name}'
        ctx = SkillContext(self, hook_name=hook.name, group=hook.group, event=event, run_id=run_id)
        if hook.kind == 'on' and hook.predicate is not None:
            try:
                if not hook.predicate(ctx):
                    return
            except Exception as err:
                self._record_error(hook.name, f'predicate failed: {err}')
                self.log(hook.name, f'its condition failed, so it did not run: {type(err).__name__}: {err}')
                return
        started = time.monotonic()
        meta_path = self.run_directory(run_id) / 'run.json'
        status = 'ok'
        err_text = None
        try:
            hook.fn(ctx)
        except Cancelled:
            status = 'cancelled'
            self.log(hook.name, 'cancelled')
        except Exception as err:
            status = 'error'
            err_text = f'{type(err).__name__}: {err}'
            self._record_error(hook.name, err_text)
            self.log(hook.name, f'failed: {err_text}\n{traceback.format_exc()}')
            self._retry_later(hook)
        finally:
            if hook.kind == 'at':
                self._ran_once(hook, status)
            try:
                ctx.cleanup()
            except Exception as err:
                self.log(hook.name, f'cleanup failed: {err}')
            try:
                self.save_state()
            except Exception as err:
                self.log(hook.name, f'state save failed: {err}')
            try:
                meta = dict(
                    run_id=run_id,
                    hook=hook.name,
                    group=hook.group,
                    kind=hook.kind,
                    event=event,
                    at=self.now(),
                    duration=round(time.monotonic() - started, 3),
                    status=status,
                    error=err_text,
                )
                with self._lock:
                    self.runs.append(meta)
                meta_path.write_text(json.dumps(meta, indent=2) + '\n', encoding='utf-8')
            except OSError:
                pass
        return run_id

    def _ran_once(self, hook: HookSpec, status: str) -> None:
        """A one-time hook has run: it is fired, unless it failed (then _retry_later decides) or the runtime's
        stop cut it short (then the runtime that takes over fires it again)."""
        with self._lock:
            entry = self.schedule.setdefault(hook.name, {})
            entry.pop('running', None)
            if status == 'ok':
                entry['fired'] = True
        try:
            self._save_schedule()
        except Exception as err:
            self.log(hook.name, f'schedule save failed: {err}')

    def _retry_later(self, hook: HookSpec) -> None:
        """Let a one-time hook that failed fire again, unless it has had its attempts."""
        if hook.kind != 'at':
            return
        with self._lock:
            entry = self.schedule.setdefault(hook.name, {'fired': True})
            failures = int(entry.get('failures', 0)) + 1
            entry['failures'] = failures
            if failures < AT_ATTEMPTS:
                entry['fired'] = False
                entry['retry_at'] = self.now() + AT_RETRY_SECONDS * failures
            else:
                entry['fired'] = True
        try:
            self._save_schedule()
        except Exception as err:
            self.log(hook.name, f'schedule save failed: {err}')

    def _record_error(self, hook_name: str, message: str) -> None:
        with self._lock:
            self.errors.append((hook_name, message))

    # ---- single poll & tick
    def step(self, *, sync: bool = False) -> int:
        """Process all pending events and due timers once. Returns number of hooks dispatched."""
        dispatched = 0
        now = self.now()

        # 1. Poll and process events
        events = self.host.poll_events()
        for record in events:
            self._apply_event(record)
            if record.get('replay'):
                continue
            event_name = record.get('event')
            for hook in self.hooks:
                if hook.kind == 'on' and hook.event == event_name:
                    self._dispatch_hook(hook, record, sync=sync)
                    dispatched += 1

        # 2. Check `at` and `every` timers
        sched_changed = False
        for hook in self.hooks:
            if hook.kind not in ('at', 'every'):
                continue
            try:
                due = self._due(hook, now)
            except Exception as err:
                # One hook that cannot be scheduled (a parameter changed to nonsense while the run is
                # on) is reported once and skipped; the other hooks go on.
                message = f'{type(err).__name__}: {err}'
                if self._schedule_errors.get(hook.name) != message:
                    self._schedule_errors[hook.name] = message
                    self._record_error(hook.name, f'cannot be scheduled: {message}')
                    self.log(hook.name, f'cannot be scheduled, skipping it: {message}')
                continue
            self._schedule_errors.pop(hook.name, None)
            if due:
                sched_changed = True
                self._dispatch_hook(hook, None, sync=sync)
                dispatched += 1

        if sched_changed:
            self._save_schedule()
        return dispatched

    def _due(self, hook: HookSpec, now: float) -> bool:
        """Whether a timed hook fires now; advances its cursor in the schedule when it does."""
        if hook.kind == 'at':
            target = self._eval_time(hook.when)
            entry = self.schedule.setdefault(hook.name, {'fired': False})
            if entry.get('fired') or entry.get('running') or now < max(target, float(entry.get('retry_at', 0.0))):
                return False
            # Fired once it has run (_execute_hook): a runtime that stops while it runs fires it again.
            entry['running'] = True
            return True
        interval = self._eval_time(hook.interval)
        if not interval > 0:
            raise SkillError(f'non-positive interval {interval:g}')
        start_at = self._eval_time(hook.start)
        until_at = self._eval_time(hook.until) if hook.until is not None else self.end
        entry = self.schedule.setdefault(hook.name, {'next': start_at})
        next_at = float(entry['next'])
        if now < next_at or now >= until_at:
            return False
        # Advance past current time so a restart/slow hook does not spam catch-up ticks
        steps = int((now - next_at) // interval) + 1
        entry['next'] = next_at + steps * interval
        return True

    def fire(self, hook_name: str, *, event: dict[str, Any] | None = None, sync: bool = True) -> str | None:
        """Invoke one named active hook directly (useful in tests and manual triggers)."""
        matches = [h for h in self.hooks if h.name == hook_name]
        if not matches:
            known = [h.name for h in self.hooks]
            raise SkillError(f'unknown active hook {hook_name!r}; active: {", ".join(known)}')
        hook = matches[0]
        if sync:
            return self._execute_hook(hook, event)
        self._dispatch_hook(hook, event, sync=False)
        return None

    def wait_idle(self, timeout: float | None = None) -> None:
        """Wait until all currently dispatched hooks complete."""
        deadline = None if timeout is None else (time.monotonic() + timeout)
        while True:
            with self._lock:
                futures = list(self._in_flight.keys())
                pending = any(self._serial_pending.values()) or bool(self._serial_running)
            if not futures and not pending:
                return
            for future in futures:
                rem = None if deadline is None else max(0.0, deadline - time.monotonic())
                future.result(timeout=rem)
            if deadline is not None and time.monotonic() >= deadline:
                return
            if not futures:
                time.sleep(0.01)

    def run_forever(self, *, stop_at_end: bool = True) -> None:
        """Main loop for production runs; stops cleanly on SIGTERM/SIGINT or at run end."""
        prev_term = prev_int = None
        if threading.current_thread() is threading.main_thread():
            def _handle_stop(*_):
                self.cancelled.set()
            prev_term = signal.signal(signal.SIGTERM, _handle_stop)
            prev_int = signal.signal(signal.SIGINT, _handle_stop)
        self.log('runtime', f'started config={self.config.name} hooks={[h.name for h in self.hooks]} '
                            f'end={self.end:g}s')
        failure = None
        try:
            while not self.cancelled.is_set():
                try:
                    self.step(sync=False)
                    failure = None
                except Exception as err:
                    # A failed poll must not end the run's skills; say so once per distinct failure.
                    message = f'{type(err).__name__}: {err}'
                    if message != failure:
                        failure = message
                        self._record_error('runtime', message)
                        self.log('runtime', f'step failed, retrying: {message}\n{traceback.format_exc()}')
                if stop_at_end and self.now() >= self.end:
                    self.log('runtime', 'run duration reached; stopping')
                    break
                self.cancelled.wait(self.run_config.poll)
        finally:
            self.shutdown()
            if prev_term is not None:
                signal.signal(signal.SIGTERM, prev_term)
            if prev_int is not None:
                signal.signal(signal.SIGINT, prev_int)

    def shutdown(self) -> None:
        self.cancelled.set()
        try:
            self.host.shutdown()
        finally:
            self._pool.shutdown(wait=True, cancel_futures=True)
            # A host whose directory went with it (the in-memory host's) has nothing to keep.
            if self.directory.is_dir():
                try:
                    self.save_state()
                    self._save_schedule()
                except (OSError, RunStateError):
                    pass
