"""A task and its runs, as the launcher keeps them on disk.

    <home>/tasks/<task>/task.json       the task: its Gitea organization and repository, the user's repository it
                                        started from, and its runs
    <home>/tasks/<task>/board.sqlite    its database: the shared context board's history (kept from run to
                                        run) and, during a run, the workers' event queues
    <home>/tasks/<task>/requests/       the request each run was given
    <home>/tasks/<task>/checkout/       the team's main, for a task that started from no repository

    <home>/runs/<run>/run.json          what the run was started with
    <home>/runs/<run>/status.json       where it is now (the supervisor writes it)
    <home>/runs/<run>/supervisor.beat   that its supervisor is alive (written every few seconds, start to end)
    <home>/runs/<run>/control/          its clock (run.json), the request (task_brief.md), what the kickoff
                                        carries of it (kickoff_brief.md), what the user told the team since
                                        (messages.json; it is in both briefs), a request to stop (stop.json),
                                        requests to add and remove workers (changes/), that the team stands
                                        still (idle.json) or errors have stopped workers (failing.json), for
                                        whoever launched it, and that the team has finished, for the skills
                                        that wait for it (finished.json)
    <home>/runs/<run>/tokens/, identities/   its accounts
    <home>/runs/<run>/agents/<worker>/  each worker's own directory; work/<worker>/ its checkout
    <home>/runs/<run>/acp/<worker>/     each worker's bridge records (elsewhere while it runs when the path
                                        is too long for a socket)
    <tmp>/agensh-<uid>/<hash>-tmp/<n>/  each worker's temporary directory while the run lasts: a short path
    <home>/runs/<run>/trajectories/     each worker generation's archive
    <home>/runs/<run>/skills/           the run's skills: their configuration, records and what they share
    <home>/runs/<run>/logs/             every process's output
    <home>/runs/<run>/result.json, result.md, chat.json   what the run leaves
"""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import os
from pathlib import Path
import re
import tempfile
import time

from . import paths
from .util import Failure, boot_id, now_ms, pid_alive, pid_namespace, read_json, time_namespace, write_json

# How a run can be: being set up, with its team at work, being ended, and ended in one of three ways.
STARTING, RUNNING, FINISHING = 'starting', 'running', 'finishing'
DONE, FAILED, STOPPED = 'done', 'failed', 'stopped'
ENDED = (DONE, FAILED, STOPPED)
TASK_NAME = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?')
# A Gitea account of a task is <organization>-worker<n>: the organization's name leaves room for that (and a
# team of thousands) in the 25 characters a replacement account's name keeps of it.
ORG_LIMIT = 14
WORKERS_LIMIT = 9999
REPOSITORY = 'main'
BOARD = 'team-top'
# A run's supervisor says every BEAT_SECONDS that it is alive (<run>/supervisor.beat). One that cannot be seen
# from here (it numbers its processes otherwise) and has not said so for BEAT_LOST seconds is gone.
BEAT_SECONDS = 5.0
BEAT_LOST = 180.0
# The names Gitea keeps for itself (models/user/user.go; those of 1.22, the later releases keep fewer), and its
# administrator here: no organization can have one, so no task is named so.
RESERVED = ('agensh-admin', 'admin', 'api', 'assets', 'attachments', 'avatar', 'avatars', 'captcha', 'commits',
            'debug', 'error', 'explore', 'ghost', 'gitea-actions', 'issues', 'login', 'metrics', 'milestones', 'new',
            'notifications', 'org', 'pulls', 'raw', 'repo', 'repo-avatars', 'search', 'swagger.v1.json', 'user', 'v2')


def check_task_name(name: str) -> str:
    if not TASK_NAME.fullmatch(name or '') or '--' in name:
        raise Failure(f'a task name is lower-case letters, digits and single hyphens, at most 32 characters, '
                      f'not {name!r}')
    return name


def organization_name(task: str) -> str:
    """The task's Gitea organization: the task's name when it is short enough, else what it begins with and
    a few characters of its hash. It begins with a letter, and with it the workers' accounts, which their
    Mattermost tools look up by name only then."""
    name = task if task[0].isalpha() else f'task-{task}'
    if len(name) <= ORG_LIMIT:
        return name
    return f'{name[:ORG_LIMIT - 5].rstrip("-")}-{hashlib.sha256(task.encode()).hexdigest()[:4]}'


def slot_names(org: str, workers: int) -> list[str]:
    return [f'{org}-worker{number}' for number in range(1, workers + 1)]


class Task:
    def __init__(self, name: str):
        self.name = name
        self.dir = paths.task_dir(name)
        self.file = self.dir / 'task.json'
        self.database = self.dir / 'board.sqlite'
        self.requests = self.dir / 'requests'
        self.checkout = self.dir / 'checkout'

    def exists(self) -> bool:
        return self.file.is_file()

    def record(self) -> dict:
        record = read_json(self.file)
        if not isinstance(record, dict):
            raise Failure(f'there is no task {self.name}: `agensh tasks` lists the tasks there are')
        return record

    def save(self, record: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dir.chmod(0o700)
        write_json(self.file, record)

    def update(self, **fields) -> dict:
        # Read and written as one step: a command and the run's supervisor both keep the record.
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / '.task.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            record = dict(self.record(), **fields)
            self.save(record)
        return record

    def active_run(self) -> 'Run | None':
        """The task's run that is still going, if it has one."""
        for name in reversed(self.record().get('runs') or []):
            run = Run(name)
            if run.exists() and run.state() not in ENDED:
                return run
        return None

    def last_run(self) -> 'Run | None':
        runs = self.record().get('runs') or []
        return Run(runs[-1]) if runs else None


def tasks() -> list[Task]:
    root = paths.home() / 'tasks'
    if not root.is_dir():
        return []
    return [Task(entry.name) for entry in sorted(root.iterdir()) if (entry / 'task.json').is_file()]


def standing(connection) -> str:
    """The condition that takes of a board's notes those that stand: a note that was changed or deleted is kept in
    the task's database beside what says so (core/board-service/schema.sql). None in a database of before that."""
    columns = {row[1] for row in connection.execute('PRAGMA table_info(board_gists)')}
    return ("type <> 'DELETED' AND id NOT IN (SELECT replaces FROM board_gists WHERE replaces IS NOT NULL)"
            if 'replaces' in columns else '1')


def new_run_name(task: str) -> str:
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    name = f'{task}-{stamp}'
    number = 1
    while paths.run_dir(name).exists():
        number += 1
        name = f'{task}-{stamp}-{number}'
    return name


def socket_root(run: str) -> Path:
    """Where a run's workers have their sockets and bridge records while it runs: in the run's directory,
    unless a socket's path there would be longer than a Unix socket's may be."""
    default = paths.run_dir(run) / 'acp'
    longest = default / ('x' * 25) / 'agent.sock'
    if len(os.fsencode(str(longest))) <= paths.SOCKET_PATH_LIMIT:
        return default
    return temporary_base() / hashlib.sha256(run.encode()).hexdigest()[:12]


def temporary_base() -> Path:
    """This user's directory for the runs' sockets and temporary files: in the system's temporary directory,
    or in /tmp where a worker's socket would have too long a path under that."""
    base = Path(tempfile.gettempdir()) / f'agensh-{os.getuid()}'
    longest = base / ('x' * 12) / ('x' * 25) / 'agent.sock'
    return base if len(os.fsencode(str(longest))) <= paths.SOCKET_PATH_LIMIT else Path('/tmp') / base.name


def temporary_root(run: str) -> Path:
    """Where a run's workers have their temporary directories (TMPDIR): a short path, whatever the run's own
    is. Programs put sockets there (Python's multiprocessing does), and a socket's path holds 107 bytes."""
    return temporary_base() / f'{hashlib.sha256(run.encode()).hexdigest()[:12]}-tmp'


class Run:
    def __init__(self, name: str):
        self.name = name
        self.dir = paths.run_dir(name)
        self.spec_file = self.dir / 'run.json'
        self.status_file = self.dir / 'status.json'
        self.control = self.dir / 'control'
        self.clock_file = self.control / 'run.json'
        self.stop_file = self.control / 'stop.json'
        self.request_file = self.control / 'task_brief.md'
        self.kickoff_brief = self.control / 'kickoff_brief.md'
        self.messages_file = self.control / 'messages.json'
        self.finished_file = self.control / 'finished.json'
        # While the team stands still without having ended: since when, and the number of the time (`agensh wait`
        # says each once, and keeps the number of the one it said last).
        self.idle_file = self.control / 'idle.json'
        self.idle_told_file = self.control / 'idle_told.json'
        # And the workers that errors have stopped, in the same way.
        self.failing_file = self.control / 'failing.json'
        self.failing_told_file = self.control / 'failing_told.json'
        self.changes = self.control / 'changes'
        self.tokens = self.dir / 'tokens'
        self.identities = self.dir / 'identities'
        self.agents = self.dir / 'agents'
        self.work = self.dir / 'work'
        self.trajectories = self.dir / 'trajectories'
        self.skills = self.dir / 'skills'
        self.logs = self.dir / 'logs'
        self.services_file = self.dir / 'services.json'
        self.result_file = self.dir / 'result.json'
        self.result_text = self.dir / 'result.md'
        self.beat_file = self.dir / 'supervisor.beat'
        self._spec: dict | None = None

    def exists(self) -> bool:
        return self.spec_file.is_file()

    @property
    def spec(self) -> dict:
        if self._spec is None:
            spec = read_json(self.spec_file)
            if not isinstance(spec, dict):
                raise Failure(f'there is no run {self.name}')
            self._spec = spec
        return self._spec

    @property
    def task(self) -> Task:
        return Task(self.spec['task'])

    @property
    def slots(self) -> list[str]:
        """The run's workers, those that have left among them. Read anew each time: one may be added meanwhile."""
        spec = read_json(self.spec_file)
        return list((spec if isinstance(spec, dict) else self.spec)['slots'])

    @property
    def acp(self) -> Path:
        return Path(self.spec['acp'])

    @property
    def tmp(self) -> Path:
        return Path(self.spec.get('tmp') or temporary_root(self.name))

    # ---- where it is
    def status(self) -> dict:
        status = read_json(self.status_file)
        return status if isinstance(status, dict) else dict(state=STARTING, phase='not started')

    def state(self) -> str:
        """The run's state; one whose supervisor is gone without having ended it has failed."""
        status = self.status()
        state = status.get('state') or STARTING
        if state not in ENDED and not self.supervised_by(status.get('pid')) \
                and not (self.out_of_sight(status) and not self.beat_lost()):
            # A supervisor that has only just been started has written no status yet.
            started = self.spec.get('created_ms') or 0
            if status.get('pid') or now_ms() - started > 60_000:
                return FAILED
        return state

    def until_ms(self) -> float | None:
        """When this run's work ended, for telling it from the work of a later run of its task (they share the
        board and the repository): when it was recorded as ended, and no later than the start of the task's
        next run. None while it goes on."""
        status = self.status()
        if status.get('state') not in ENDED:
            return None
        found = [status.get('ended_ms') or status.get('updated_ms')]
        try:
            names = list(self.task.record().get('runs') or [])
            for name in names[names.index(self.name) + 1:]:
                found.append(Run(name).spec.get('start_ms'))
        except (Failure, ValueError, KeyError):
            pass
        found = [value for value in found if isinstance(value, (int, float)) and not isinstance(value, bool)]
        return float(min(found)) if found else None

    def beat(self) -> None:
        """Say that this process, the run's supervisor, is alive: when, by the clock and by the time since the
        system was started (which stands still while it is suspended)."""
        write_json(self.beat_file, dict(ms=now_ms(), monotonic=time.monotonic(), time_namespace=time_namespace()), 0o644)

    def beat_lost(self) -> bool:
        """Whether the run's supervisor has stopped saying that it is alive: the only sign that one which cannot be
        seen from here (out_of_sight) is gone. Both of its times must be old: the clock's is, right after a
        suspension. The time since the system's start counts only where both count it alike (a container may
        have a time namespace of its own). One that has never said it is not taken to have stopped."""
        beat = read_json(self.beat_file)
        if not isinstance(beat, dict):
            return False
        said, since_start = beat.get('ms'), beat.get('monotonic')
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (said, since_start)):
            return False
        if now_ms() - said <= BEAT_LOST * 1000:
            return False
        there, here = beat.get('time_namespace'), time_namespace()
        if there and here and there != here:
            return True
        return time.monotonic() - since_start > BEAT_LOST

    @staticmethod
    def out_of_sight(status: dict) -> bool:
        """Whether the run's supervisor is in another numbering of processes than this command (a container or a
        sandbox that shares the skill's home): it cannot be seen from here, alive or not, and nothing of the
        run is this command's to end. One of before the system was last started is gone, wherever it was."""
        there, here = status.get('pid_namespace'), pid_namespace()
        if not there or not here or there == here:
            return False
        started, now = status.get('boot'), boot_id()
        return started is None or now is None or started == now

    def abandoned(self) -> bool:
        """Whether the run's supervisor went away without ending it: the run is over, and what it left is
        still to be cleaned up (supervisor.recover)."""
        return self.exists() and self.status().get('state') not in ENDED and self.state() == FAILED

    def set_status(self, **fields) -> dict:
        status = dict(self.status(), **fields, updated_ms=now_ms())
        write_json(self.status_file, status, 0o644)
        return status

    def supervised_by(self, pid) -> bool:
        """Whether the process `pid` is this run's supervisor. A process number is used again once its
        process is gone: where the system says what a process was started as, it must be this run's."""
        if not isinstance(pid, int) or not pid_alive(pid):
            return False
        try:
            os.kill(pid, 0)
        except PermissionError:
            # Another user's process, which has the number now: a supervisor is this user's own.
            return False
        except OSError:
            return False
        try:
            command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        except OSError:
            # Where the system shows processes, it shows this user's own: one that cannot be read there is
            # gone, or is none of them. Where it shows none, the number is all there is to go by.
            return not Path('/proc/self').exists()
        return b'supervise' in command and os.fsencode(self.name) in command

    def supervisor(self) -> int | None:
        pid = self.status().get('pid')
        return pid if self.supervised_by(pid) else None
