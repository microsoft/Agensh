"""Workers are added to a run and removed from it while its team works (`agensh add`, `agensh remove`).

A command leaves a request in <run>/control/changes/, as `agensh stop` leaves one to end the run. The supervisor
takes them in its loop, one after another, so that two commands at once, the wakes of a start and the end of the
run do not come between one another, and writes into each whom it is about (`taken`), or why it is `refused`.
How far it is with them is in status.json.

    add      a new worker gets the number after the highest there ever was in the run, its accounts and its place
             with the run's services (Team.enroll), and is woken as the others were, one after another
    reopen   a skill asks for it (the testers, whose cases fail on a `main` that workers have left): as many are added as
             have retired with nothing left to do, before the run's last 15 minutes
    remove   the worker's processes are stopped, whatever it does, and its account is retired without a
             replacement; a RETIRE on the board says so, with what it had not merged and where that is

A worker that can go on no more (Team.tend) leaves the team here too, without a request (Changes.hand_off).
"""

from __future__ import annotations

import collections
import secrets
import subprocess
import tarfile
import threading
import time
import traceback
from collections.abc import Iterator
from pathlib import Path

from . import bootstrap
from .gitea import Gitea
from .paths import CORE
from .results import CLOSED, page_items, paged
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

    @property
    def team(self):
        return self.supervisor.team

    def under_way(self) -> bool:
        """Whether a worker is being added, removed or handed off: the run is neither idle nor over then."""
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
    def add(self, number: int) -> list[str]:
        run, team, before = self.run, self.team, self.run.slots
        if len(before) + number > WORKERS_LIMIT:
            raise Failure(f'a run has at most {WORKERS_LIMIT} workers, those that have left among them')
        names = slot_names(run.spec['org'], len(before) + number)[len(before):]
        # On record before anything is made: the end of the run closes their accounts, whoever ends it.
        run.spec['slots'] = [*before, *names]
        write_json(run.spec_file, run.spec)
        slots = {name: Slot(name) for name in names}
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
        run_control = load_module('agensh_run_control', CORE / 'common/run_control.py')
        if not left or not run_control.refresh_allowed(self.run.clock_file):
            return []
        for slot in left:
            slot.followed = True
        return self.add(len(left))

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

    # ---- hand off
    def hand_off(self, slot: Slot, closer: threading.Thread) -> None:
        """Keep the run alive for the handoff without making the other workers wait."""
        thread = threading.Thread(target=self.tell_unfinished, args=(slot, closer), name=f'hand off {slot.name}',
                                  daemon=True)
        thread.start()
        self.removing.append(thread)

    def tell_unfinished(self, slot: Slot, closer: threading.Thread) -> None:
        """Release the claims now. Once the worker has stopped, post a harness observation, not a retirement
        on the worker's behalf. Keep recovery paths and errors in the user's status, off the board."""
        team, left, shared = self.team, [], []

        def failed(reason: str) -> None:
            slot.error = f'{slot.error}; {reason}' if slot.error else reason
            log(f'{slot.name}: {reason}')

        try:
            # It has not retired on the board, where its claim would stand for the rest of the run.
            team.ask_service(f'{team.board_url}/system/board/{BOARD}/release', dict(agent=slot.name))
        except Failure as error:
            failed(f'could not confirm the release of its claims: {error}')
        team.close_account(slot, 'blocked')
        closer.join()
        try:
            if any(service is not None and service.running() for service in (slot.bridge, slot.router)):
                raise Failure('the worker has not stopped')
            for place, notice in inventory(self.run, slot.name, self.supervisor.gitea, strict=True):
                left.append(place)
                if notice and notice not in shared:
                    shared.append(notice)
            slot.left = left
        except Exception as error:
            failed(f'could not finish inspecting {self.run.work / slot.name}: {type(error).__name__}: {error}')
            slot.left = left or None        # [] means a complete, empty inventory
        if shared:
            detail = 'Check what is still needed before claiming it:\n' + '\n'.join(f'- {item}' for item in shared)
            status, answer, _ = http('POST', f'{team.board_url}/board/{BOARD}/note', dict(
                thread_id=team.environment.get('BOARD_OPERATOR', 'harness'), type='OBSERVED',
                content=f'{slot.name} stopped. Unfinished work: see detail.', detail=detail),
                {'X-Internal-Auth': team.secret}, 30)
            if status != 200 or not isinstance(answer, dict) or answer.get('status') != 'admitted':
                failed(f'could not confirm the handoff on the board (HTTP {status})')
        self.supervisor.heartbeat_soon()


def left_behind(run: Run, slot: str, gitea: Gitea) -> list[str]:
    """What a worker that has been stopped had not merged, each with where it is: the commits of its branches, its
    open pull requests, and what it had not committed."""
    return [place for place, _ in inventory(run, slot, gitea)]


def inventory(run: Run, slot: str, gitea: Gitea, *, strict: bool = False) -> Iterator[tuple[str, str]]:
    """Yield the user's recovery location and a pointer for the team ('' for private items). Automatic handoffs
    (`strict`) need confirmed work. Report an incomplete inspection without losing earlier findings."""
    spec, checkout = run.spec, run.work / slot

    def told(what: str) -> str:
        """In a copy of the user's checkout it may be the user's: it came with branches, stashes and files."""
        return '' if spec.get('workspace_from') else what

    accounts = {entry['username'] for entry in [read_json(run.identities / slot / 'current.json'),
                                               *(read_json(run.identities / slot / 'retired.json') or [])]
                if isinstance(entry, dict) and entry.get('username')}
    base = f'/repos/{spec["org"]}/{spec["repository"]}'
    path = base + '/pulls?state=all&sort=recentupdate'
    pulls = page_items(gitea, path, strict=True) if strict else paged(gitea, path)
    merged = []
    for pull in pulls:
        if (pull.get('user') or {}).get('login') not in accounts:
            continue
        if pull.get('merged'):
            merged.append(pull['number'])
        if pull.get('state') == 'open':
            number = f'open pull request #{int(pull["number"])}'
            yield f'{number}, {pull.get("title")}: {pull.get("html_url")}', number

    if strict and (checkout / '.git').exists() and not bootstrap.own_git_directory(checkout):
        raise Failure('the checkout does not keep its own Git directory')
    if (checkout / '.git').is_dir():
        admin = gitea.admin()
        env = bootstrap.git_environment(admin['username'], admin['token'], gitea.url)
        local = bootstrap.git_environment()

        def git(*arguments: str, missing: bool = False) -> str:
            # The token is for the fetches: `git status` may run a filter that the checkout names.
            done = subprocess.run(['git', '-c', 'core.fsmonitor=false', '-C', str(checkout), *arguments],
                                  env=env if arguments[0] == 'fetch' else local,
                                  capture_output=True, text=True, errors='replace', timeout=600)
            if strict and done.returncode and not (missing and done.returncode == 1):
                raise Failure(f'git {arguments[0]} failed (exit {done.returncode})')
            return done.stdout.strip() if done.returncode == 0 else ''

        git('fetch', '--quiet', '--no-tags', '--prune', bootstrap.repository_url(gitea.url, spec['org'], spec['repository']),
            '+refs/heads/*:refs/remotes/origin/*')
        # What was merged of its branches, also by a squash: a branch may have gone on since.
        if merged:
            git('fetch', '--quiet', '--no-tags', bootstrap.repository_url(gitea.url, spec['org'], spec['repository']),
                *(f'+refs/pull/{number}/head:refs/agensh-merged/{number}' for number in merged))
        if strict:
            # A local branch can have a different name, have been deleted, or belong to a reviewer. Only
            # announce actual remote branches whose tip was committed by a holder of this slot.
            own = {bootstrap.worker_address(account) for account in accounts}
            remote = git('for-each-ref', '--format=%(refname:lstrip=3) %(committeremail:trim)',
                         '--no-merged=refs/remotes/origin/main', 'refs/remotes/origin')
            for line in remote.splitlines():
                name, _, committer = line.partition(' ')
                if name == 'HEAD' or committer not in own:
                    continue
                if merged and not git('rev-list', '-1', f'refs/remotes/origin/{name}', '--not', '--glob=refs/agensh-merged/*'):
                    continue
                branch = f'the branch {name}, pushed, not merged'
                yield f'{branch}: in the team\'s repository', branch

        def commits(number: int) -> str:
            return f'{number} commit{"s" if number > 1 else ""}'

        branches = [(name, f'refs/heads/{name}') for name in
                    git('for-each-ref', '--format=%(refname:lstrip=2)', 'refs/heads').splitlines()]
        if not git('symbolic-ref', '--quiet', 'HEAD', missing=True):
            branches.append((f'no branch ({git("rev-parse", "HEAD")[:12]})', 'HEAD'))
        if git('rev-parse', '--verify', '--quiet', 'refs/stash', missing=True):
            branches.append(('the stash', 'refs/stash'))
        for name, ref in branches:
            if strict:
                by = git('log', '--no-show-signature', '--format=%ce', ref, '--not', '--remotes=origin',
                         '--glob=refs/agensh-merged/*').splitlines()
                if not by or (by[0] not in own and by[0].endswith(bootstrap.worker_address(''))):
                    continue        # Already pushed, or a teammate's branch checked out for review.
                count = sum(email in own for email in by)
                notice = f'{commits(count or len(by))} not pushed, in its checkout'
                yield f'{commits(len(by))} on {name}, not pushed: in {checkout}', notice if count else told(notice)
                continue
            ahead = int(git('rev-list', '--count', ref, '--not', 'refs/remotes/origin/main', '--glob=refs/agensh-merged/*') or 0)
            unpushed = int(git('rev-list', '--count', ref, '--not', '--remotes=origin') or 0)
            if ahead and unpushed:
                yield f'{commits(unpushed)} on {name}, not pushed: in {checkout}', ''
            elif ahead:
                yield f'the branch {name}, pushed, not merged: in the team\'s repository', ''
        if strict and git('status', '--porcelain', '--ignore-submodules=all'):
            yield f'what it had not committed: in {checkout}', told('uncommitted changes, in its checkout')

    generations = sorted(path.parent for path in (run.trajectories / slot).glob('*/manifest.json')
                         if path.parent.name != 'shutdown')
    if generations:
        archive, manifest = generations[-1] / 'state.tar.gz', read_json(generations[-1] / 'manifest.json') or {}
        if manifest.get('status') != 'complete':
            yield f'its checkout as it left it, which could not be archived: {checkout}', ''
        else:
            with tarfile.open(archive) as bundle:
                if any(entry.name == 'workspace.patch' or entry.name.startswith('workspace/') for entry in bundle):
                    yield (f'what it had not committed: workspace.patch and workspace/ in {archive}',
                           told('uncommitted changes, in its archive'))
        for entry in manifest.get('set_aside') or []:
            if entry.get('kept'):
                yield f'a repository of its own: {entry["kept"]}', told('a repository of its own, set aside')
        for entry in manifest.get('unarchived') or []:
            if entry.get('entry') == 'workspace':
                yield f'its checkout as it left it, {checkout}: {entry.get("reason")}', ''
            elif strict and str(entry.get('entry')).startswith('workspace/'):
                yield f'{entry["entry"]} could not be archived: {entry.get("reason")}', ''
