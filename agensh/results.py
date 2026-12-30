"""What a run leaves for the user: where the team's `main` is, what was merged into it, what the team wrote
on the shared board, how each worker ended, and what each agent claimed and used.

    <run>/result.json   the result, for a program
    <run>/result.md     the same, to read
    <run>/chat.json     what was said in the task channel (the run's Mattermost is gone with the run)
"""

from __future__ import annotations

import datetime
import fcntl
import json
import sqlite3
import time
from collections.abc import Iterator
from itertools import count, islice

from . import bar, bootstrap
from .gitea import Gitea
from .run import BOARD, Run, standing
from .util import Failure, http, log, read_json, run as run_command, write_json, write_text

# The board's notes that say what the team did and found, newest last; a result shows this many at most.
NOTE_TYPES = ('UPDATE_SUMMARY', 'FACT', 'FAIL', 'OBSERVED', 'SUGGESTION')
NOTES_SHOWN = 40
CLOSED = {
    'no_more_work': 'retired with nothing left to do',
    'terminated': 'stopped by a skill and not replaced',
    'removed': 'removed by the user',
    'refresh_cutoff': 'retired near the end of the run',
    'quick_retirement': 'a replacement that retired soon after its kickoff, and was not replaced again',
    'run_end': 'stopped at the end of the run',
    'blocked': 'stopped: its slot could serve no further session (what its last one left could not be archived '
               'and cleared, or the next one could not be set up; blocked.json in its records says which)',
    'not_started': 'never started',
}


def when(ms: int | float | None) -> str | None:
    if not ms:
        return None
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).isoformat(timespec='seconds')


def milliseconds(text: str | None) -> int | None:
    """A time as Gitea writes it (2026-12-21T13:06:26Z, or with an offset), on the run's clock."""
    if not text:
        return None
    try:
        return int(datetime.datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp() * 1000)
    except ValueError:
        return None


# How many of a task's closed pull requests a result reads, the newest first: the ones merged in this run are
# among them unless the run alone merged more.
PULLS_READ = 1000
# Gitea is asked again after these many seconds when it does not answer at the end of a run.
PATIENCE = (2, 4, 8, 16, 30)


class Unreachable(Failure):
    """Gitea gave no answer that says what the team's repository holds."""


def paged(gitea: Gitea, path: str, limit: int = 500) -> list:
    return list(islice(page_items(gitea, path), limit))


def page_items(gitea: Gitea, path: str, *, strict: bool = False) -> Iterator[dict]:
    """Read Gitea's issues or pull requests a page at a time. A handoff needs the whole list: report a
    failed or repeated page without losing the pull requests already seen."""
    joiner = '&' if '?' in path else '?'
    seen = set()
    for page in count(1):
        status, batch = gitea.api('GET', f'{path}{joiner}limit=50&page={page}')
        if status != 200 or not isinstance(batch, list):
            if strict:
                raise Unreachable(f'Gitea could not list {path} (HTTP {status})')
            break
        if strict and len(batch) == 50:
            numbers = tuple(item['number'] for item in batch)
            if numbers in seen:
                raise Unreachable(f'Gitea repeated a page of {path}')
            seen.add(numbers)
        yield from batch
        if len(batch) < 50:
            break


def read_main(gitea: Gitea, base: str, patience: tuple[int, ...] | None = None) -> dict | None:
    """The team's main as Gitea names it; None when the repository has none. A Gitea that does not answer
    is asked again, after each of `patience` seconds (PATIENCE, when none are given), and is then
    Unreachable: no answer is not "no main"."""
    for wait in (*(PATIENCE if patience is None else patience), None):
        status, branch = gitea.api('GET', base + '/branches/main')
        if status == 200 and isinstance(branch, dict):
            return branch
        if status == 404:
            return None
        if status not in (0, 500, 502, 503, 504) or wait is None:
            break
        time.sleep(wait)
    raise Unreachable(f'Gitea at {gitea.url} did not answer' if status == 0 else
                      f'Gitea at {gitea.url} answered {status} for the team\'s main')


def repository_state(run: Run, gitea: Gitea, pinned: str | None = None,
                     patience: tuple[int, ...] | None = None) -> dict:
    """Where the team's main is, and its pull requests. `pinned` is the commit main was at when the run ended:
    that commit is the run's result, also when main has moved on since (a merge that came while the team was
    being stopped), which `moved` then names. Raises Unreachable when Gitea does not say."""
    spec = run.spec
    base = f'/repos/{spec["org"]}/{spec["repository"]}'
    state: dict = dict(url=f'{gitea.public_url}/{spec["org"]}/{spec["repository"]}', head=None, merged=[], open=[])
    branch = read_main(gitea, base, patience)
    if branch is not None:
        commit = branch.get('commit') or {}
        state['head'] = dict(commit=commit.get('id'), subject=str(commit.get('message') or '').split('\n', 1)[0],
                             at=commit.get('timestamp'))
    if pinned and state['head'] and state['head']['commit'] != pinned:
        status, commit = gitea.api('GET', f'{base}/git/commits/{pinned}')
        if status == 200 and isinstance(commit, dict):
            detail = commit.get('commit') or {}
            state['moved'] = state['head']['commit']
            state['head'] = dict(commit=pinned, subject=str(detail.get('message') or '').split('\n', 1)[0],
                                 at=(detail.get('committer') or {}).get('date'))
        elif status != 404:
            raise Unreachable(f'Gitea at {gitea.url} did not say what the run\'s last commit is (HTTP {status})')

    def entry(pull: dict) -> dict:
        return dict(number=pull.get('number'), title=pull.get('title'), author=(pull.get('user') or {}).get('login'),
                    branch=(pull.get('head') or {}).get('ref'))

    slack, until = (0 if gitea.managed else 60_000), run.until_ms()
    # The newest first: what this run merged is what was changed last, however many the task had before.
    earlier, closed = 0, paged(gitea, base + '/pulls?state=closed&sort=recentupdate', PULLS_READ)
    for pull in closed:
        if not pull.get('merged'):
            continue
        # What an earlier run of the task merged is its history, not this run's work; what a later one merged
        # (the result is read again after it) is that run's. The skill's own Gitea has this host's clock; one
        # of the user's may be a minute off.
        merged_at = milliseconds(pull.get('merged_at')) or 0
        if merged_at < spec.get('start_ms', 0) - slack:
            earlier += 1
        elif until is None or merged_at <= until + slack:
            state['merged'].append(dict(entry(pull), merged_at=pull.get('merged_at')))
    state['merged'].sort(key=lambda pull: pull.get('number') or 0)
    state['merged_earlier'] = earlier
    if len(closed) >= PULLS_READ:
        state['merged_earlier_more'] = True
    state['open'] = sorted((entry(pull) for pull in paged(gitea, base + '/pulls?state=open&sort=recentupdate')),
                           key=lambda pull: pull.get('number') or 0)
    state['open_issues'] = [dict(number=issue.get('number'), title=issue.get('title'))
                            for issue in paged(gitea, base + '/issues?state=open&type=issues')]
    return state


def board_notes(run: Run) -> list[dict]:
    """What the team wrote on the shared board during this run, oldest first (read from the task's database)."""
    database = run.task.database
    if not database.exists():
        return []
    try:
        connection = sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=10)
    except sqlite3.Error:
        return []
    try:
        until = run.until_ms()
        rows = connection.execute(
            'SELECT id, thread_id, type, content, ts_epoch FROM board_gists WHERE board_id = ? AND ts_epoch >= ? '
            f'AND ts_epoch <= ? AND {standing(connection)} ORDER BY id',
            (BOARD, run.spec['start_ms'] / 1000.0, 1e18 if until is None else until / 1000.0)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    return [dict(label=f'G{row[0]}', worker=row[1], type=row[2], text=row[3], at=when(row[4] * 1000)) for row in rows]


def worker_states(run: Run) -> list[dict]:
    """Each worker slot: the accounts it had, and how it ended."""
    workers = []
    for slot in run.slots:
        current = read_json(run.identities / slot / 'current.json') or {}
        retired = read_json(run.identities / slot / 'retired.json') or []
        generations = [path.parent.name for path in sorted((run.trajectories / slot).glob('*/manifest.json'))
                       if path.parent.name != 'shutdown']
        reason = current.get('unreplaced')
        workers.append(dict(
            worker=slot, account=current.get('username'), accounts=len({entry.get('username') for entry in retired}
                                                                      | {current.get('username')} - {None}),
            generations=len(generations), closed=bool(current.get('retired')),
            ended=CLOSED.get(reason, reason) if current.get('retired') else 'not started' if not current else 'open'))
    return workers


def agent_records(run: Run) -> list[dict]:
    """Each agent the run had, in the order of the bar's lines (bar.py): its account, the last CLAIM it made
    and the tokens its harness says it used."""
    return [dict(agent=row['agent'], name=row['name'], worker=row['slot'], claim=row.get('claim'), usage=row.get('usage'))
            for row in bar.agents(run) if row.get('generation')]


def export_chat(run: Run, chat_url: str, token: str, channel: str) -> int:
    """Keep what was said in the task channel; returns how many messages there were."""
    posts, page, users = [], 0, {}
    authorization = {'Authorization': 'Bearer ' + token}
    while True:
        status, body, _ = http('GET', f'{chat_url}/api/v4/channels/{channel}/posts?page={page}&per_page=200', None,
                               authorization, 60)
        if status != 200 or not isinstance(body, dict) or not body.get('order'):
            break
        posts += [body['posts'][identifier] for identifier in body['order']]
        if len(body['order']) < 200:
            break
        page += 1
    messages = []
    for post in sorted(posts, key=lambda post: post.get('create_at') or 0):
        if post.get('type') or post.get('delete_at'):
            continue
        author = post.get('user_id')
        if author not in users:
            status, user, _ = http('GET', f'{chat_url}/api/v4/users/{author}', None, authorization, 30)
            users[author] = user.get('username') if status == 200 and isinstance(user, dict) else author
        messages.append(dict(at=when(post.get('create_at')), author=users[author], message=post.get('message') or '',
                             reply_to=post.get('root_id') or None))
    write_json(run.dir / 'chat.json', messages, 0o600)
    return len(messages)


def deliver(run: Run, gitea: Gitea, head: str | None) -> dict:
    """Put the team's main where the user works: as the branch agensh/<task> of the repository the task
    started from, or as a checkout of the task's own."""
    spec, task = run.spec, run.task
    if head is None:
        return dict(kind='none', note="the team's repository has no main branch")
    try:
        admin = gitea.admin()
        record = task.record()
        source = bootstrap.where_now(record['source']) if record.get('source') else None
        if source:
            fetched = bootstrap.fetch_result(source, gitea.url, admin['username'], admin['token'], spec['org'],
                                             spec['repository'], task.name, head)
            delivery = dict(kind='branch', repository=source, **fetched)
            seed, notes = record.get('seed') or {}, [delivery.get('note')]
            if seed.get('mode') == 'history' and seed.get('base'):
                stat = run_command(['git', '-C', source, 'diff', '--shortstat', f'{seed["base"]}..{fetched["commit"]}'],
                                   env=bootstrap.git_environment(), check=False, timeout=300)
                delivery.update(base=seed['base'], changes=stat.stdout.strip() or 'no changes')
            elif seed.get('mode') == 'snapshot':
                name = fetched['ref'].removeprefix('refs/heads/')
                notes.append('The team started from a snapshot of the repository, so its main does not share the '
                             f"repository's history: compare the trees (git diff HEAD {name}).")
            if (record.get('source') or {}).get('lfs') and seed.get('base'):
                plain = bootstrap.lfs_plain_files(source, seed['base'], fetched['commit'])
                if plain:
                    notes.append(
                        f'{len(plain)} file(s) under paths that this repository keeps in Git LFS are plain files on '
                        f'the team\'s branch ({", ".join(plain[:5])}{", ..." if len(plain) > 5 else ""}): a team\'s '
                        'Git has no LFS. After you merge the branch, `git add --renormalize` them with Git LFS '
                        'installed, and commit.')
            if any(notes):
                delivery['note'] = ' '.join(filter(None, notes))
            return delivery
        checkout = bootstrap.checkout_result(task.checkout, gitea.url, admin['username'], admin['token'],
                                             spec['org'], spec['repository'], head)
        return dict(kind='checkout', **checkout)
    except Failure as error:
        # It is in Gitea, and is taken from there once Gitea answers, or what is wrong on this side (a disk that is full, a
        # repository that was moved or is locked) has been put right.
        return dict(kind='pending', note=f"not delivered yet (`agensh result {task.name}` tries again): {error}")


def elsewhere(run: Run, gitea: Gitea) -> str | None:
    """Why `gitea`, the one tasks go to now, does not have the run's repository: its task is in another
    (`agensh gitea use` since). None when it is the task's Gitea."""
    try:
        other = gitea.other_than(run.task.record().get('gitea'))
    except Failure:
        return None
    return f'the repository of task {run.spec["task"]} is not in this Gitea: {other}' if other else None


def collect(run: Run, gitea: Gitea, state: str, reason: str, chat: dict | None = None,
            pinned: str | None = None, patience: tuple[int, ...] | None = None,
            accounts_open: list[str] | None = None) -> dict:
    """The run's result, written to <run>/result.json and result.md. `pinned` is the commit the team's main
    was at when the run ended (none: main as it is now). When Gitea does not say what the repository holds
    (it does not answer, or the task is in another Gitea than tasks go to now), the result says so and its
    delivery is `pending`: `collect_again` reads and delivers it later, and closes the `accounts_open`,
    the accounts of the run that could not be closed in Gitea when it ended."""
    spec = run.spec
    result: dict = dict(task=spec['task'], run=run.name, state=state, reason=reason, harness=spec['harness'],
                        started=when(spec.get('start_ms')), ended=datetime.datetime.now(datetime.timezone.utc)
                        .isoformat(timespec='seconds'), request=str(run.request_file))
    if pinned:
        result['pinned'] = pinned
    if accounts_open:
        result['accounts_open'] = sorted(accounts_open)
    try:
        other = elsewhere(run, gitea)
        if other:
            raise Unreachable(other)
        record = run.task.record()
        # A start that got no organization of its own has no repository: one of that name is somebody else's.
        result['repository'] = (repository_state(run, gitea, pinned, patience)
                                if record.get('provisioned') or record.get('org_claimed') else {})
    except Exception as error:  # a result without the repository's state still says how the run ended
        result['repository'] = unread_repository(run, gitea, error)
    if result['repository'].get('error'):
        result['delivery'] = dict(kind='pending', note='not delivered yet: the team\'s repository could not be read '
                                  f'when the run ended. `agensh result {spec["task"]}` reads it again.')
    else:
        result['delivery'] = deliver(run, gitea, (result['repository'].get('head') or {}).get('commit'))
    result['workers'] = worker_states(run)
    try:
        result['agents'] = agent_records(run)
    except Exception as error:  # what the agents claimed and used is beside the result, not part of it
        log(f'WARNING: the agents\' claims and token use were not read: {type(error).__name__}: {error}')
    result['notes'] = board_notes(run)
    if chat:
        try:
            result['chat_messages'] = export_chat(run, chat['url'], chat['token'], chat['channel'])
        except Exception as error:
            log(f'WARNING: the chat was not exported: {type(error).__name__}: {error}')
    result['gitea'] = dict(url=gitea.public_url, organization=spec['org'])
    result['files'] = dict(run=str(run.dir), result=str(run.result_text), trajectories=str(run.trajectories),
                           logs=str(run.logs))
    write_json(run.result_file, result, 0o644)
    write_text(run.result_text, render(result), 0o644)
    return result


def unread_repository(run: Run, gitea: Gitea, error: Exception) -> dict:
    spec = run.spec
    # Where the repository is, when it is this Gitea's: of another Gitea's, only what the error says.
    url = None if elsewhere(run, gitea) else f'{gitea.public_url}/{spec["org"]}/{spec["repository"]}'
    return dict(url=url, head=None, merged=[], open=[], open_issues=[],
                error=str(error) if isinstance(error, Failure) else f'{type(error).__name__}: {error}')


def collect_again(run: Run, gitea: Gitea) -> dict | None:
    """The result of a run that has ended, with what could not be done as the run ended done now: its
    repository read and delivered (its delivery is `pending`), and the accounts of the run that were still
    open closed (`accounts_open`). The result as it is when Gitea still does not answer, and when `gitea`,
    the one tasks go to now, is not the task's: another Gitea has no such repository, and to ask it would
    turn a result that waits into one that says there is none."""
    result = load(run)
    if result is None or not ((result.get('delivery') or {}).get('kind') == 'pending' or result.get('accounts_open')):
        return result
    other = elsewhere(run, gitea)
    if other:
        log(f'the result of {run.name} is not collected yet: {other}')
        return result
    with (run.dir / 'result.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = load(run) or result
        pending = (result.get('delivery') or {}).get('kind') == 'pending'
        if not (pending or result.get('accounts_open')) or not gitea.running():
            return result
        if result.get('accounts_open'):
            from .team import close_accounts
            left = close_accounts(run, gitea)
            if left:
                result['accounts_open'] = sorted(left)
            else:
                result.pop('accounts_open')
                result['workers'] = worker_states(run)
        if pending:
            try:
                repository = repository_state(run, gitea, result.get('pinned'), patience=())
                result['repository'] = repository
                result['delivery'] = deliver(run, gitea, (repository.get('head') or {}).get('commit'))
            except Exception as error:
                log(f'the repository of {run.name} still cannot be read: {error}')
        write_json(run.result_file, result, 0o644)
        write_text(run.result_text, render(result), 0o644)
    return result


def render(result: dict) -> str:
    """The result, to read."""
    repository, delivery = result.get('repository') or {}, result.get('delivery') or {}
    lines = [f'# Agensh task {result["task"]}: {result["state"]}', '',
             f'- Run `{result["run"]}` with {result["harness"]} workers, {result.get("started")} to {result.get("ended")}.',
             f'- How it ended: {result["reason"]}']
    head = repository.get('head') or {}
    if head.get('commit'):
        lines.append(f'- The team\'s `main` is at `{head["commit"][:12]}` ({bar.clean(head.get("subject"))}).')
    elif repository.get('error'):
        lines.append(f"- The team's repository could not be read when the run ended: {repository['error']}. "
                     'What the team merged is still there.')
    else:
        lines.append("- The team's repository has no commit on `main`.")
    if repository.get('moved'):
        lines.append(f'- `main` moved on to `{repository["moved"][:12]}` while the run was being ended: that is '
                     'not part of the result.')
    if delivery.get('kind') == 'branch':
        name = delivery['ref'].removeprefix('refs/heads/')
        lines.append(f'- It is in `{delivery["repository"]}` as `{name}`'
                     + (f' ({delivery["changes"]} since `{delivery["base"][:12]}`)' if delivery.get('changes') else '')
                     + '; the working tree was not touched.')
    elif delivery.get('kind') == 'checkout':
        lines.append(f'- A checkout of it is at `{delivery["path"]}`.')
    if delivery.get('note'):
        lines.append(f'- Note: {delivery["note"]}')
    if repository.get('url'):
        lines.append(f'- In Gitea: {repository["url"]} (sign in as the administrator: `agensh gitea status`).')
    if result.get('accounts_open'):
        lines.append(f'- {len(result["accounts_open"])} account(s) of the run could not be closed in Gitea when it '
                     f'ended and are still active there ({", ".join(result["accounts_open"][:8])}'
                     f'{", ..." if len(result["accounts_open"]) > 8 else ""}): `agensh result {result["task"]}` '
                     'closes them once Gitea answers.')
    lines += ['', '## Workers', '']
    for worker in result.get('workers') or []:
        lines.append(f'- `{worker["worker"]}`: {worker["ended"]}; {worker["generations"]} session(s), '
                     f'{worker["accounts"]} account(s)')
    agents = result.get('agents') or []
    if agents:
        lines += ['', '## Agents', '']
        for agent in agents:
            used = bar.used(agent.get('usage'), ', ')
            lines.append(f'- `{agent["name"]}`: ' + (f'claimed last: {bar.clean(agent["claim"])}' if agent.get('claim') else 'claimed nothing')
                         + (f' ({used})' if used else ''))
        team, cached = bar.used(bar.total(agents), ', '), bar.cached(bar.total(agents))
        if team:
            lines.append(f'- The team: {team}{f"; {cached}" if cached else ""} (the tokens of its model calls, as the harness '
                         'reports them; the input counts what was read from the cache and written to it)')
    merged, still_open = repository.get('merged') or [], repository.get('open') or []
    lines += ['', f'## Pull requests merged in this run ({len(merged)})', '']
    lines += [f'- #{pull["number"]} {bar.clean(pull["title"])} ({pull["author"]})' for pull in merged] or ['- none']
    if repository.get('merged_earlier'):
        lines.append(f'- ({"at least " if repository.get("merged_earlier_more") else ""}{repository["merged_earlier"]} '
                     'more were merged in earlier runs of the task)')
    if still_open:
        lines += ['', f'## Pull requests left open ({len(still_open)})', '']
        lines += [f'- #{pull["number"]} {bar.clean(pull["title"])} ({pull["author"]}, branch `{pull["branch"]}`)'
                  for pull in still_open]
    if repository.get('open_issues'):
        lines += ['', f'## Issues left open ({len(repository["open_issues"])})', '']
        lines += [f'- #{issue["number"]} {bar.clean(issue["title"])}' for issue in repository['open_issues']]
    notes = [note for note in result.get('notes') or [] if note['type'] in NOTE_TYPES]
    lines += ['', f'## What the team recorded on the shared board ({len(notes)} notes'
              + (f', the last {NOTES_SHOWN} shown' if len(notes) > NOTES_SHOWN else '') + ')', '']
    lines += [f'- {note["label"]} {note["type"]} ({note["worker"]}): {bar.clean(note["text"])}'
              for note in notes[-NOTES_SHOWN:]] or ['- nothing']
    files = result.get('files') or {}
    lines += ['', '## Files', '', f'- The request: `{result.get("request")}`',
              f'- Every worker session\'s archive: `{files.get("trajectories")}`', f'- Logs: `{files.get("logs")}`', '']
    return '\n'.join(lines)


def load(run: Run) -> dict | None:
    result = read_json(run.result_file)
    return result if isinstance(result, dict) else None


def brief(result: dict) -> str:
    """The result as `agensh wait` and `agensh result` print it."""
    return render(result) + '\n' + json.dumps(dict(state=result['state'], delivery=result.get('delivery'),
                                                   repository=(result.get('repository') or {}).get('url'))) + '\n'
