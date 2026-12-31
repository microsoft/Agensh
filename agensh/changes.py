"""Workers are added to a run and removed from it while its team works (`agensh add`, `agensh remove`).

A command leaves a request in <run>/control/changes/, as `agensh stop` leaves one to end the run. The supervisor
takes them in its loop, one after another, so that two commands at once, the wakes of a start and the end of the
run do not come between one another, and writes into each whom it is about (`taken`), or why it is `refused`.
How far it is with them is in status.json.

    add      a new worker gets the number after the highest there ever was in the run, its accounts and its place
             with the run's services (Team.enroll), and is woken as the others were, one after another
    reopen   a skill asks for it (the testers, whose cases fail on a `main` that workers have left): as many are added as
             have retired with nothing left to do, before the run's last 15 minutes
    recruit  a skill asks for it (skills/library/recruit.py, for a worker that wants a teammate): one is added, before the
             run's last 15 minutes and while there are fewer than `limit`; its kickoff ends with the skill's `kickoff`. For
             the same `once` (from skills that were started again before they had the answer) no other is added
    remove   the worker's processes are stopped, whatever it does, and its account is retired without a
             replacement; a RETIRE on the board says so, with what it had not merged and where that is
"""

from __future__ import annotations

import collections
import secrets
import subprocess
import tarfile
import threading
import time
import traceback
from pathlib import Path

from . import bootstrap
from .gitea import Gitea
from .paths import CORE
from .results import CLOSED, paged
from .run import BOARD, WORKERS_LIMIT, Run, slot_names
from .team import Slot
from .util import Failure, http, load_module, log, now_ms, read_json, write_json


def ask(run: Run, **request) -> Path:
    """Leave a request for the run's supervisor."""
    file = run.changes / f'{now_ms()}-{secrets.token_hex(4)}.json'
    write_json(file, request, 0o644)
    return file


class Changes:
    """The supervisor's side: what it was asked for, and what of it is under way."""

    def __init__(self, supervisor):
        self.supervisor, self.run = supervisor, supervisor.run
        self.waiting: collections.deque[Slot] = collections.deque()
        self.lock = threading.Lock()
        self.adding: threading.Thread | None = None
        self.removing: list[threading.Thread] = []
        self.unsaid: dict[Path, dict] = {}      # answers that could not be written yet
        self.recruited: dict[str, list[str]] = {}       # who was added for what a skill asked for (`once`)

    @property
    def team(self):
        return self.supervisor.team

    def under_way(self) -> bool:
        """Whether a worker is being added or removed: the run is neither idle nor over then."""
        return self.adding is not None or any(thread.is_alive() for thread in self.removing)

    def settle(self, timeout: float) -> None:
        """The run is ending: wait for what is under way, so that no account is made after they are all closed."""
        deadline = time.monotonic() + timeout
        for thread in (self.adding, *self.removing):
            if thread is not None:
                thread.join(max(0.0, deadline - time.monotonic()))

    def take(self) -> None:
        """Take the requests that have come."""
        for file in sorted(self.run.changes.glob('*.json')) if self.run.changes.is_dir() else ():
            request = read_json(file)
            if not isinstance(request, dict) or 'taken' in request or 'refused' in request:
                continue
            answer = self.unsaid.pop(file, None)
            if answer is None:
                try:
                    taken = (self.add(request['number']) if 'number' in request else self.reopen() if 'reopen' in request
                             else self.recruit(**request['recruit']) if 'recruit' in request
                             else self.remove(request['workers']))
                    answer = dict(taken=taken)
                except (Failure, OSError) as error:
                    answer = dict(refused=str(error))
            try:
                write_json(file, dict(request, **answer), 0o644)
            except OSError:
                self.unsaid[file] = answer      # a disk that is full for a moment: said at the next look
            self.supervisor.heartbeat_soon()

    def record_size(self) -> None:
        """What the role of an agent that begins from now on says of the team."""
        write_json(self.run.clock_file, dict(read_json(self.run.clock_file), team=dict(
            workers=self.team.size(), last_worker=len(self.team.slots))), 0o644)

    # ---- add
    def add(self, number: int, kickoff: str = '') -> list[str]:
        run, team, before = self.run, self.team, self.run.slots
        if len(before) + number > WORKERS_LIMIT:
            raise Failure(f'a run has at most {WORKERS_LIMIT} workers, those that have left among them')
        names = slot_names(run.spec['org'], len(before) + number)[len(before):]
        # On record before anything is made: the end of the run closes their accounts, whoever ends it.
        run.spec['slots'] = [*before, *names]
        write_json(run.spec_file, run.spec)
        slots = {name: Slot(name, kickoff) for name in names}
        team.slots = {**team.slots, **slots}
        self.record_size()
        log(f'adding {", ".join(names)}')
        with self.lock:
            self.waiting.extend(slots.values())
            if self.adding is None:
                self.adding = threading.Thread(target=self.wake_added, name='add', daemon=True)
                self.adding.start()
        return names

    def reopen(self) -> list[str]:
        left = [slot for slot in self.team.slots.values()
                if slot.closed and slot.reason in ('no_more_work', 'quick_retirement') and not slot.followed]
        if not left or not self.in_time():
            return []
        for slot in left:
            slot.followed = True
        return self.add(len(left))

    def recruit(self, limit: int, kickoff: str, once: str) -> list[str]:
        if once in self.recruited:
            return self.recruited[once]
        if self.run.stop_file.exists():
            raise Failure('the run is ending')
        there = sum(not slot.closed for slot in self.team.slots.values())
        if there >= limit:
            raise Failure(f'the team is full ({there} of {limit} workers)')
        if not self.in_time():
            raise Failure('the run is in its last 15 minutes')
        self.recruited[once] = self.add(1, kickoff)
        return self.recruited[once]

    def in_time(self) -> bool:
        """Whether a skill may still have workers added: not in the last 15 minutes of a run with a time limit."""
        return load_module('agensh_run_control', CORE / 'common/run_control.py').refresh_allowed(self.run.clock_file)

    def wake_added(self) -> None:
        """Start the workers that wait for it, after those of the run's start and as far apart as those."""
        supervisor, stopping = self.supervisor, self.supervisor.stopping
        while not supervisor.ramp_done.wait(0.5) and not stopping.is_set():
            pass
        began, last = time.monotonic(), None
        while True:
            with self.lock:
                if not self.waiting or stopping.is_set():
                    self.adding = None
                    return
                slot = self.waiting.popleft()
            if last is not None:
                stopping.wait(max(0.0, supervisor.stagger(last - began) - (time.monotonic() - last)))
            if slot.closed or stopping.is_set():
                continue
            last = time.monotonic()
            try:
                if slot.kickoff and not self.in_time():     # those that a skill asked for may have waited for others
                    raise Failure('the run is in its last 15 minutes')
                self.team.enroll(slot)
                self.team.wake(slot, stopping)
            except Exception as error:
                if slot.closed or stopping.is_set():
                    # It was removed meanwhile, or the run is ending: that is seen to elsewhere, but for an account
                    # that it was given only after its removal had looked for one.
                    if slot.reason == 'removed' and slot.name in self.team.members:
                        self.team.close_account(slot, 'removed')
                    continue
                slot.error = str(error) if isinstance(error, Failure) else f'{type(error).__name__}: {error}'
                log(f'{slot.name} could not be added: {slot.error}\n{traceback.format_exc()}')
                self.team.close(slot, 'not_started')
                if slot.name in self.team.members:
                    self.team.close_account(slot, 'not_started')
                if slot.kickoff:        # who asked for it waits for it (`agensh add` tells the user itself)
                    status, answer, _ = http('POST', f'{self.team.board_url}/board/{BOARD}/note', dict(
                        thread_id='harness', type='FACT', detail=slot.kickoff,
                        content=f'{slot.name} could not be started. The work it was to do is open to anyone.'),
                        {'X-Internal-Auth': self.team.secret}, 30)
                    if status != 200 or not isinstance(answer, dict) or answer.get('status') != 'admitted':
                        log(f'the board does not say so (HTTP {status}): {str(answer)[:200]}')
            supervisor.heartbeat_soon()

    # ---- remove
    def remove(self, workers: list[str]) -> list[str]:
        team = self.team
        for name in workers:
            slot = team.slots.get(name)
            if slot is None:
                raise Failure(f'there is no worker {name} in this run')
            if slot.closed:
                raise Failure(f'{name} has left already: {CLOSED.get(slot.reason, slot.reason)}')
        # One that the start left out, since all before it had found nothing left to do, is not there either.
        waits = self.under_way() or not self.supervisor.ramp_done.is_set()
        if not any(slot.name not in workers and not slot.closed and (slot.woken or waits) for slot in team.slots.values()):
            raise Failure('that is every worker that is left: `agensh stop` ends the run')
        for name in workers:
            thread = threading.Thread(target=self.see_off, args=(team.slots[name], team.close(team.slots[name], 'removed')),
                                      name=f'remove {name}', daemon=True)
            thread.start()
            self.removing.append(thread)
        self.record_size()
        return workers

    def see_off(self, slot: Slot, closer: threading.Thread | None) -> None:
        """A worker that the user removed has been stopped: retire its account, and say what is left of its work."""
        team, left = self.team, []
        if closer is not None:          # None: it could not be started, and was closed for that just now
            closer.join()
        account = team.identity_of(slot.name).get('username') or slot.name
        if slot.name in team.members:
            team.close_account(slot, 'removed')
        if slot.name in team.members:
            team.settle_messages(slot)
        if slot.bridge is not None:
            try:
                left = left_behind(self.run, slot.name, self.supervisor.gitea)
            except Exception as error:
                left = [f'its checkout, {self.run.work / slot.name} (what is in it was not looked at: {type(error).__name__}: {error})']
            detail = ('The user removed this worker. Nobody takes its place, and what it had claimed is free.\n'
                      + ('What it had not merged:\n' + '\n'.join(f'- {line}' for line in left) if left else
                         'It had nothing that is not merged.'))
            status, answer, _ = http('POST', f'{team.board_url}/board/{BOARD}/note', dict(
                thread_id=slot.name, type='RETIRE', content=f'Account @{account} was removed by the user. Its work: see the detail.',
                detail=detail, more_work=False), {'X-Internal-Auth': team.secret}, 30)
            if status != 200 or not isinstance(answer, dict) or answer.get('status') != 'admitted':
                log(f'the board has no RETIRE of {slot.name} (HTTP {status}): {str(answer)[:200]}')
        slot.left = left
        log(f'{slot.name} is removed')
        self.supervisor.heartbeat_soon()


def left_behind(run: Run, slot: str, gitea: Gitea) -> list[str]:
    """What a worker that has been stopped had not merged, each with where it is: the commits of its branches, its
    open pull requests, and what it had not committed."""
    spec, checkout = run.spec, run.work / slot
    accounts = {entry.get('username') for entry in [read_json(run.identities / slot / 'current.json'),
                                                    *(read_json(run.identities / slot / 'retired.json') or [])]
                if isinstance(entry, dict)}
    base = f'/repos/{spec["org"]}/{spec["repository"]}'
    pulls = [pull for pull in paged(gitea, base + '/pulls?state=all&sort=recentupdate')
             if (pull.get('user') or {}).get('login') in accounts]
    merged = [pull['number'] for pull in pulls if pull.get('merged')]
    found = [f'open pull request #{pull["number"]}, {pull.get("title")}: {pull.get("html_url")}'
             for pull in pulls if pull.get('state') == 'open']

    if (checkout / '.git').is_dir():
        admin = gitea.admin()
        env = bootstrap.git_environment(admin['username'], admin['token'], gitea.url)

        def git(*arguments: str) -> str:
            done = subprocess.run(['git', '-c', 'core.fsmonitor=false', '-C', str(checkout), *arguments], env=env,
                                  capture_output=True, text=True, errors='replace', timeout=600)
            return done.stdout.strip() if done.returncode == 0 else ''

        git('fetch', '--quiet', '--no-tags', '--prune', bootstrap.repository_url(gitea.url, spec['org'], spec['repository']),
            '+refs/heads/*:refs/remotes/origin/*')
        # What was merged of its branches, also by a squash: a branch may have gone on since.
        if merged:
            git('fetch', '--quiet', '--no-tags', bootstrap.repository_url(gitea.url, spec['org'], spec['repository']),
                *(f'+refs/pull/{number}/head:refs/agensh-merged/{number}' for number in merged))
        branches = [(name, f'refs/heads/{name}') for name in
                    git('for-each-ref', '--format=%(refname:lstrip=2)', 'refs/heads').splitlines()]
        if not git('symbolic-ref', '--quiet', 'HEAD'):
            branches.append((f'no branch ({git("rev-parse", "HEAD")[:12]})', 'HEAD'))
        if git('rev-parse', '--verify', '--quiet', 'refs/stash'):
            branches.append(('the stash', 'refs/stash'))
        for name, ref in branches:
            ahead = int(git('rev-list', '--count', ref, '--not', 'refs/remotes/origin/main', '--glob=refs/agensh-merged/*') or 0)
            unpushed = int(git('rev-list', '--count', ref, '--not', '--remotes=origin') or 0)
            if ahead and unpushed:
                found.append(f'{unpushed} commit{"s" if unpushed > 1 else ""} on {name}, not pushed: in {checkout}')
            elif ahead:
                found.append(f'the branch {name}, pushed, not merged: in the team\'s repository')

    generations = sorted(path.parent for path in (run.trajectories / slot).glob('*/manifest.json')
                         if path.parent.name != 'shutdown')
    if generations:
        archive, manifest = generations[-1] / 'state.tar.gz', read_json(generations[-1] / 'manifest.json') or {}
        if manifest.get('status') != 'complete':
            found.append(f'its checkout as it left it, which could not be archived: {checkout}')
        else:
            with tarfile.open(archive) as bundle:
                if any(entry.name == 'workspace.patch' or entry.name.startswith('workspace/') for entry in bundle):
                    found.append(f'what it had not committed: workspace.patch and workspace/ in {archive}')
        found += [f'a repository of its own: {entry["kept"]}' for entry in manifest.get('set_aside') or [] if entry.get('kept')]
        found += [f'its checkout as it left it, {checkout}: {entry.get("reason")}' for entry in manifest.get('unarchived') or []
                  if entry.get('entry') == 'workspace']
    return found
