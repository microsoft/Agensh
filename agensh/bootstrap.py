"""A task's place in Gitea, and a run's accounts.

In the long-running Gitea a task has an organization of its own, private, with the team `coders` and the
team's repository in it. A run's workers are accounts of that Gitea that belong to the task's organization
and to nothing else: they see their task's repository and no other task's. Coders merge pull requests with
no required approvals; pushing to `main` directly is the administrator's alone.

In the run's Mattermost (new for the run) the workers get accounts of the same names and passwords, the team
`agensh` and the task channel.

    <run>/tokens/admin.token              the Gitea administrator's token, for the identity service (removed
                                          when the run ends)
    <run>/tokens/agent-<worker>.password  the worker account's password in both services
    <run>/tokens/agent-<worker>.token     its Gitea token
    <run>/tokens/agent-<worker>-mm.token  its Mattermost session

A provisioning that fails raises, and the run does not start on half of its accounts; done again, it goes
on from what exists.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.parse

from .util import (Failure, git_here, http, new_password, no_proxy_for_this_host, private_dir, redirected_to, run,
                   write_text)

TEAM = 'coders'
AGENT_TOKEN = 'agensh-agent'
AGENT_SCOPES = ['read:repository', 'write:repository', 'write:issue', 'write:user', 'read:notification']
UNITS = ['repo.code', 'repo.issues', 'repo.pulls', 'repo.releases', 'repo.wiki', 'repo.ext_wiki',
         'repo.ext_issues', 'repo.projects']
CHAT_TEAM = 'agensh'


def basic(username: str, password: str) -> str:
    return 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode()


def worker_address(account: str) -> str:
    """The e-mail address of a worker's account, which tells it from an account of somebody else's."""
    return f'{account}@agensh.local'


class Api:
    """Requests to one service with one authorization; a request that does not succeed raises."""

    def __init__(self, base: str, authorization: str, name: str):
        self.base, self.authorization, self.name = base.rstrip('/'), authorization, name

    def call(self, method: str, path: str, body=None, *, missing: bool = False, authorization: str | None = None,
             allowed: tuple[int, ...] = ()):
        """The answer of a request that succeeded. With `missing`, None for a 404; a status in `allowed` gives
        None too."""
        status, value, answered = http(method, self.base + path, body,
                                       {'Authorization': authorization or self.authorization}, 60)
        if (missing and status == 404) or status in allowed:
            return None
        if not 200 <= status < 300:
            elsewhere = redirected_to(self.base, path, status, answered)
            said = (f'it redirects to {elsewhere}' if elsewhere else
                    value.get('message') if isinstance(value, dict) else value)
            raise Failure(f'{self.name}: {method} {path} returned {status or "no answer"}: {str(said)[:300]}')
        return value


# ---- Gitea

def provision_gitea(url: str, token: str, org: str, repository: str, slots: list[str], tokens: Path, *,
                    task: str, new: bool, initialize: bool, claim=None) -> bool:
    """The task's organization, team and repository, and the run's worker accounts with their tokens.

    `new`: the task has no organization yet, and one of its name must not exist. `claim` is called just before
    the organization is made: the task records there that the organization is its own, so that a start which
    fails after it is taken up again by the next one. `initialize`: a new repository gets a first commit (it
    is not seeded from a repository of the user's). Returns whether the repository was made."""
    api = Api(url + '/api/v1', 'token ' + token, 'Gitea')
    private_dir(tokens)
    write_text(tokens / 'admin.token', token + '\n')

    existing = api.call('GET', f'/orgs/{org}', missing=True)
    if existing is not None and new:
        raise Failure(f'Gitea already has an organization named {org}, which is not this task\'s: '
                      'give the task another name')
    accounts = own_accounts(api, slots, 'give the task another name' + ('' if new else ', or fewer workers (--workers)'))
    if existing is None:
        if claim is not None:
            claim()
        api.call('POST', '/orgs', dict(username=org, full_name=f'Agensh task {task}', visibility='private',
                                       description=f'The team of the agensh task {task}',
                                       repo_admin_change_team_access=True))

    # The team's permissions, on every repository of the organization and on nothing else.
    team = dict(name=TEAM, permission='write', can_create_org_repo=False, includes_all_repositories=True,
                units_map={unit: 'write' for unit in UNITS})
    found = api.call('GET', f'/orgs/{org}/teams/search?q={TEAM}') or {}
    team_id = next((entry['id'] for entry in found.get('data') or [] if entry.get('name') == TEAM), None)
    if team_id is None:
        team_id = api.call('POST', f'/orgs/{org}/teams', team)['id']
    else:
        api.call('PATCH', f'/teams/{team_id}', team)

    for slot in slots:
        make_account(api, slot, accounts[slot], tokens)

    # The team is exactly the run's workers: an account left in it would keep its access.
    members, page = [], 1
    while True:
        batch = api.call('GET', f'/teams/{team_id}/members?limit=50&page={page}') or []
        members += [member['login'] for member in batch]
        if len(batch) < 50:
            break
        page += 1
    for member in members:
        if member not in slots:
            api.call('DELETE', f'/teams/{team_id}/members/{member}')
    for slot in slots:
        api.call('PUT', f'/teams/{team_id}/members/{slot}')

    created = api.call('GET', f'/repos/{org}/{repository}', missing=True) is None
    if created:
        api.call('POST', f'/orgs/{org}/repos', dict(
            name=repository, private=True, auto_init=bool(initialize), default_branch='main',
            description=f'Agensh task {task}: the team\'s repository'))
    else:
        api.call('PATCH', f'/repos/{org}/{repository}', dict(private=True))
    return created


def own_accounts(api: Api, slots: list[str], otherwise: str) -> dict[str, dict | None]:
    """The accounts Gitea already has under the workers' names. One is given a new password, loses its tokens and
    is closed when the run ends: before anything is made, none of these names may be somebody else's. The
    address tells: the launcher gives it. `otherwise` says what the user can do."""
    accounts = {slot: api.call('GET', f'/users/{slot}', missing=True) for slot in slots}
    for slot, account in accounts.items():
        if account is not None and account.get('email') != worker_address(slot):
            raise Failure(f'Gitea already has an account named {account.get("login") or slot}, which Agensh did not '
                          f'make, and a worker of this task would have that name: {otherwise}')
    return accounts


def make_account(api: Api, slot: str, account: dict | None, tokens: Path) -> None:
    """A worker's account (`account`: the one there is of its name) with its token."""
    password_file = tokens / f'agent-{slot}.password'
    if not password_file.exists():
        write_text(password_file, new_password() + '\n')
    password = password_file.read_text().strip()
    if account is None:
        api.call('POST', '/admin/users', dict(username=slot, password=password, email=worker_address(slot),
                                              must_change_password=False))
    # An account of an earlier run of the task was retired at that run's end: it is the slot's again.
    api.call('PATCH', f'/admin/users/{slot}', dict(
        source_id=0, login_name=slot, password=password, must_change_password=False, active=True,
        prohibit_login=False, max_repo_creation=0, allow_create_organization=False, allow_git_hook=False))
    try:
        # What the account was told in an earlier run is not news to the worker that has it now.
        api.call('PUT', f'/notifications?all=true&sudo={slot}')
    except Failure:
        pass
    own = basic(slot, password)
    for old in api.call('GET', f'/users/{slot}/tokens', authorization=own) or []:
        api.call('DELETE', f'/users/{slot}/tokens/{old["id"]}', authorization=own)
    made = api.call('POST', f'/users/{slot}/tokens', dict(name=AGENT_TOKEN, scopes=AGENT_SCOPES),
                    authorization=own)
    write_text(tokens / f'agent-{slot}.token', made['sha1'] + '\n')


def protect_main(url: str, token: str, administrator: str, org: str, repository: str, slots: list[str],
                 tokens: Path, checks: list[str] | None = None, latest_main: bool = False) -> None:
    """Workers integrate through pull requests, which any coder merges; `main` itself takes pushes from the
    administrator alone. `checks` are the commit statuses a pull request needs before it merges (a skill of
    the run reports them: the peer review's, say), and with `latest_main` it needs the latest `main` in it too. No
    worker watches the repository: each gets the events that concern it."""
    checks = [check for check in checks or [] if check]
    api = Api(url + '/api/v1', 'token ' + token, 'Gitea')
    rule = dict(
        branch_name='main', enable_push=True, enable_push_whitelist=True, push_whitelist_usernames=[administrator],
        push_whitelist_teams=[], push_whitelist_deploy_keys=False, required_approvals=0,
        enable_approvals_whitelist=True, approvals_whitelist_username=[], approvals_whitelist_teams=[],
        enable_merge_whitelist=True, merge_whitelist_usernames=[], merge_whitelist_teams=[TEAM],
        dismiss_stale_approvals=False, block_on_rejected_reviews=False, block_on_official_review_requests=False,
        block_on_outdated_branch=latest_main, require_code_owner_review=False, enable_status_check=bool(checks),
        status_check_contexts=checks)
    path = f'/repos/{org}/{repository}/branch_protections'
    if api.call('GET', path + '/main', missing=True) is None:
        api.call('POST', path, rule)
    else:
        api.call('PATCH', path + '/main', rule)
    for slot in slots:
        stop_watching(api, org, repository, slot, tokens)


def stop_watching(api: Api, org: str, repository: str, slot: str, tokens: Path) -> None:
    own = 'token ' + (tokens / f'agent-{slot}.token').read_text().strip()
    api.call('DELETE', f'/repos/{org}/{repository}/subscription', authorization=own, allowed=(404,))


def open_task_issue(url: str, token: str, org: str, repository: str, title: str, request: str) -> None:
    """The task as issue #1 of its repository, for a run whose pack has it so (`config.setup(task_issue=...)`). A
    continued task has the one of its first run, open and with the new request in it."""
    api, path = Api(url + '/api/v1', 'token ' + token, 'Gitea'), f'/repos/{org}/{repository}/issues'
    first = api.call('GET', path + '/1', missing=True)
    if first is None:
        api.call('POST', path, dict(title=title, body=request))
    elif not first.get('pull_request'):
        api.call('PATCH', path + '/1', dict(body=request, state='open'))
    else:
        raise Failure('the run is to have its task as issue #1 (task_issue), and the first of the repository is a pull '
                      'request: start a new task')


def add_worker(url: str, token: str, org: str, repository: str, slot: str, tokens: Path, chat: Api,
               chat_ids: dict) -> None:
    """The accounts of a worker that is added to a run while its team works, with the rights and memberships that
    the others were given at the start."""
    api = Api(url + '/api/v1', 'token ' + token, 'Gitea')
    account = own_accounts(api, [slot], 'the team cannot be given this worker')[slot]
    make_account(api, slot, account, tokens)
    found = api.call('GET', f'/orgs/{org}/teams/search?q={TEAM}') or {}
    team_id = next(entry['id'] for entry in found.get('data') or [] if entry.get('name') == TEAM)
    api.call('PUT', f'/teams/{team_id}/members/{slot}')
    stop_watching(api, org, repository, slot, tokens)
    make_chat_account(chat, slot, tokens, chat_ids['team_id'], chat_ids['channel_id'])


# ---- Mattermost

def provision_mattermost(url: str, administrator: str, password: str, slots: list[str], tokens: Path,
                         channel: str) -> dict:
    """The run's chat: the team, each worker's account (the name and password it has in Gitea) and session,
    and the task channel with every worker in it. Returns the team's and the channel's ids."""
    status, _, headers = http('POST', url + '/api/v4/users/login', dict(login_id=administrator, password=password))
    if status != 200 or not headers.get('Token'):
        raise Failure(f'the chat administrator could not log in (HTTP {status})')
    api = Api(url + '/api/v4', 'Bearer ' + headers['Token'], 'Mattermost')
    me = api.call('GET', '/users/me')
    team = api.call('GET', f'/teams/name/{CHAT_TEAM}', missing=True)
    if team is None:
        team = api.call('POST', '/teams', dict(name=CHAT_TEAM, display_name='Agensh', type='O'))
    api.call('POST', f'/teams/{team["id"]}/members', dict(team_id=team['id'], user_id=me['id']))
    found = api.call('GET', f'/teams/{team["id"]}/channels/name/{channel}', missing=True)
    if found is None:
        found = api.call('POST', '/channels', dict(team_id=team['id'], name=channel,
                                                   display_name=channel.replace('-', ' '), type='P'))
    for slot in slots:
        make_chat_account(api, slot, tokens, team['id'], found['id'])
    return dict(team_id=team['id'], channel_id=found['id'], administrator_id=me['id'])


def make_chat_account(api: Api, slot: str, tokens: Path, team_id: str, channel_id: str) -> None:
    secret = (tokens / f'agent-{slot}.password').read_text().strip()
    user = api.call('GET', f'/users/username/{slot}', missing=True)
    if user is None:
        user = api.call('POST', '/users', dict(username=slot, password=secret, email=worker_address(slot)))
    else:
        api.call('PUT', f'/users/{user["id"]}/password', dict(new_password=secret))
    api.call('POST', f'/teams/{team_id}/members', dict(team_id=team_id, user_id=user['id']))
    api.call('POST', f'/channels/{channel_id}/members', dict(user_id=user['id']))
    status, _, headers = http('POST', api.base + '/users/login', dict(login_id=slot, password=secret))
    if status != 200 or not headers.get('Token'):
        raise Failure(f'the chat account {slot} cannot log in (HTTP {status})')
    write_text(tokens / f'agent-{slot}-mm.token', headers['Token'] + '\n')


# ---- the user's repository and the team's

def git_environment(administrator: str | None = None, token: str | None = None,
                    url: str | None = None) -> dict[str, str]:
    """The environment of every git command of the launcher's. It acts on the repository it is run in,
    whatever the caller's environment names (GIT_DIR and the like); nobody is asked for a
    password (what the user's credential helpers have, a partial clone may need to fetch its files with), no hook of the user's repository runs, and no submodule is fetched or pushed along (a
    submodule has a server of its own, which is not the team's). With the administrator's token it reaches
    the team's Gitea at `url` as the administrator: the token goes in a request header given in the
    environment, for requests to that Gitea alone, never in a URL, an argument or a configuration file."""
    env = no_proxy_for_this_host(git_here())
    for name in ('GIT_ASKPASS', 'SSH_ASKPASS'):
        env.pop(name, None)
    env['GIT_TERMINAL_PROMPT'], env['GCM_INTERACTIVE'] = '0', 'never'
    settings = [('core.askPass', ''), ('core.hooksPath', os.devnull),
                ('submodule.recurse', 'false'), ('fetch.recurseSubmodules', 'false'),
                ('push.recurseSubmodules', 'no'), ('push.gpgSign', 'false')]
    if administrator and token:
        if not url:
            raise ValueError('the administrator\'s token is for one Gitea: its address is needed')
        settings += [(f'credential.{url.rstrip("/")}.helper', ''),
                     (f'http.{url.rstrip("/")}/.extraHeader', 'Authorization: ' + basic(administrator, token)),
                     # A rewrite of the user's (http:// to https://) is not for this address: the longest match is taken.
                     (f'url.{url.rstrip("/")}/.insteadOf', url.rstrip('/') + '/'),
                     ('http.followRedirects', 'false')]
    start = int(env.get('GIT_CONFIG_COUNT') or 0)
    for index, (key, value) in enumerate(settings, start):
        env[f'GIT_CONFIG_KEY_{index}'], env[f'GIT_CONFIG_VALUE_{index}'] = key, value
    env['GIT_CONFIG_COUNT'] = str(start + len(settings))
    return env


def repository_url(gitea_url: str, org: str, repository: str) -> str:
    return f'{gitea_url.rstrip("/")}/{urllib.parse.quote(org)}/{urllib.parse.quote(repository)}.git'


def in_git_directory(path: Path) -> bool:
    """Whether `path` is below a `.git`, as far up as Git itself looks: to the top of its file system."""
    path = path.resolve()
    device = path.stat().st_dev
    for directory in (path, *path.parents):
        try:
            if directory.stat().st_dev != device and not os.environ.get('GIT_DISCOVERY_ACROSS_FILESYSTEM'):
                return False
        except OSError:
            return False
        if (directory / '.git').exists():
            return True
    return False


def source_repository(path: Path | str | None) -> dict | None:
    """What the user's repository at `path` gives a new task: its top directory, the commit it is on, how
    many of its changes are not committed, whether its history is cut short (a shallow clone) and whether it
    keeps files in Git LFS. None when `path` is in no git repository, or the repository has no commit yet. A
    repository that Git refuses to read is an error: a team must not start from nothing in its place."""
    if path is None:
        return None
    path = Path(path).expanduser()
    if not path.is_dir():
        raise Failure(f'{path} is not a directory')
    env = git_environment()
    top = run(['git', '-C', path, 'rev-parse', '--show-toplevel'], env=env, check=False, timeout=30)
    if top.returncode:
        bare = run(['git', '-C', path, 'rev-parse', '--is-bare-repository'], env=env, check=False, timeout=30)
        if bare.stdout.strip() == 'true':
            raise Failure(f'{path} is in a bare git repository, which has no files to work on: name a clone of it (--repo), '
                          'or start the task from an empty repository (--no-repo).')
        if in_git_directory(path):
            raise Failure(f'{path} is in a git repository that Git does not read:\n'
                          f'{(top.stderr or top.stdout).strip()[-600:]}\n'
                          'Put that right, or start the task from an empty repository (--no-repo).')
        return None
    root = Path(top.stdout.removesuffix('\n'))
    if not root.is_dir():
        raise Failure(f'the path of the git repository that {path} is in cannot be read as text ({root}): rename it, or start '
                      'the task from an empty repository (--no-repo).')
    head = run(['git', '-C', root, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}'], env=env, check=False,
               timeout=30)
    if head.returncode:
        return None
    commit = head.stdout.strip()
    changed = run(['git', '-C', root, 'status', '--porcelain'], env=env, check=False, timeout=120).stdout.splitlines()
    shallow = run(['git', '-C', root, 'rev-parse', '--is-shallow-repository'], env=env, check=False,
                  timeout=30).stdout.strip() == 'true'
    # A .gitattributes of the commit, at any depth, that hands paths to Git LFS (no comment, and no `-filter=lfs`).
    lfs = run(['git', '-C', root, 'grep', '-q', '-I', '-E', '-e', r'^[[:space:]]*[^#[:space:]].*[[:space:]]filter=lfs',
               commit, '--', '.gitattributes', '*/.gitattributes'], env=env, check=False, timeout=300).returncode == 0
    common = run(['git', '-C', root, 'rev-parse', '--path-format=absolute', '--git-common-dir'], env=env, check=False,
                 timeout=30).stdout.strip()
    return dict(path=str(root), head=commit, uncommitted=len(changed), shallow=shallow, lfs=lfs, git=common)


def where_now(source: dict) -> str:
    """The repository's path: for a worktree that has been removed since, that of the repository it belonged to."""
    if Path(source['path']).is_dir() or not source.get('git') or not Path(source['git']).is_dir():
        return source['path']
    git = Path(source['git'])
    return str(git.parent if git.name == '.git' else git)


def seed_repository(source: dict, gitea_url: str, administrator: str, token: str, org: str,
                    repository: str) -> dict:
    """Start the team's `main` from the user's repository: its `HEAD` with its history, or, when the history
    cannot be pushed (a shallow clone), one commit that holds the tree `HEAD` holds, whole. Returns how it
    was seeded."""
    target = repository_url(gitea_url, org, repository)
    env = git_environment(administrator, token, gitea_url)
    push = ['push', '--quiet', '--no-verify', '--recurse-submodules=no', target]
    if not source['shallow']:
        pushed = run(['git', '-C', source['path'], *push, f'{source["head"]}:refs/heads/main'], env=env,
                     check=False, timeout=3600)
        if pushed.returncode == 0:
            return dict(mode='history', base=source['head'])
        reason = (pushed.stderr or pushed.stdout).strip()[-500:]
    else:
        reason = 'the repository is a shallow clone'
    # One commit of the tree itself: every entry of it as it is committed (an archive of the commit would
    # leave out what .gitattributes keeps out of archives, rewrite what it marks, and has no entry for a
    # submodule). The commit is written to a directory of its own beside the repository's objects, so that
    # nothing is added to the user's repository.
    with tempfile.TemporaryDirectory(prefix='agensh-seed-') as scratch:
        objects = run(['git', '-C', source['path'], 'rev-parse', '--git-path', 'objects'], env=env,
                      timeout=30).stdout.strip()
        own = str((Path(source['path']) / objects).resolve())
        if ':' in own or own.startswith('"'):
            # The variable holds a list: a path with a colon in it is given quoted, as Git reads it.
            own = '"' + own.replace('\\', '\\\\').replace('"', '\\"') + '"'
        (Path(scratch) / 'objects').mkdir()
        beside = dict(env, GIT_OBJECT_DIRECTORY=str(Path(scratch) / 'objects'), GIT_ALTERNATE_OBJECT_DIRECTORIES=own)
        made = run(['git', '-C', source['path'], '-c', 'user.name=agensh', '-c', 'user.email=agensh@agensh.local',
                    '-c', 'commit.gpgsign=false', 'commit-tree', '--no-gpg-sign', f'{source["head"]}^{{tree}}', '-m',
                    f'Snapshot of {Path(source["path"]).name} at {source["head"][:12]}'], env=beside, check=False,
                   timeout=600)
        if made.returncode or not made.stdout.strip():
            raise Failure(f"the user's repository could not be copied for the team ({reason}): "
                          f'{(made.stderr or made.stdout).strip()[-300:]}')
        base = made.stdout.strip()
        run(['git', '-C', source['path'], *push, f'{base}:refs/heads/main'], env=beside, timeout=3600,
            what='pushing the snapshot to the team\'s repository')
    return dict(mode='snapshot', base=base, reason=reason)


def own_git_directory(checkout: Path) -> bool:
    """Whether the checkout keeps its repository in itself. A linked worktree and a submodule's checkout
    have a `.git` file that names a Git directory elsewhere: a copy of one would share that directory with
    the original, and whatever is done in the copy would be done to the original's repository."""
    git = checkout / '.git'
    return git.is_dir() and not git.is_symlink()


def copy_checkouts(source: Path, destinations: list[Path]) -> None:
    """Start each worker's checkout as a copy of the checkout at `source`, with everything in it that is not
    committed: the dependencies installed there and what was built there, which a new clone would not have.
    A worker's first session then takes the copy to the team's `main`, and takes out of its configuration
    what is the user's (the remotes, the identity, the credentials: core/agent/worker_session.py). Each copy
    is made whole or not at all, a few at a time."""
    if not own_git_directory(source):
        raise Failure(f'{source} does not keep its repository in itself (a linked worktree or a submodule\'s '
                      'checkout): a copy of it would share the repository of the original. Give a clone of its own.')

    def copy(destination: Path) -> None:
        if destination.exists():
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_name(destination.name + '.partial')
        shutil.rmtree(partial, ignore_errors=True)
        done = subprocess.run(['cp', '-a', '--no-preserve=ownership', '--reflink=auto', '--', str(source),
                               str(partial)], capture_output=True, text=True)
        if done.returncode:
            shutil.rmtree(partial, ignore_errors=True)
            raise Failure(f'{source} could not be copied for a worker: {done.stderr.strip()[-500:]}')
        partial.rename(destination)

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(destinations)))) as pool:
        try:
            for copying in [pool.submit(copy, destination) for destination in destinations]:
                copying.result()
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)      # the start is given up: no further copy is begun
            raise


def fetch_result(destination: Path | str, gitea_url: str, administrator: str, token: str, org: str,
                 repository: str, task: str, result: str | None = None) -> dict:
    """Bring the team's `main` into the user's repository, without touching its working tree: as the branch
    agensh/<task>, unless that would lose something of the user's (the branch is checked out somewhere, or
    has commits the team's main does not have); then as the ref refs/agensh-team/<task>, which is no branch
    and no name a branch's short name could be taken for. `result` is the commit of main that is the run's
    result, when main has moved on since the run ended. Returns the ref to use, its commit, and a note when
    the branch was left as it was."""
    source = repository_url(gitea_url, org, repository)
    env = git_environment(administrator, token, gitea_url)
    kept, branch = f'refs/agensh-team/{task}', f'refs/heads/agensh/{task}'
    # The team's main alone: a submodule it moved is the submodule's own server's to give, not the team's.
    fetched = run(['git', '-C', destination, 'fetch', '--quiet', '--no-write-fetch-head', '--no-tags', '--no-recurse-submodules', source,
                   f'+refs/heads/main:{kept}'], env=env, check=False, timeout=3600)
    if fetched.returncode:
        raise Failure(f"the team's main could not be fetched into {destination}: "
                      f'{(fetched.stderr or fetched.stdout).strip()[-500:]}')

    local = git_environment()

    def git(*arguments: str):
        return run(['git', '-C', destination, *arguments], env=local, check=False, timeout=120)

    commit = git('rev-parse', kept).stdout.strip()
    if result and result != commit and git('merge-base', '--is-ancestor', result, commit).returncode == 0 \
            and git('update-ref', kept, result).returncode == 0:
        commit = result
    existing = git('rev-parse', '--verify', '--quiet', branch).stdout.strip()
    checked_out = f'branch {branch}' in git('worktree', 'list', '--porcelain').stdout.splitlines()
    if checked_out:
        note = f'agensh/{task} is checked out, so it was left as it is'
    elif existing and existing != commit and git('merge-base', '--is-ancestor', existing, commit).returncode:
        note = f"agensh/{task} has commits of yours that the team's main does not, so it was left as it is"
    else:
        if git('update-ref', branch, commit).returncode == 0:
            git('update-ref', '-d', kept)
            return dict(ref=branch, commit=commit)
        note = f'the branch agensh/{task} could not be written'
    return dict(ref=kept, commit=commit, note=f"{note}: the team's main is {kept}")


def checkout_result(directory: Path, gitea_url: str, administrator: str, token: str, org: str,
                    repository: str, result: str | None = None) -> dict:
    """A checkout of the team's `main` at `directory`, for a task that started from no repository of the
    user's: made new, or brought up to the team's `main` (to `result`, the commit of main that is the run's
    result, when main has moved on since the run ended). The checkout is the user's to work in between two
    runs of the task: its `main` is moved only forwards, and its files only when nothing in them is the
    user's own. Otherwise it is left as it is, with a note, and the team's main is the ref
    refs/agensh-team/main there."""
    source = repository_url(gitea_url, org, repository)
    env = git_environment(administrator, token, gitea_url)
    local = git_environment()

    def git(*arguments: str):
        return run(['git', '-C', directory, *arguments], env=local, check=False, timeout=600)

    if not (directory / '.git').is_dir():
        if directory.is_symlink() or directory.is_file():
            directory.unlink()
        elif directory.is_dir() and any(directory.iterdir()):
            # No checkout, and not empty: whatever it is, it is kept beside the new one.
            aside, number = directory.with_name(f'{directory.name}.kept'), 1
            while aside.exists():
                number += 1
                aside = directory.with_name(f'{directory.name}.kept-{number}')
            directory.rename(aside)
        directory.parent.mkdir(parents=True, exist_ok=True)
        run(['git', 'clone', '--quiet', '--no-recurse-submodules', '--branch', 'main', source, directory], env=env,
            timeout=3600, what='cloning the team\'s repository')
        commit = run(['git', '-C', directory, 'rev-parse', 'HEAD'], env=local, timeout=30).stdout.strip()
        if result and result != commit and git('merge-base', '--is-ancestor', result, commit).returncode == 0:
            run(['git', '-C', directory, 'checkout', '--quiet', '-B', 'main', result], env=local, timeout=600)
            commit = result
        return dict(path=str(directory), commit=commit)

    kept = 'refs/agensh-team/main'
    run(['git', '-C', directory, 'fetch', '--quiet', '--no-write-fetch-head', '--no-tags', '--no-recurse-submodules', source,
         f'+refs/heads/main:{kept}'], env=env, timeout=3600, what='fetching the team\'s main')
    commit = git('rev-parse', kept).stdout.strip()
    if result and result != commit and git('merge-base', '--is-ancestor', result, commit).returncode == 0 \
            and git('update-ref', kept, result).returncode == 0:
        commit = result
    main = git('rev-parse', '--verify', '--quiet', 'refs/heads/main').stdout.strip()
    on = git('symbolic-ref', '--quiet', '--short', 'HEAD').stdout.strip()
    elsewhere = [line for line in git('worktree', 'list', '--porcelain').stdout.splitlines()
                 if line == 'branch refs/heads/main']
    note = None
    if main == commit:
        pass
    elif main and git('merge-base', '--is-ancestor', main, commit).returncode:
        note = "its main has commits of yours that the team's main does not"
    elif on != 'main':
        # What is checked out is not main: main is moved forwards, and the files stay as they are.
        if len(elsewhere) or git('update-ref', 'refs/heads/main', commit).returncode:
            note = 'its main is checked out in another working tree'
    elif git('status', '--porcelain', '--untracked-files=no').stdout.strip():
        note = 'it has changes of yours that are not committed'
    else:
        moved = git('merge', '--quiet', '--ff-only', '--no-overwrite-ignore', commit)
        if moved.returncode:
            note = f'Git did not move it forwards ({(moved.stderr or moved.stdout).strip()[-200:]})'
    if note is None:
        git('update-ref', '-d', kept)
        return dict(path=str(directory), commit=commit)
    return dict(path=str(directory), commit=commit,
                note=f"the checkout was left as it is ({note}): the team's main is {kept} there")


def lfs_plain_files(repository: Path | str, base: str, commit: str, limit: int = 5000) -> list[str]:
    """The files that `commit` adds or changes since `base` under the paths the repository keeps in Git LFS,
    and holds as plain files. A team's Git has no LFS: what a worker writes under such a path is committed as
    it is, where the repository has pointers."""
    env = git_environment()

    def git(*arguments: str, given: str | None = None, index: str | None = None):
        return run(['git', '-C', repository, *arguments], env=dict(env, GIT_INDEX_FILE=index) if index else env,
                   input=given, check=False, timeout=600)

    changed = git('diff', '--name-only', '--diff-filter=AM', '-z', base, commit)
    names = [name for name in changed.stdout.split('\0') if name][:limit]
    if changed.returncode or not names:
        return []
    # The attributes are the commit's own, read from an index made of it: what the user's working tree says
    # now (another branch checked out since, a .gitattributes being edited) is not what the team committed
    # under. name, attribute, value: three fields for each path.
    with tempfile.TemporaryDirectory(prefix='agensh-attributes-') as scratch:
        index = str(Path(scratch) / 'index')
        if git('read-tree', commit, index=index).returncode:
            return []
        fields = git('check-attr', '--cached', '-z', '--stdin', 'filter', given='\0'.join(names) + '\0',
                     index=index).stdout.split('\0')
    kept = [fields[index] for index in range(0, len(fields) - 2, 3) if fields[index + 2] == 'lfs']
    plain = []
    for name in kept:
        # A pointer is a small text file that begins with the version of its format.
        size = git('cat-file', '-s', f'{commit}:{name}').stdout.strip()
        if not size.isdigit():
            continue
        if int(size) >= 1024 or not git('cat-file', '-p', f'{commit}:{name}').stdout.startswith(
                'version https://git-lfs.github.com/spec/'):
            plain.append(name)
    return plain
