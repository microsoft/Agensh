"""Where the skill keeps things on this system.

    <home>/                    AGENSH_HOME, by default ~/.agensh
      opt/                     what install.sh installed: Gitea, Mattermost with its PostgreSQL, Node, the MCP
                               servers and the Python environment the team's services run in. Each has a directory
                               for each release (node-24.24.0-e18f625c), and its name is a link to the current one
      config.json              where the long-running Gitea listens, or the user's own Gitea in its place
      gitea/                   the long-running Gitea's own data: every task's repository, as long as the user
                               keeps it
      tasks/<task>/            what a task keeps from one run to the next: its record (task.json), the requests
                               it was given, and its database (the shared context board's history)
      runs/<run>/              one run of a task: its Mattermost (always new), its workers' checkouts, their
                               sessions' archives, the skills' records, logs and the result
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from .util import Failure, write_json

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / 'core'
# The directories under <home>/opt, one for each program.
PROGRAMS = ('gitea', 'mattermost', 'postgres', 'node', 'mcp', 'mcp-tools', 'venv')
# A Unix socket's path holds at most 107 bytes: a worker's socket is put elsewhere when its run's is longer.
SOCKET_PATH_LIMIT = 100


def home() -> Path:
    return Path(os.environ.get('AGENSH_HOME') or Path.home() / '.agensh').expanduser().resolve()


class Install:
    """What install.sh put under <home>/opt, by path. The links there are followed once, here: a team goes on with
    the programs it began with when a later installation makes others the current ones."""

    def __init__(self, base: Path | None = None, app: Path | None = None, programs: dict[str, Path] | None = None):
        """`app` is the tree the installation runs, and `programs` are the directories of its programs: this one and
        the current ones, unless the installer is about to put others in place."""
        self.root = ((base or home()) / 'opt').resolve()
        self.manifest = self.root / 'installed.json'
        self.programs = programs or {name: (self.root / name).resolve() for name in PROGRAMS}
        self.gitea = self.programs['gitea'] / 'gitea'
        self.mattermost = self.programs['mattermost']
        self.postgres = self.programs['postgres']
        self.node = self.programs['node'] / 'bin/node'
        self.npm = self.programs['node'] / 'bin/npm'
        self.gitea_mcp = self.programs['mcp'] / 'gitea-mcp'
        self.mattermost_mcp = self.programs['mcp-tools'] / 'bin/mcp-server-mattermost'
        self.python = self.programs['venv'] / 'bin/python'
        self.router = (app / 'core' if app else CORE) / 'mini-router/dist/main.js'

    def installed(self) -> dict:
        try:
            return json.loads(self.manifest.read_text())
        except (OSError, ValueError):
            return {}

    def missing(self) -> list[str]:
        """What a run needs and this system does not have (nothing: the skill is installed)."""
        needed = dict(gitea=self.gitea, mattermost=self.mattermost / 'bin/mattermost',
                      postgres=self.postgres / 'bin/postgres', node=self.node,
                      **{'gitea-mcp': self.gitea_mcp, 'mcp-server-mattermost': self.mattermost_mcp,
                         'python': self.python, 'router': self.router})
        return [name for name, path in needed.items() if not path.exists()]


def config_file() -> Path:
    return home() / 'config.json'


DEFAULT_CONFIG = dict(
    # The long-running Gitea this skill manages; `managed: false` with `url` names the user's own instead.
    gitea=dict(managed=True, host='127.0.0.1', port=3180, root_url='', url=''),
    # The team's size when the user names none.
    default_workers=4,
    # Whether the commands print the links that open Gitea's and Mattermost's sign-in pages with the
    # administrator's account filled in (agensh/signin.py). They hold the password: false leaves them out.
    signin_links=True,
)


def load_config() -> dict:
    """The defaults with what config.json sets in their place. A mistake in the file is said and stops the
    command: passed over, a setting would be without effect, and one of them keeps a password out of sight."""
    file = config_file()
    try:
        stored = json.loads(file.read_text(encoding='utf-8'))
    except FileNotFoundError:
        stored = {}
    except (OSError, ValueError) as error:
        raise Failure(f'{file} cannot be read: {error}') from None
    config = with_settings(DEFAULT_CONFIG, stored, str(file))
    if not config['gitea']['managed'] and not config['gitea']['url']:
        raise Failure(f'{file}: gitea: `managed` is false, and no `url` names a Gitea in its place '
                      '(`agensh gitea use` writes both)')
    return config


def with_settings(defaults: dict, stored, where: str) -> dict:
    """`defaults` with the settings of `stored` in their place, each of a name and a type that is there."""
    if not isinstance(stored, dict):
        raise Failure(f'{where}: an object is needed ({{"<setting>": <value>, ...}}), not {json.dumps(stored)}')
    config = copy.deepcopy(defaults)
    for name, value in stored.items():
        if name not in defaults:
            raise Failure(f'{where}: there is no setting `{name}` ({", ".join(defaults)})')
        if isinstance(defaults[name], dict):
            value = with_settings(defaults[name], value, f'{where}: {name}')
        elif type(value) is not type(defaults[name]):
            kind = {bool: 'true or false', int: 'a whole number', str: 'a text in quotes'}[type(defaults[name])]
            raise Failure(f'{where}: {name}: {kind} is needed, not {json.dumps(value)}')
        config[name] = value
    return config


def save_config(config: dict) -> None:
    write_json(config_file(), config)


def task_dir(task: str) -> Path:
    return home() / 'tasks' / task


def run_dir(run: str) -> Path:
    return home() / 'runs' / run
