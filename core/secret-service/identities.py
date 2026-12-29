"""Worker account lifecycle, through the services' public APIs.

A slot of the team has one account at a time. When its worker retires, the worker says whether it can name
work that is still to be done and that no peer has claimed: if it can, the account is retired and a
replacement is provisioned and woken with the kickoff; if it cannot, the account is retired and the slot is
closed, and nobody takes its place. In a run whose pack has it so, a worker is replaced whatever it says (REPLACE_RETIRED)."""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from run_control import admitted, refresh_allowed


SCOPES = ['read:repository', 'write:repository', 'write:issue', 'write:user', 'read:notification']
PUBLIC_KEYS = ('worker', 'username', 'gitea_id', 'mattermost_id')

# The kickoff the run's skills wrote for the workers (skills/infra/config.py export_prompts), and the worker
# skill's own, for a run whose skills have written none.
KICKOFF_FILE = Path(os.environ.get('KICKOFF_FILE') or '/nonexistent/kickoff.txt')
# What the kickoff carries of the request, as the launcher gave it to the first workers (the whole request,
# or its beginning and where the rest is): a replacement's kickoff carries the same.
KICKOFF_BRIEF_FILE = Path(os.environ.get('KICKOFF_BRIEF_FILE') or '/nonexistent/kickoff_brief.md')
DEFAULT_KICKOFF = 'New task. ${TASK_BRIEF}\n'
# Whether the run has a peer's direct message, and a post that mentions a worker, interrupt the worker's turn, and
# none of them be lost (`interrupt`).
DIRECT_MESSAGES = os.environ.get('DIRECT_MESSAGES')
# Which worker that retires is replaced: one that names more work to do (`more_work`); every one (`always`: the
# pack's `replace_retired`, skills/infra/config.py); or also one that names none while another slot is open
# (`adaptive`: the adaptive team size, whose check of the claims says instead when a slot closes). And within how
# many seconds of its kickoff a replacement must retire, under the last two, not to be replaced again.
REPLACE_RETIRED = os.environ.get('REPLACE_RETIRED') or 'more_work'
QUICK_RETIREMENT_SECONDS = int(os.environ.get('QUICK_RETIREMENT_SECONDS') or (600 if REPLACE_RETIRED == 'adaptive' else 0))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect fails and is not followed: the administrator's token is for the team's Gitea alone."""

    def redirect_request(self, *_arguments):
        return None


# The team's services are on this host unless the user's Gitea is elsewhere: a request to this host goes
# direct, whatever proxy the user's environment names.
LOCAL = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
ELSEWHERE = urllib.request.build_opener(NoRedirect)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        temporary.chmod(0o600)
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def request(method, url, payload=None, authorization=None, missing=False):
    headers = {'Content-Type': 'application/json'}
    if authorization:
        headers['Authorization'] = authorization
    req = urllib.request.Request(url, json.dumps(payload).encode() if payload is not None else None,
                                 headers, method=method)
    local = urllib.parse.urlsplit(url).hostname in ('127.0.0.1', 'localhost', '::1')
    try:
        with (LOCAL if local else ELSEWHERE).open(req, timeout=30) as response:
            body = response.read()
            return (json.loads(body) if body else None), response.headers
    except urllib.error.HTTPError as error:
        if missing and error.code == 404:
            return None, {}
        raise RuntimeError(f'account API {method} {req.host}{req.selector} returned {error.code}') from None


def basic(username, password):
    return 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode()


class Identities:
    def __init__(self, tokens, root, workers):
        self.tokens, self.root = Path(tokens), Path(root)
        self.workers = set(workers)
        self.locks = {worker: threading.Lock() for worker in self.workers}
        self.admitting = threading.Lock()
        self.git_host = os.environ['GITEA_HOST'].rstrip('/')
        self.mm_host = os.environ['MATTERMOST_HOST'].rstrip('/')
        self.org = os.environ['GITEA_ORG']
        for worker in sorted(self.workers):
            self._record(worker)

    def _record(self, worker, **more):
        """The slot's first account, as the launcher made it."""
        directory = self.root / worker
        if (directory / 'current.json').is_file():
            return
        git_token = (self.tokens / f'agent-{worker}.token').read_text().strip()
        mm_token = (self.tokens / f'agent-{worker}-mm.token').read_text().strip()
        git_user, _ = request('GET', self.git_host + '/api/v1/user', authorization='token ' + git_token)
        mm_user, _ = request('GET', self.mm_host + '/api/v4/users/me', authorization='Bearer ' + mm_token)
        save(directory / 'current.json', dict(worker=worker, username=worker,
            gitea_id=git_user['id'], mattermost_id=mm_user['id'], gitea_token=git_token,
            mattermost_token=mm_token, password=(self.tokens / f'agent-{worker}.password').read_text().strip(),
            completed_resets=[], **more))

    def admit(self, worker):
        """A worker that is added while the team works. What was said in the chat before is not news to it: its
        kickoff has what the user told the team, and the board the rest."""
        with self.admitting:
            self._record(worker, wake_created_at=int(time.time() * 1000))
            self.locks.setdefault(worker, threading.Lock())
            self.workers = self.workers | {worker}

    def current(self, worker):
        if worker not in self.workers:
            raise KeyError(worker)
        return json.loads((self.root / worker / 'current.json').read_text())

    def _settle_pending(self, worker, old):
        """Remove the record of a rotation that finished: the service saved the replacement and stopped before
        it removed the record, which would otherwise hold every later rotation of the slot."""
        pending_path = self.root / worker / 'pending.json'
        if pending_path.is_file():
            pending = json.loads(pending_path.read_text())
            if pending.get('turn_id') in old['completed_resets'] and pending.get('username') == old.get('username'):
                pending_path.unlink()

    def rotate(self, worker, turn_id, replace=True):
        """The slot's account after its generation `turn_id` ended. `replace` is the retiring worker's answer
        to whether anything is left to do: without it the slot is closed instead of refilled."""
        if worker not in self.workers:
            raise KeyError(worker)
        with self.locks[worker]:
            old = self.current(worker)
            self._settle_pending(worker, old)
            if old.get('retired'):
                return old
            # A replacement already provisioned for this ended turn keeps the admission it got before the
            # cutoff, so a retried rotation after the cutoff wakes it instead of retiring it.
            readmitted = turn_id in old['completed_resets'] and admitted(old)
            if (turn_id in old['completed_resets']
                    and old.get('wake_turn_id') == old['completed_resets'][-1]
                    and old.get('wake_created_at') and readmitted):
                return old
            directory = self.root / worker
            pending_path = directory / 'pending.json'
            git, mm = self._clients()
            # The end of the account's generation, and no rotation of it already under way.
            fresh = turn_id not in old['completed_resets'] and not pending_path.exists()

            # A skill terminated this account (terminate): its generation's end closes the slot, which
            # nothing reopens.
            if old.get('terminating') and fresh:
                return self._close(old, turn_id, git, mm, unreplaced='terminated', terminated=old['terminating'])

            unreplaced = self._unreplaced(old, replace)
            if unreplaced and fresh:
                return self._close(old, turn_id, git, mm, unreplaced=unreplaced)

            if not readmitted and not refresh_allowed() and not pending_path.exists():
                return self._close(old, turn_id, git, mm, unreplaced='refresh_cutoff')

            if turn_id in old['completed_resets']:
                return self._wake(old, mm)

            if pending_path.is_file():
                pending = json.loads(pending_path.read_text())
                if pending['turn_id'] != turn_id:
                    raise RuntimeError('an earlier account rotation must finish before a new one')
            else:
                pending = dict(self._memberships(old, git, mm), turn_id=turn_id)
            return self._provision(old, pending, git, mm, retire_old=True)

    def _unreplaced(self, old, more_work):
        """Why nobody takes the place of a worker that retires, by the run's rule (REPLACE_RETIRED); None when it is
        replaced. Under `adaptive` the last word that nothing is left, with no other slot open, ends the run."""
        woken = old.get('wake_created_at') if old['completed_resets'] else None
        quick = woken and time.time() * 1000 - woken < QUICK_RETIREMENT_SECONDS * 1000
        if REPLACE_RETIRED == 'always':
            return 'quick_retirement' if quick else None
        if more_work or (REPLACE_RETIRED == 'adaptive' and not quick and any(
                not self.current(worker).get('retired') for worker in self.workers - {old['worker']})):
            return None
        return 'no_more_work'

    def terminate(self, worker, username, reason='', cancel=False):
        """Mark the slot's current account `username` (in its record) so that the end of its generation retires
        it without a replacement (rotate); with `cancel`, take the mark back. False when the slot no longer
        has that account, it is retired already, or a rotation of it is under way (which replaces it anyway)."""
        if worker not in self.workers:
            raise KeyError(worker)
        with self.locks[worker]:
            old = self.current(worker)
            self._settle_pending(worker, old)
            if (old.get('retired') or old['username'] != username
                    or (self.root / worker / 'pending.json').exists()):
                return False
            if cancel:
                if 'terminating' not in old:
                    return False
                save(self.root / worker / 'current.json', {k: v for k, v in old.items() if k != 'terminating'})
                return True
            save(self.root / worker / 'current.json', dict(old, terminating=dict(
                reason=str(reason)[:500], at_ms=int(time.time() * 1000))))
            return True

    def close(self, worker, reason='run_end'):
        """Retire the slot's account without a replacement, whatever its generation does: the run is over.
        False when the slot was closed already."""
        if worker not in self.workers:
            raise KeyError(worker)
        with self.locks[worker]:
            old = self.current(worker)
            if old.get('retired'):
                # A close that failed after it had retired the slot's account (a request that was not
                # answered) left what was being made to replace it: asked again, it goes on with that.
                if (self.root / worker / 'pending.json').is_file():
                    self._drop_pending(worker, *self._clients())
                return False
            git, mm = self._clients()
            self._close(old, f'close-{len(old["completed_resets"])}', git, mm, unreplaced=reason)
            self._drop_pending(worker, git, mm)
            return True

    def _drop_pending(self, worker, git, mm):
        """A replacement that was being made for the slot when it is closed (its account was created in one
        service, and the rotation failed before it was the slot's): what there is of it is retired with the
        slot, so that no account of the run stays active after it."""
        path = self.root / worker / 'pending.json'
        if not path.is_file():
            return
        pending = json.loads(path.read_text())
        username = pending.get('username')
        if username:
            user = git('GET', '/users/' + username, missing=True)
            chat = mm('GET', '/users/username/' + username, missing=True)
            if user is not None or chat is not None:
                self._retire(dict(worker=worker, username=username, password=pending.get('password', ''),
                                  gitea_id=user and user['id'], mattermost_id=chat and chat['id']), git, mm)
        path.unlink(missing_ok=True)

    def _close(self, old, turn_id, git, mm, **fields):
        """Retire the slot's account at the end of generation `turn_id`, with no replacement: the slot's record
        says so with `fields` (why it is not replaced)."""
        self._retire(old, git, mm)
        ended = dict({k: v for k, v in old.items() if k != 'terminating'}, retired=True,
                     completed_resets=old['completed_resets'] + [turn_id], **self._late_messages(old, mm), **fields)
        save(self.root / old['worker'] / 'current.json', ended)
        return ended

    def _clients(self):
        git_auth = 'token ' + (self.tokens / 'admin.token').read_text().strip()

        def git(method, path, payload=None, missing=False):
            return request(method, self.git_host + '/api/v1' + path, payload, git_auth, missing)[0]

        _, login_headers = request('POST', self.mm_host + '/api/v4/users/login',
            dict(login_id=os.environ['MATTERMOST_ADMIN_USER'], password=os.environ['MATTERMOST_ADMIN_PASSWORD']))
        mm_auth = 'Bearer ' + login_headers['Token']

        def mm(method, path, payload=None, missing=False):
            return request(method, self.mm_host + '/api/v4' + path, payload, mm_auth, missing)[0]
        return git, mm

    def _memberships(self, identity, git, mm):
        """The account's Gitea teams and Mattermost teams and channels, which its replacement joins."""
        teams = []
        page = 1
        while True:
            candidates = git('GET', f'/orgs/{self.org}/teams?limit=50&page={page}')
            for team in candidates:
                member_page = 1
                members = []
                while True:
                    batch = git('GET', f'/teams/{team["id"]}/members?limit=50&page={member_page}')
                    members.extend(batch)
                    if len(batch) < 50:
                        break
                    member_page += 1
                if any(member['id'] == identity['gitea_id'] for member in members):
                    teams.append(team['id'])
            if len(candidates) < 50:
                break
            page += 1
        mm_teams = mm('GET', f'/users/{identity["mattermost_id"]}/teams')
        channels = {}
        for team in mm_teams:
            for channel in mm('GET', f'/users/{identity["mattermost_id"]}/teams/{team["id"]}/channels'):
                if channel['type'] in ('O', 'P') and not channel.get('delete_at'):
                    channels[channel['id']] = channel
        return dict(git_teams=teams, mm_teams=[team['id'] for team in mm_teams], channels=list(channels))

    def _provision(self, old, pending, git, mm, retire_old):
        """A new account for the slot (pending: its turn and memberships), then, before the cutoff, its
        wake; the old account is retired first unless it already is."""
        worker, turn_id = old['worker'], pending['turn_id']
        directory = self.root / worker
        pending_path = directory / 'pending.json'
        if 'username' not in pending:
            # The password's end is for a Gitea that asks for every kind of character in one.
            pending = dict(pending, username=worker[:25] + '-s' + hashlib.sha256(turn_id.encode()).hexdigest()[:10],
                           password=secrets.token_hex(24) + '-Aa1')
            save(pending_path, pending)
        username, password = pending['username'], pending['password']
        user = git('GET', '/users/' + username, missing=True)
        if user is None:
            user = git('POST', '/admin/users', dict(username=username, password=password,
                email=username + '@agensh.local', must_change_password=False))
        git('PATCH', '/admin/users/' + username, dict(source_id=0, login_name=username,
            password=password, must_change_password=False, max_repo_creation=0,
            allow_create_organization=False, allow_git_hook=False))
        for team in pending['git_teams']:
            git('PUT', f'/teams/{team}/members/{username}')
        user_auth = basic(username, password)
        prior, _ = request('GET', self.git_host + f'/api/v1/users/{username}/tokens', authorization=user_auth)
        for token in prior:
            request('DELETE', self.git_host + f'/api/v1/users/{username}/tokens/{token["id"]}', authorization=user_auth)
        token, _ = request('POST', self.git_host + f'/api/v1/users/{username}/tokens',
                           dict(name='agensh-agent', scopes=SCOPES), user_auth)
        mm_user = mm('GET', '/users/username/' + username, missing=True)
        if mm_user is None:
            mm_user = mm('POST', '/users', dict(username=username, password=password, email=username + '@agensh.local'))
        for team in pending['mm_teams']:
            mm('POST', f'/teams/{team}/members', dict(team_id=team, user_id=mm_user['id']))
        for channel in pending['channels']:
            mm('POST', f'/channels/{channel}/members', dict(user_id=mm_user['id']))
        _, headers = request('POST', self.mm_host + '/api/v4/users/login', dict(login_id=username, password=password))
        replacement = dict(worker=worker, username=username, gitea_id=user['id'], mattermost_id=mm_user['id'],
            password=password, gitea_token=token['sha1'], mattermost_token=headers['Token'],
            completed_resets=old['completed_resets'] + [turn_id])

        # Revoke old credentials before disabling the account. Keep the old
        # authorship rows intact so PR and message history remains auditable.
        if retire_old:
            self._retire(old, git, mm)
            replacement.update(self._late_messages(old, mm))
        # Provisioning may cross the cutoff. Never wake the replacement
        # afterwards, and revoke an account provisioned during that race.
        decided_ms = int(time.time() * 1000)
        if not refresh_allowed(now_ms=decided_ms):
            self._retire(replacement, git, mm)
            # As a slot that was closed at the cutoff is recorded (close): the run's result says how it ended.
            replacement = dict({key: value for key, value in old.items() if key != 'terminating'}, retired=True,
                               unreplaced='refresh_cutoff', completed_resets=replacement['completed_resets'],
                               late_messages=replacement.get('late_messages', []))
        else:
            # Admitted before the cutoff: the bridge starts its session even if it connects after it.
            replacement['admitted_at_ms'] = decided_ms
        save(directory / 'current.json', replacement)
        pending_path.unlink()
        return replacement if replacement.get('retired') else self._wake(replacement, mm)

    def _retire(self, identity, git, mm):
        username = identity['username']
        # An account that was being made may not be in Gitea yet (_drop_pending).
        previous = git('GET', '/users/' + username, missing=True)
        if previous is not None:
            if not previous.get('prohibit_login'):
                auth = basic(username, identity['password'])
                tokens, _ = request('GET', self.git_host + f'/api/v1/users/{username}/tokens', authorization=auth)
                for token in tokens:
                    request('DELETE', self.git_host + f'/api/v1/users/{username}/tokens/{token["id"]}', authorization=auth)
            git('PATCH', '/admin/users/' + username, dict(source_id=0, login_name=username,
                active=False, prohibit_login=True, max_repo_creation=0))
            git('DELETE', f'/orgs/{self.org}/members/{username}', missing=True)
        if identity['mattermost_id'] is not None:
            for team in mm('GET', f'/users/{identity["mattermost_id"]}/teams'):
                mm('DELETE', f'/teams/{team["id"]}/members/{identity["mattermost_id"]}', missing=True)
            mm('DELETE', '/users/' + identity['mattermost_id'])
        history_path = self.root / identity['worker'] / 'retired.json'
        history = json.loads(history_path.read_text()) if history_path.is_file() else []
        if not any(record['username'] == username for record in history):
            history.append({key: identity[key] for key in PUBLIC_KEYS})
        save(history_path, history)

    def _late_messages(self, old, mm):
        """What was written to an account in the ten minutes before it was retired, or with an @ in the channels, for
        the slot's router, which knows what of it is for the worker: the account's own may not have heard of the
        last of it. And from when on the next account reads the channels itself: a second is read by both."""
        if DIRECT_MESSAGES != 'interrupt' or old['mattermost_id'] is None:
            return {}
        read_at, admin, late, names = int(time.time() * 1000), mm('GET', '/users/me')['id'], [], {}
        since = max(read_at - 600_000, old.get('wake_created_at') or 0)

        def name(user):
            names[user] = names.get(user) or mm('GET', f'/users/{user}')['username']
            return names[user]

        # A retired account is in no channel any more: those are looked for where the administrator is.
        channels = {channel['id']: channel for channel in mm('GET', '/users/me/channels') if channel['type'] != 'D'}
        try:
            channels.update((channel['id'], channel) for channel in mm('GET', f'/users/{old["mattermost_id"]}/channels') or [])
        except ValueError:
            pass        # an account that is in no channel (nobody has written to it): the chat's answer is no JSON then
        for channel in channels.values():
            direct = channel['type'] == 'D'
            for post in mm('GET', f'/channels/{channel["id"]}/posts?since={since}')['posts'].values():
                author = post['user_id']
                if (post['create_at'] < since or post.get('delete_at') or post.get('type') or author == old['mattermost_id']
                        or ((author == admin and (post.get('props') or {}).get('agensh_run')) if direct
                            else '@' not in post['message'])):
                    continue
                root = None if direct or not post.get('root_id') else mm('GET', f'/posts/{post["root_id"]}', missing=True)
                late.append(dict(
                    sender=name(author), to=old['username'], root=root and dict(author=name(root['user_id']), message=root['message']),
                    channel={'channel_' + key: channel[key] for key in ('type', 'name', 'display_name')},
                    post={key: post.get(key) for key in ('id', 'create_at', 'user_id', 'channel_id', 'message', 'root_id', 'props')}))
        return dict(late_messages=sorted(late, key=lambda message: message['post']['create_at']), late_read_at=read_at - 1000)

    def unread(self, worker, posts):
        """Tell the user, in the chat, of posts that mention a worker whose slot was closed before it read them."""
        account, (_, mm) = self.current(worker)['username'], self._clients()
        for identifier in posts:
            post = mm('GET', '/posts/' + identifier, missing=True)
            if post is not None:
                mm('POST', '/posts', dict(channel_id=post['channel_id'], root_id=post.get('root_id') or post['id'],
                    message=f'@{account} has retired without having read this, and nobody takes its place.',
                    props=dict(agensh_run=True)))

    def _wake(self, identity, mm):
        """Wake a replacement as the launcher woke the first workers: a direct message with the kickoff the
        run's skills wrote (${TASK_BRIEF} is the request as the launcher recorded it), read by the normal
        Mattermost listener."""
        turn_id = identity['completed_resets'][-1]
        read_at = identity.get('late_read_at') or int(time.time() * 1000)
        brief = KICKOFF_BRIEF_FILE.read_text(encoding='utf-8') if KICKOFF_BRIEF_FILE.is_file() else ''
        if not brief.strip():
            raise RuntimeError(f'the request must be recorded in {KICKOFF_BRIEF_FILE} before a worker is woken')
        kickoff = KICKOFF_FILE.read_text(encoding='utf-8') if KICKOFF_FILE.is_file() else DEFAULT_KICKOFF
        message = kickoff.replace('${TASK_BRIEF}', brief.rstrip('\n')).rstrip('\n')
        admin = mm('GET', '/users/me')
        channel = mm('POST', '/channels/direct', [admin['id'], identity['mattermost_id']])
        posts = mm('GET', f'/channels/{channel["id"]}/posts?per_page=60')
        # Recover an accepted POST whose response or local save was lost.
        # Each account has its own DM, so a retried rotation must not wake it twice.
        post = next((p for p in posts['posts'].values()
                     if p['user_id'] == admin['id'] and
                     p.get('props', {}).get('agensh_restart_turn') == turn_id), None)
        if post is None:
            post = mm('POST', '/posts', dict(channel_id=channel['id'], message=message,
                       props=dict(agensh_restart_turn=turn_id, agensh_run=True)))
        # What was posted after the request was read, a message of the user's above all, is not in it.
        identity = dict(identity, wake_turn_id=turn_id, wake_post_id=post['id'],
                        wake_created_at=min(read_at, post['create_at']))
        save(self.root / identity['worker'] / 'current.json', identity)
        return identity
