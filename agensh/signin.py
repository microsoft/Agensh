"""The user's way into a team's Gitea and Mattermost: links that open their sign-in pages with the
administrator's account filled in.

The account is in the link and not in the page. A page is given to whoever asks for it, and any account of
this system can ask a server that listens on it; as the administrator one reads every task's repository and
tells the workers, who run as the user, what to do. So the link carries the account, behind the `#` of the
address, which a browser does not send; a script in both sign-in pages (signin.js) takes it from there, out
of the address bar and into the form. Whoever has such a link has the password: it is printed for the user,
and written into no file and no result. Printed by a command that an agent runs for the user, it is in that
agent's conversation, and so with the harness's provider and in its record of the session: a user who does
not want that turns the links off (`signin_links` in the skill's config.json), and signs in with the
password from the file the commands name.

A link is made only for a server whose page has the script: without it the account would stay in the
address bar, and in the browser's history.

The workers' accounts are their own, and nothing of this is theirs.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from urllib.parse import quote

from .util import write_text

SCRIPT = Path(__file__).with_name('signin.js')
NAME = 'agensh-signin.js'
# What a file of Gitea's custom directory that is this module's begins with: one of the user's own is left.
MARK = '{{/* Written by agensh (agensh/signin.py). */}}'
# The first of the scripts in Mattermost's page. Ours comes before it: the page's own code changes the address.
MATTERMOST_SCRIPT = '<script src="/static/main.'


def link(page: str, username: str, password: str) -> str:
    """The address of a sign-in page with an account in it. The name comes last: programs that make a link of
    an address in a text leave out some characters when it ends with them, and a password may."""
    return f'{page}#password={quote(password, safe="")}&user={quote(username, safe="")}'


def gitea_link(url: str, username: str, password: str, repository: str | None = None) -> str:
    """The link into Gitea, to `repository` (<organization>/<name>) where one is named. Whoever is not signed in is sent
    from there to the sign-in page, and the browser takes what stands behind the `#` along."""
    return link(f'{url}/{repository or "user/login"}', username, password)


def mattermost_link(chat: dict) -> str | None:
    """The link into a run's Mattermost, as its record (<run>/mattermost.json) describes it; none where there is none to be
    made, or none wanted."""
    from .paths import Install
    if not chat.get('url') or not chat.get('admin_user') or not chat.get('admin_password') or not wanted() \
            or not in_mattermost(Install().mattermost / 'client'):
        return None
    return link(f'{chat["url"]}/login', chat['admin_user'], chat['admin_password'])


def version() -> str:
    """What a page asks for the script by, so that no browser goes on with an earlier one."""
    return hashlib.sha256(SCRIPT.read_bytes()).hexdigest()[:12]


def into_gitea(custom: Path) -> bool:
    """Put the script into every page of the Gitea whose custom directory this is; Gitea reads it when it
    starts. False when the user has a header of their own there, which is left as it is."""
    header = custom / 'templates/custom/header.tmpl'
    if header.exists() and not header.read_text(errors='replace').startswith(MARK):
        return False
    write_text(custom / 'public/assets' / NAME, SCRIPT.read_text(), 0o644)
    write_text(header, f'{MARK}\n<script src="{{{{AssetUrlPrefix}}}}/{NAME}?v={version()}"></script>\n', 0o644)
    return True


def in_gitea(custom: Path) -> bool:
    """Whether the Gitea whose custom directory this is has the script in its pages: it reads both files
    when it starts, and a start is what writes them (into_gitea)."""
    header = custom / 'templates/custom/header.tmpl'
    try:
        return header.read_text(errors='replace').startswith(MARK) and (custom / 'public/assets' / NAME).is_file()
    except OSError:
        return False


def in_mattermost(client: Path) -> bool:
    """Whether the page of the Mattermost whose web client this is has the script."""
    try:
        return f'<script src="/static/{NAME}' in (client / 'root.html').read_text(encoding='utf-8') \
            and (client / NAME).is_file()
    except OSError:
        return False


def wanted() -> bool:
    """Whether the user has the links printed (config.json: signin_links; they are, unless it says false). A worker is
    not shown them: they hold the administrator's password, and what it prints goes to its model."""
    from . import paths
    return os.environ.get('AGENSH_WORKER') != '1' and paths.load_config()['signin_links']


def into_mattermost(client: Path) -> bool:
    """Put the script into the page of the Mattermost whose web client this is (one page, for every address).
    False when the page is not as this knows it: it is left as it is."""
    page = client / 'root.html'
    try:
        text = page.read_text(encoding='utf-8')
    except OSError:
        return False
    # Without the one an earlier installation put there.
    before, found, after = text.partition(f'<script src="/static/{NAME}')
    if found:
        text = before + after.partition('</script>')[2]
    if text.count(MATTERMOST_SCRIPT) != 1:
        return False
    write_text(client / NAME, SCRIPT.read_text(), 0o644)
    write_text(page, text.replace(MATTERMOST_SCRIPT, f'<script src="/static/{NAME}?v={version()}"></script>'
                                                     + MATTERMOST_SCRIPT), 0o644)
    return True
