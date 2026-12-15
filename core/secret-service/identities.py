"""Worker account lifecycle using the unmodified services' public APIs."""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import tarfile
import threading
import time
import urllib.error
import urllib.request
from run_control import admitted, refresh_allowed


SCOPES = ['read:repository', 'write:repository', 'write:issue', 'write:user', 'read:notification']
PUBLIC_KEYS = ('worker', 'username', 'gitea_id', 'mattermost_id')
# A replacement that retires within this time of its kickoff is not replaced again.
# Default 0 keeps quick retirement off (ProgramBench); DeepSWE sets QUICK_RETIREMENT_SECONDS=600.
QUICK_RETIREMENT_SECONDS = 0
# Every runner opens the task as the first issue of the team's repository; its body is the kickoff.
TASK_ISSUE = 1
# The Mattermost plugin that refuses messages to retired accounts, as the image's build packed it.
PLUGIN_BUNDLE = Path('/app/retired-accounts.tar.gz')


# The kickoff the run's skills wrote for the workers (skills/infra/config.py export_prompts), and the worker
# skill's own, for a stack whose skills have written none.
KICKOFF_FILE = Path(os.environ.get('KICKOFF_FILE', '/opt/skills/prompts/kickoff.txt'))
# The task's brief as the runner gave it; issue #1 holds it too, but any worker can edit that.
TASK_BRIEF_FILE = Path(os.environ.get('TASK_BRIEF_FILE', '/run/agensh/control/task_brief.md'))
DEFAULT_KICKOFF = 'New task. ${TASK_BRIEF}\n'


def task_repository():
    """The team's repository that holds the task issue: the first of REPOS, as bootstrap creates them."""
    return (os.environ.get('REPOS') or 'main').split(',')[0].strip() or 'main'


def quick_retirement_seconds():
    value = os.environ.get('QUICK_RETIREMENT_SECONDS', '').strip()
    if not value:
        return QUICK_RETIREMENT_SECONDS
    if not value.isdigit():
        raise ValueError(f'QUICK_RETIREMENT_SECONDS must be a whole number of seconds, not {value!r}')
    return int(value)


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
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            body = response.read()
            return (json.loads(body) if body else None), response.headers
    except urllib.error.HTTPError as error:
        if missing and error.code == 404:
            return None, {}
        raise RuntimeError(f'account API {method} {req.host}{req.selector} returned {error.code}') from None


def basic(username, password):
    return 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode()


def plugin_manifest(bundle):
    """The id and version in the bundle's own plugin.json, so neither is repeated here."""
    with tarfile.open(bundle) as archive:
        for member in archive:
            if member.name.removeprefix('./') == 'plugin.json':
                manifest = json.load(archive.extractfile(member))
                return manifest['id'], manifest['version']
    raise RuntimeError(f'{bundle} holds no plugin.json')


def plugin_upload(bundle, boundary):
    """The multipart body Mattermost's plugin upload takes: the bundle, and force as a form field
    (it is ignored in the URL), so a bundle with an installed plugin's id replaces it."""
    return (f'--{boundary}\r\nContent-Disposition: form-data; name="plugin"; filename="{bundle.name}"\r\n'
            'Content-Type: application/gzip\r\n\r\n').encode() + bundle.read_bytes() + (
            f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="force"\r\n\r\ntrue'
            f'\r\n--{boundary}--\r\n').encode()


class Identities:
    def __init__(self, tokens, root, workers):
        self.tokens, self.root = Path(tokens), Path(root)
        self.workers = set(workers)
        self.locks = {worker: threading.Lock() for worker in self.workers}
        self.git_host = os.environ['GITEA_HOST'].rstrip('/')
        self.mm_host = os.environ['MATTERMOST_HOST'].rstrip('/')
        self.org = os.environ['GITEA_ORG']
        self.repository = task_repository()
        self._install_message_guard()
        for worker in sorted(self.workers):
            directory = self.root / worker
            if (directory / 'current.json').is_file():
                continue
            git_token = (self.tokens / f'agent-{worker}.token').read_text().strip()
            mm_token = (self.tokens / f'agent-{worker}-mm.token').read_text().strip()
            git_user, _ = request('GET', self.git_host + '/api/v1/user', authorization='token ' + git_token)
            mm_user, _ = request('GET', self.mm_host + '/api/v4/users/me', authorization='Bearer ' + mm_token)
            save(directory / 'current.json', dict(worker=worker, username=worker,
                gitea_id=git_user['id'], mattermost_id=mm_user['id'], gitea_token=git_token,
                mattermost_token=mm_token, password=(self.tokens / f'agent-{worker}.password').read_text().strip(),
                completed_resets=[]))

    def _install_message_guard(self):
        _, headers = request('POST', self.mm_host + '/api/v4/users/login',
            dict(login_id=os.environ['MATTERMOST_ADMIN_USER'], password=os.environ['MATTERMOST_ADMIN_PASSWORD']))
        authorization = 'Bearer ' + headers['Token']
        name, version = plugin_manifest(PLUGIN_BUNDLE)
        plugins, _ = request('GET', self.mm_host + '/api/v4/plugins', authorization=authorization)
        if any(plugin['id'] == name and plugin['version'] == version for plugin in plugins.get('active', [])):
            return
        boundary = 'agensh-retired-' + secrets.token_hex(16)
        upload = urllib.request.Request(self.mm_host + '/api/v4/plugins', plugin_upload(PLUGIN_BUNDLE, boundary),
            {'Authorization': authorization, 'Content-Type': 'multipart/form-data; boundary=' + boundary}, method='POST')
        with urllib.request.urlopen(upload, timeout=60) as response:
            json.loads(response.read())
        request('POST', self.mm_host + f'/api/v4/plugins/{name}/enable', authorization=authorization)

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

    def rotate(self, worker, turn_id):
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
            retiring_path = directory / 'retiring.json'
            git, mm = self._clients()
            # The end of the account's generation, and no rotation of it already under way.
            fresh = turn_id not in old['completed_resets'] and not pending_path.exists()

            # A skill terminated this account (terminate): its generation's end closes the slot, which
            # nothing reopens.
            if old.get('terminating') and fresh:
                return self._close(old, turn_id, git, mm, unreplaced='terminated', terminated=old['terminating'])

            if not readmitted and not refresh_allowed() and not pending_path.exists():
                ended = self._close(old, turn_id, git, mm)
                retiring_path.unlink(missing_ok=True)
                return ended
            window = quick_retirement_seconds()
            # Retirement removes the account's memberships, which a reopened slot needs: they are
            # recorded first, and a retirement that failed midway is finished from that record,
            # however late its retry comes. A record of an account the slot had before is not this one's.
            retiring = json.loads(retiring_path.read_text()) if retiring_path.is_file() else None
            if retiring and retiring.get('username') != old['username']:
                retiring = None
            if (window and old.get('wake_created_at') and fresh
                    and (retiring or time.time() * 1000 - old['wake_created_at'] < window * 1000)):
                if retiring is None:
                    retiring = dict(turn_id=turn_id, username=old['username'],
                                    memberships=self._memberships(old, git, mm))
                    save(retiring_path, retiring)
                elif retiring['turn_id'] != turn_id:
                    raise RuntimeError('an earlier quick retirement must finish before a new rotation')
                ended = self._close(old, turn_id, git, mm, unreplaced='quick_retirement',
                                    memberships=retiring['memberships'])
                retiring_path.unlink()
                return ended

            if turn_id in old['completed_resets']:
                return self._wake(old, git, mm)

            if pending_path.is_file():
                pending = json.loads(pending_path.read_text())
                if pending['turn_id'] != turn_id:
                    raise RuntimeError('an earlier account rotation must finish before a new one')
            else:
                pending = dict(self._memberships(old, git, mm), turn_id=turn_id)
            return self._provision(old, pending, git, mm, retire_old=True)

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

    def _close(self, old, turn_id, git, mm, **fields):
        """Retire the slot's account at the end of generation `turn_id`, with no replacement: the slot's record
        says so with `fields` (why it is not replaced, and what reopening it needs)."""
        self._retire(old, git, mm)
        ended = dict({k: v for k, v in old.items() if k != 'terminating'}, retired=True,
                     completed_resets=old['completed_resets'] + [turn_id], **fields)
        save(self.root / old['worker'] / 'current.json', ended)
        return ended

    def reopen(self, worker):
        """Refill a slot the quick-retirement rule closed, before the refresh cutoff."""
        if worker not in self.workers:
            raise KeyError(worker)
        with self.locks[worker]:
            old = self.current(worker)
            if old.get('unreplaced') != 'quick_retirement' or not old.get('retired') or not refresh_allowed():
                return False
            git, mm = self._clients()
            turn_id = f'reopen-{len(old["completed_resets"])}'
            pending_path = self.root / worker / 'pending.json'
            if pending_path.is_file():
                pending = json.loads(pending_path.read_text())
                if pending['turn_id'] != turn_id:
                    raise RuntimeError('an earlier account rotation must finish before a reopen')
            else:
                pending = dict(old['memberships'], turn_id=turn_id)
            replacement = self._provision(old, pending, git, mm, retire_old=False)
            return not replacement.get('retired')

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
            pending = dict(pending, username=worker[:25] + '-s' + hashlib.sha256(turn_id.encode()).hexdigest()[:10],
                           password=secrets.token_hex(24))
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
        # Provisioning may cross the cutoff. Never wake the replacement
        # afterwards, and revoke an account provisioned during that race.
        decided_ms = int(time.time() * 1000)
        if not refresh_allowed(now_ms=decided_ms):
            self._retire(replacement, git, mm)
            replacement = dict(old, retired=True, completed_resets=replacement['completed_resets'])
        else:
            # Admitted before the cutoff: the bridge starts its session even if it connects after it.
            replacement['admitted_at_ms'] = decided_ms
        save(directory / 'current.json', replacement)
        pending_path.unlink()
        return replacement if replacement.get('retired') else self._wake(replacement, git, mm)

    def _retire(self, identity, git, mm):
        username = identity['username']
        previous = git('GET', '/users/' + username)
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

    def _wake(self, identity, git, mm):
        """Wake a replacement as the runner woke the first workers: a direct message with the kickoff the run's
        skills wrote (${TASK_BRIEF} is the brief the runner recorded, else the body of the task issue), read by
        the normal Mattermost listener."""
        turn_id = identity['completed_resets'][-1]
        if TASK_BRIEF_FILE.is_file():
            brief = TASK_BRIEF_FILE.read_text(encoding='utf-8')
        else:
            brief = git('GET', f'/repos/{self.org}/{self.repository}/issues/{TASK_ISSUE}').get('body')
        if not isinstance(brief, str) or not brief.strip():
            raise RuntimeError(f'task issue #{TASK_ISSUE} must have a brief before waking a worker')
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
                       props=dict(agensh_restart_turn=turn_id)))
        identity = dict(identity, wake_turn_id=turn_id, wake_post_id=post['id'],
                        wake_created_at=post['create_at'])
        save(self.root / identity['worker'] / 'current.json', identity)
        return identity
