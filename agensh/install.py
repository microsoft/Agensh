"""Install what a team needs on this system, and the skill for the harnesses that call it (install.sh runs this
with the skill's own Python; `python -m agensh.install --help`).

    <home>/opt/<name>                 a link to the current release of each program below, which is in a directory of its
                                      own beside it (opt/node-24.24.0-e18f625c): a release that this version needs is
                                      put next to the one that a team is running with, and that one goes when none is
    <home>/opt/gitea/gitea            Gitea, the team's repository server (kept running between tasks)
    <home>/opt/mattermost/            Mattermost, the team's chat (a new one for each run)
    <home>/opt/postgres/              PostgreSQL, which Mattermost keeps its state in
    <home>/opt/node/                  Node, for each worker's router and the MCP wrapper
    <home>/opt/mcp/gitea-mcp          the Gitea MCP server
    <home>/opt/mcp-tools/             the Mattermost MCP server (a uv tool)
    <home>/opt/venv/                  the Python the launcher, the board, the bridges and the skills run on
    <home>/app                        the tree that is installed: a link to a copy of this one, with the router built,
                                      in <home>/versions/ (or to this one, with --link)
    <home>/versions/<n>/              that copy, and one that a team is still running from
    <home>/bin/agensh                 the command the skill calls

Every download is a pinned release, checked against its SHA-256 before it is unpacked. An archive that is
already in AGENSH_DOWNLOAD_DIR (by its name in the URL) is not downloaded.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import lzma
import os
import hashlib
from pathlib import Path
import platform
import re
import shlex
import shutil
import stat
import sys
import tarfile
import time
import tomllib
import urllib.request
import zipfile

from .paths import ROOT, Install, home
from .util import Failure, git_problem, read_json, run, sha256_file, stamp, write_json, write_text

HARNESSES = ('claude', 'codex', 'copilot')
# (caio, which these need in turn: from 1.0 on it is built for a glibc of 2.34 or later.)
MATTERMOST_MCP = ('mcp-server-mattermost==0.5.1', 'fastmcp==3.4.13', 'mcp==1.30.0', 'caio==0.9.25')

# name -> (version, {machine: (url, sha256)})
DOWNLOADS = {
    'gitea': ('28.5.0', {
        'x86_64': ('https://dl.gitea.com/gitea/28.5.0/gitea-28.5.0-linux-amd64.xz',
                   '8acbab92d1a01ddb256898d361377423d5a2da6b937845f5d5b192a28eead023'),
        'aarch64': ('https://dl.gitea.com/gitea/28.5.0/gitea-28.5.0-linux-arm64.xz',
                    'c2806f479d41556798d35ed75da2207b6d764a8421b12e940a5314bb6e9465b3'),
    }),
    'mattermost': ('10.6.6', {
        'x86_64': ('https://releases.mattermost.com/10.6.6/mattermost-team-10.6.6-linux-amd64.tar.gz',
                   'c829f301d3fc2fdd6061454a3ea3aa4f26d398340398a736c3402bd5eeb345f9'),
        'aarch64': ('https://releases.mattermost.com/10.6.6/mattermost-team-10.6.6-linux-arm64.tar.gz',
                    '20397da04fbb6a451d035800d3336ca175dda1687483a0749c67e754f1fb84ae'),
    }),
    # PostgreSQL as zonky's embedded-postgres-binaries package it (a jar that holds one archive of the server:
    # postgres, initdb and pg_ctl with their libraries): built against an old glibc (2.25), so it runs on the
    # distributions a task image is built on as well as on current ones.
    'postgres': ('17.12.0', {
        'x86_64': ('https://repo1.maven.org/maven2/io/zonky/test/postgres/embedded-postgres-binaries-linux-amd64/'
                   '17.12.0/embedded-postgres-binaries-linux-amd64-17.12.0.jar',
                   '7a8951dc117490f2d4161600836c8b1055306aff86e0a472aad55457651e5cbd'),
        'aarch64': ('https://repo1.maven.org/maven2/io/zonky/test/postgres/embedded-postgres-binaries-linux-arm64v8/'
                    '17.12.0/embedded-postgres-binaries-linux-arm64v8-17.12.0.jar',
                    'b1b880df7027b711852b6fb64d8ceb4d149e1d02bc5fc7665b6af881c64d0fdc'),
    }),
    'node': ('24.24.0', {
        'x86_64': ('https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-x64.tar.xz',
                   'e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17'),
        'aarch64': ('https://nodejs.org/dist/v24.24.0/node-v24.24.0-linux-arm64.tar.xz',
                    '1d72b6c0f94bed300f455af7a57c373b1b899cf6768c51176b336a200db5de31'),
    }),
    'gitea-mcp': ('1.4.0', {
        'x86_64': ('https://gitea.com/gitea/gitea-mcp/releases/download/v1.4.0/gitea-mcp_Linux_x86_64.tar.gz',
                   '6d803d87a68b2ed036d4aa5cf0c95b88467ef0d305c5a61c4aaa0370d7cddcc5'),
        'aarch64': ('https://gitea.com/gitea/gitea-mcp/releases/download/v1.4.0/gitea-mcp_Linux_arm64.tar.gz',
                    '1ace34f75d598aab8530dff151d88395e9f3a0cbbefdfed244c997ba252e3e8e'),
    }),
}
# The programs, by the name of each one's directory in <home>/opt, and how each says there which release it is.
PROBES = {
    'gitea': ('gitea', '--version'), 'mattermost': ('bin/mattermost', 'version'), 'postgres': ('bin/postgres', '--version'),
    'node': ('bin/node', '--version'), 'mcp': ('gitea-mcp', '--version'), 'mcp-tools': ('bin/mcp-server-mattermost', '--version'),
    'venv': ('bin/python', '-E', '-c', 'import sys, fastapi, uvicorn, pydantic\nfrom importlib.metadata import version\n'
                                       'print(*(f"{name}=={version(name)}" for name in sys.argv[1:]))'),
}
# What is called otherwise there than it is here.
DIRECTORIES = {'gitea-mcp': 'mcp', 'mcp-server-mattermost': 'mcp-tools', 'python': 'venv'}
# What a user sets for a Node, a PostgreSQL and a Python of their own, which those that are installed here do not start with.
FOREIGN = {'node': ('NODE_OPTIONS',), 'postgres': ('LD_LIBRARY_PATH',), 'mcp-tools': ('PYTHONHOME', 'PYTHONPATH')}
# What marks a directory as the skill's home (install.sh leaves it there before anything else).
HOME_MARKER = '.agensh-home'
# What of this tree a team runs on (the rest is documentation and development files).
APP_PARTS = ('agensh', 'bin', 'core', 'skills', 'tasks', 'install.sh', 'README.md', 'LICENSE')
# What is not the tree's own: build output and caches, and a benchmark's downloads and results (.deepswe).
# And nothing that may be private: what .gitignore names as credentials stays where it is.
APP_IGNORED = shutil.ignore_patterns('node_modules', 'dist', '__pycache__', '*.py[cod]', '.venv', '*.log', '.deepswe',
                                     '.env', '.env.*', '*.env', '*.env.*', '*.pem', '*.key', '.claude', '*.local.json',
                                     '*.local.yaml', '_gen[_-]prod.*.yml')
# Mattermost's plugins are not used (the server runs with plugins off) and are most of its archive.
MATTERMOST_SKIPPED = ('mattermost/prepackaged_plugins/',)


def say(message: str) -> None:
    sys.stderr.write(f'[agensh install] {message}\n')
    sys.stderr.flush()


def machine() -> str:
    if platform.system() != 'Linux':
        raise Failure(f'agensh runs its team on Linux; this is {platform.system()}')
    name = {'amd64': 'x86_64', 'arm64': 'aarch64'}.get(platform.machine().lower(), platform.machine().lower())
    if name not in ('x86_64', 'aarch64'):
        raise Failure(f'no pinned downloads for {platform.machine()}: x86_64 and aarch64 only')
    return name


def download(name: str, cache: Path) -> Path:
    """The pinned archive of `name` for this machine, checked: from AGENSH_DOWNLOAD_DIR, the cache or the network."""
    url, digest = DOWNLOADS[name][1][machine()]
    basename = url.rsplit('/', 1)[1]
    given = os.environ.get('AGENSH_DOWNLOAD_DIR')
    candidates = ([Path(given) / basename] if given else []) + [cache / basename]
    for candidate in candidates:
        if candidate.is_file() and sha256_file(candidate) == digest:
            return candidate
    target = cache / basename
    partial = target.with_name(target.name + '.part')
    cache.mkdir(parents=True, exist_ok=True)
    say(f'downloading {basename}')
    last = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'agensh-install'})
            with urllib.request.urlopen(request, timeout=120) as response, partial.open('wb') as output:
                total = int(response.headers.get('Content-Length') or 0)
                done, reported = 0, time.monotonic()
                for block in iter(lambda: response.read(1 << 20), b''):
                    output.write(block)
                    done += len(block)
                    if time.monotonic() - reported > 15:
                        reported = time.monotonic()
                        say(f'  {basename}: {done >> 20} MiB' + (f' of {total >> 20}' if total else ''))
            if done < total:
                raise OSError(f'the connection was closed after {done} of {total} bytes')
            break
        except OSError as error:
            last = error
            time.sleep(3 * (attempt + 1))
    else:
        partial.unlink(missing_ok=True)
        raise Failure(f'{url} could not be downloaded ({last}). Fetch it yourself into a directory and name the '
                      'directory in AGENSH_DOWNLOAD_DIR.')
    found = sha256_file(partial)
    if found != digest:
        partial.unlink(missing_ok=True)
        raise Failure(f'{url} does not have its pinned SHA-256 (got {found}): not installed')
    os.replace(partial, target)
    return target


def check_home(base: Path) -> None:
    """Refuse a directory that is somebody's already. Installing replaces <home>/app and <home>/bin/agensh and
    closes the directory to other users: that is right for the skill's own home (a new directory, or one an
    earlier installation made) and for no other."""
    if re.search(r'[#;`]', str(base)):
        raise Failure(f"{base} has one of the characters # ; ` in it, which Gitea's configuration does not take in a path: "
                      'name another directory (--home)')
    if not base.exists():
        return
    if not base.is_dir():
        raise Failure(f'{base} is not a directory')
    entries = {entry.name for entry in base.iterdir()}
    if not entries or HOME_MARKER in entries or (base / 'opt/installed.json').is_file():
        return
    raise Failure(f'{base} holds other things ({", ".join(sorted(entries)[:5])}{", ..." if len(entries) > 5 else ""}) '
                  'and is no agensh home: name a new directory (--home)')


def replace_dir(staged: Path, target: Path) -> None:
    """Put a freshly unpacked directory in the place of the installed one."""
    old = target.with_name(target.name + '.old')
    remove(old)
    displaced = target.exists() or target.is_symlink()
    if displaced:
        os.replace(target, old)
    try:
        os.replace(staged, target)
    except BaseException:
        # The installed one goes back where it was: a failure here leaves what worked before.
        if displaced:
            os.replace(old, target)
        raise
    remove(old)


def remove(path: Path) -> None:
    """Remove a directory, or the link or file in its place (an installation that was linked to a tree,
    then copied)."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path, ignore_errors=True)


def unpack(archive: Path, target: Path, *, top: bool = True, skipped: tuple[str, ...] = (), inner: bool = False) -> None:
    """Unpack a tar archive as `target`: the one directory it holds (`top`), or its files. With `inner`, the
    archive is the one tar archive a zip (a jar) holds."""
    staging = target.with_name(target.name + '.unpack')
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    if inner:
        with zipfile.ZipFile(archive) as outer:
            names = [name for name in outer.namelist() if name.endswith(('.txz', '.tar.xz', '.tar.gz', '.tgz'))]
            if len(names) != 1:
                raise Failure(f'{archive.name} does not hold one archive: {outer.namelist()}')
            with outer.open(names[0]) as stream, tarfile.open(fileobj=io.BytesIO(stream.read())) as source:
                source.extractall(staging, filter='data')
    else:
        with tarfile.open(archive) as source:
            members = [member for member in source if not member.name.startswith(skipped)]
            source.extractall(staging, members=members, filter='data')
    if top:
        entries = list(staging.iterdir())
        if len(entries) != 1 or not entries[0].is_dir():
            raise Failure(f'{archive.name} does not hold one directory: {[entry.name for entry in entries]}')
        staged = target.with_name(target.name + '.new')
        shutil.rmtree(staged, ignore_errors=True)
        os.replace(entries[0], staged)
        shutil.rmtree(staging)
    else:
        staged = staging
    replace_dir(staged, target)


def pins() -> dict[str, str]:
    """Which release of each program this version works with."""
    return ({DIRECTORIES.get(name, name): version for name, (version, _) in DOWNLOADS.items()}
            | {'mcp-tools': MATTERMOST_MCP[0].partition('==')[2], 'venv': ' '.join(required_packages())})


def required_packages() -> list[str]:
    lines = (ROOT / 'core/board-service/requirements.txt').read_text().splitlines()
    return [line for line in lines if line and not line.startswith('#')]


def version_of(name: str, directory: Path) -> tuple[str | None, str]:
    """Which release the program in `directory` is, as it says itself; or none, and why it does not run."""
    program, *arguments = PROBES[name]
    if name == 'venv':
        arguments += [package.partition('==')[0] for package in required_packages()]
    env = {variable: value for variable, value in os.environ.items() if variable not in FOREIGN.get(name, ())}
    try:
        done = run([directory / program, *arguments], env=env, timeout=60, check=False, cwd=directory)
    except (Failure, OSError) as error:
        return None, str(error)
    found = re.search(r'.*==.*' if name == 'venv' else r'\d+(\.\d+)+', done.stdout)
    return (found.group(), '') if found and not done.returncode else (None, (done.stderr or done.stdout).strip()[-300:])


def same(one: str, other: str) -> bool:
    """Whether two versions are one: 17.12.0 is 17.12."""
    return re.sub(r'(\.0)+(?![.\d])', '', one) == re.sub(r'(\.0)+(?![.\d])', '', other)


def digest(*what) -> str:
    return hashlib.sha256(json.dumps(what).encode()).hexdigest()[:8]


def python_directories(requirements: str, tools: list[str], python: str) -> dict[str, str]:
    """The names of the directories for the Python packages at these pins, with this release of Python."""
    return {'venv': f'venv-{python}-{digest(requirements)}',
            'mcp-tools': f'mcp-tools-{tools[0].partition("==")[2]}-{digest(tools, python)}'}


def adopt(base: Path) -> None:
    """Give the programs of an earlier version, which had <home>/opt/node itself for its Node, the layout of this one. They
    stay where whatever runs from them looks for them. One that is not the release which was installed there is somebody's own:
    it is set aside, and kept."""
    root, recorded = Install(base).root, Install(base).installed()
    python = recorded.get('python') or {}
    names = python_directories(python['requirements'], python['mattermost_mcp'], '3.12') if python else {}
    for name in PROBES:
        directory = root / name
        if directory.is_symlink() or not directory.is_dir():
            continue
        if name in ('venv', 'mcp-tools'):
            target = root / names.get(name, f'{name}-0-{digest("unfinished")}')
        else:
            called = next((download for download, there in DIRECTORIES.items() if there == name), name)
            release = re.fullmatch(r'(\S+) \((\w{8})\w*\)', (recorded.get('components') or {}).get(called) or '')
            found, _ = version_of(name, directory)
            if release and (found is None or same(found, release[1])):
                target = root / f'{name}-{release[1]}-{release[2]}'
            else:
                set_aside(directory, name, found)
                continue
        if target.exists():
            free_or_fail(target)
            remove(target)
        os.rename(directory, target)
        point(directory, target)


def set_aside(directory: Path, name: str, found: str | None) -> None:
    kept = directory.with_name(f'{name}-{found or "unknown"}-yours')
    remove(kept)
    os.rename(directory, kept)
    say(f'{directory} held {name} {found or "of a release it does not say"}, which Agensh did not install: it is kept as '
        f'{kept}, and Agensh has its own beside it')


def install_components(paths: Install, force: bool, keep_downloads: bool) -> dict[str, Path]:
    """Gitea, Mattermost, PostgreSQL, Node and the Gitea MCP server, at their pinned releases: the directory of each."""
    placed = {}
    for called, (version, sources) in DOWNLOADS.items():
        name = DIRECTORIES.get(called, called)
        # A release is what its pin says: the same release from another source is installed again.
        target = placed[name] = paths.root / f'{name}-{version}-{sources[machine()][1][:8]}'
        if target.is_dir():
            found, _ = version_of(name, target)
            if not force and found and same(found, version):
                continue
            free_or_fail(target)
            if found and not same(found, version):
                set_aside(target, name, found)
        archive = download(called, paths.root / 'cache')
        say(f'installing {called} {version}')
        if name == 'gitea':
            staged = target.with_name(target.name + '.new')
            remove(staged)
            staged.mkdir(parents=True)
            with lzma.open(archive) as source, (staged / 'gitea').open('wb') as output:
                shutil.copyfileobj(source, output, 1 << 20)
            (staged / 'gitea').chmod(0o755)
            replace_dir(staged, target)
        else:
            unpack(archive, target, top=name in ('mattermost', 'node'), inner=name == 'postgres',
                   skipped=MATTERMOST_SKIPPED if name == 'mattermost' else ())
        if name == 'mcp':
            (target / 'gitea-mcp').chmod(0o755)
    if not keep_downloads:
        shutil.rmtree(paths.root / 'cache', ignore_errors=True)
    return placed


def install_python_packages(paths: Install, force: bool) -> dict[str, Path]:
    """The board's dependencies in a Python environment of the skill's own, and the Mattermost MCP server as a uv tool: the
    directory of each. Both hold their own path, so each is made where it stays."""
    uv = paths.root / 'uv/uv'
    if not uv.exists():
        raise Failure(f'{uv} is missing: run install.sh, which installs uv first')
    requirements = ROOT / 'core/board-service/requirements.txt'
    placed = {name: paths.root / directory for name, directory in
              python_directories(requirements.read_text(), list(MATTERMOST_MCP), '.'.join(map(str, sys.version_info[:2]))).items()}
    wanted = pins()
    env = dict(os.environ, UV_PYTHON_INSTALL_DIR=str(paths.root / 'python'))
    for name, target in placed.items():
        if target.is_dir():
            found, _ = version_of(name, target)
            if not force and found and same(found, wanted[name]):
                continue
            free_or_fail(target)
            remove(target)
        what = "the board's Python packages" if name == 'venv' else 'the Mattermost MCP server'
        say(f'installing {what}')
        try:
            if name == 'venv':
                run([uv, 'venv', '--quiet', '--python', sys.executable, target], env=env, timeout=300, what='making the Python environment')
                run([uv, 'pip', 'install', '--quiet', '--python', target / 'bin/python', '-r', requirements], env=env,
                    timeout=900, what=f'installing {what}')
            else:
                command = [uv, 'tool', 'install', '--quiet', '--force', '--python', sys.executable, MATTERMOST_MCP[0]]
                for extra in MATTERMOST_MCP[1:]:
                    command += ['--with', extra]
                run(command, env=dict(env, UV_TOOL_DIR=str(target / 'tools'), UV_TOOL_BIN_DIR=str(target / 'bin')),
                    timeout=900, what=f'installing {what}')
        except BaseException:
            remove(target)
            raise
    return placed


def make_current(base: Path, placed: dict[str, Path]) -> None:
    """Have <home>/opt/<name> lead to these directories: what is started from then on is of them."""
    root = Install(base).root
    for name, target in placed.items():
        link = root / name
        if link.is_symlink() and link.resolve() == target.resolve():
            continue
        if link.is_symlink() and not link.resolve().is_relative_to(root):
            say(f"{link} led to {link.resolve()}, which is not Agensh's: it leads to Agensh's own now, and yours is left as it is")
        point(link, target)


def remove_former(base: Path, placed: dict[str, Path]) -> None:
    """Remove the programs of earlier versions: when nothing of this installation is at work that may start more of them, and
    then only those that nothing is running from (Gitea outlasts the teams)."""
    root = Install(base).root
    if any(at_work(base)):
        return
    prefix, running = os.fsencode(root) + b'/', set()
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            with contextlib.suppress(OSError):
                names = [*(entry / 'cmdline').read_bytes().split(b'\0'), os.readlink(os.fsencode(entry / 'exe'))]
                running |= {os.fsdecode(name[len(prefix):].split(b'/')[0]) for name in names if name.startswith(prefix)}
    for path in root.iterdir():
        if re.fullmatch(rf'({"|".join(PROBES)})-[0-9]\S*-[0-9a-f]{{8}}', path.name) and path.name not in running \
                and path.name not in [target.name for target in placed.values()]:
            remove(path)


ROUTER_SOURCES = ('package.json', 'package-lock.json', 'tsconfig.json')


def router_sources(router: Path) -> dict[str, bytes]:
    """What the router is built from, by name: its sources and what names its dependencies."""
    files = [router / name for name in ROUTER_SOURCES] + sorted((router / 'src').rglob('*.ts'))
    return {str(path.relative_to(router)): path.read_bytes() for path in files if path.is_file()}


def at_work(base: Path):
    """The command lines of what is running from this installation, one by one: a team has its supervisor, services and bridges
    from it, and starts more from there as it goes on. The server of Codex's status line, which an open Codex keeps, is none
    of them: it has all that it needs, and takes up a new version by itself (agensh/footer.py)."""
    home = re.escape(os.fsencode(base))
    named = re.compile(rb'(?:^|\0)' + home + rb'/(?:app(?:-[0-9]+)?|versions/[0-9]+|opt/venv[^/]*)/')
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            with contextlib.suppress(OSError):
                command = (entry / 'cmdline').read_bytes()
                if named.search(command) and not command.endswith(b'\0bar\0--mcp\0'):
                    yield command


def in_use(base: Path) -> set[Path]:
    """The installed trees that something is running from."""
    named = re.compile(rb'(?:^|\0)' + re.escape(os.fsencode(base)) + rb'/(app(?:-[0-9]+)?|versions/[0-9]+)/')
    return {(base / os.fsdecode(name)).resolve() for command in at_work(base) for name in named.findall(command)}


def free_or_fail(directory: Path) -> None:
    """What is running is not replaced under itself."""
    for entry in Path('/proc').iterdir():
        with contextlib.suppress(OSError):
            if entry.name.isdigit() and int(entry.name) != os.getpid() and os.fsencode(directory) + b'/' in (entry / 'cmdline').read_bytes():
                raise Failure(f'{directory} would be installed again, and process {entry.name} is running from it: a team '
                              '(`agensh tasks` lists them), or Gitea (`agensh gitea stop`). Install again when none is')


def links_free_or_fail(base: Path, placed: dict[str, Path]) -> None:
    """A team of an earlier version reaches its programs through the links, and not each in its own directory: they stay
    what they are until it has ended."""
    changed = [name for name, target in placed.items() if (base / 'opt' / name).resolve() != target.resolve()]
    if changed and any(command.startswith(os.fsencode(base / 'opt/venv/bin/python') + b'\0') and b'\0supervise\0' in command
                       for command in at_work(base)):
        raise Failure('a team is running that an earlier version of Agensh started (`agensh tasks` lists the teams), and it would '
                      f'have other programs from now on ({", ".join(changed)}). They are downloaded: install again when it has '
                      'ended. From this version on, a new one can be installed while teams run')


def trees(base: Path) -> list[Path]:
    """The installed trees. (An installation of 1.6.0 has them as <home>/app, <home>/app-2 and so on.)"""
    return [path for path in (*base.glob('versions/*'), *base.glob('app*'))
            if re.fullmatch('app(-[0-9]+)?|[0-9]+', path.name) and not path.is_symlink()]


def point(link: Path, target: Path) -> None:
    """Make `link` a link to `target`, in one step: what is started from then on is of that."""
    made = link.with_name(link.name + '.link')
    made.unlink(missing_ok=True)
    made.symlink_to(target.relative_to(link.parent) if target.is_relative_to(link.parent) else target)
    os.replace(made, link)


def point_app(app: Path, tree: Path) -> None:
    if app.is_dir() and not app.is_symlink():
        if app.resolve() in in_use(app.parent):
            raise Failure(f'a team is running from {app}, which an earlier version installed and this one replaces: '
                          'install again when it has ended (`agensh tasks` lists the teams)')
        remove(app)
    point(app, tree)


def install_app(base: Path, link: bool, build) -> Path:
    """This tree as <home>/app, which is a link: to a copy of it, or with `link` to the tree itself. `build(tree)`
    builds what a copy needs (the router) before <home>/app is the copy, so that an installation which works is not
    replaced by one that does not. The tree a team is running from stays where it is."""
    app = base / 'app'
    if link or ROOT in [tree.resolve() for tree in trees(base)]:
        build(ROOT)
        if app.resolve() != ROOT:
            point_app(app, ROOT)
        return app
    installed = Path(Install(base).installed().get('app') or app)
    staged = base / 'app.new'
    shutil.rmtree(staged, ignore_errors=True)
    staged.mkdir(parents=True)
    for part in APP_PARTS:
        source = ROOT / part
        if source.is_dir():
            shutil.copytree(source, staged / part, ignore=APP_IGNORED, symlinks=True)
        elif source.exists():
            shutil.copy2(source, staged / part)
    # The router as it was built here goes along, or the installed tree's when it was built from these very
    # sources: the build then has nothing to do, and needs no npm registry.
    router = staged / 'core/mini-router'
    for built in (ROOT / 'core/mini-router', installed / 'core/mini-router'):
        try:
            usable = ((built / 'dist/main.js').exists() and (built / 'node_modules').is_dir()
                      and (built == ROOT / 'core/mini-router' or router_sources(built) == router_sources(router)))
        except OSError:
            usable = False
        if usable:
            shutil.copytree(built / 'dist', router / 'dist', symlinks=True)
            shutil.copytree(built / 'node_modules', router / 'node_modules', symlinks=True)
            if built != ROOT / 'core/mini-router':
                os.utime(router / 'dist/main.js')       # built from what is here: newer than any of it
            break
    try:
        build(staged)
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    (base / 'versions').mkdir(exist_ok=True)
    tree = base / 'versions' / str(1 + max((int(tree.name) for tree in trees(base) if tree.name.isdigit()), default=0))
    os.replace(staged, tree)
    try:
        point_app(app, tree)
    except BaseException:
        remove(tree)
        raise
    return app


def starts_held(base: Path):
    """The lock every start of a team takes (agensh/cli.py, start_lock), held: none begins from a tree that is
    about to go. Closing what is returned lets it go."""
    (base / 'tasks').mkdir(parents=True, exist_ok=True)
    lock = (base / 'tasks/.start.lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def router_current(router: Path) -> bool:
    """Whether the router's build is newer than its sources and has its dependencies."""
    built = router / 'dist/main.js'
    if not built.exists() or not (router / 'node_modules/ws').is_dir() \
            or not (router / 'node_modules/@agentclientprotocol/sdk').is_dir():
        return False
    sources = [*(router / 'src').rglob('*.ts'), *(router / name for name in ROUTER_SOURCES)]
    return all(source.stat().st_mtime <= built.stat().st_mtime for source in sources if source.exists())


def build_router(paths: Install, app: Path, force: bool) -> None:
    router = app / 'core/mini-router'
    if not force and router_current(router):
        return
    say('building the router')
    env = dict(os.environ, PATH=f'{paths.node.parent}{os.pathsep}{os.environ.get("PATH", "")}')
    env.pop('NODE_OPTIONS', None)
    run([paths.npm, 'ci', '--include=dev', '--no-audit', '--no-fund'], cwd=router, env=env, timeout=900, what='npm ci for the router')
    run([paths.npm, 'run', 'build'], cwd=router, env=env, timeout=600, what='building the router')
    if not (router / 'dist/main.js').exists():
        raise Failure('the router did not build: core/mini-router/dist/main.js is missing')
    os.utime(router / 'dist/main.js')


def install_command(base: Path, app: Path) -> Path:
    """<home>/bin/agensh, which runs this installation's launcher whatever the caller's environment."""
    command = base / 'bin/agensh'
    write_text(command, '#!/bin/sh\n'
               '# The agensh command of this installation (install.sh wrote it).\n'
               f'AGENSH_HOME={shlex.quote(str(base))} exec {shlex.quote(str(app / "bin/agensh"))} "$@"\n', 0o755)
    # The default installation is also put on the user's PATH, where ~/.local/bin is on it; one installed
    # elsewhere is named by its path.
    local = Path.home() / '.local/bin'
    link = local / 'agensh'
    if base == (Path.home() / '.agensh').resolve() and local.is_dir():
        try:
            if link.is_symlink() and links_to_agensh(link):
                link.unlink()
            if link.is_symlink() or link.exists():
                say(f'{link} is something of your own: left as it is')
            else:
                link.symlink_to(command)
        except OSError as error:
            say(f'WARNING: the command is not linked into {local}: {error}')
    return command


def links_to_agensh(link: Path) -> bool:
    """Whether a link is to the command of an installation, one that is gone included."""
    try:
        return '(install.sh wrote it)' in link.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return os.readlink(link).endswith('/bin/agensh')


def harness_dirs() -> dict[str, Path]:
    """Where each harness keeps the user's own configuration, and with it the user's skills."""
    env = os.environ
    user = Path(env.get('HOME') or Path.home())
    return {'claude': Path(env.get('CLAUDE_CONFIG_DIR') or user / '.claude'),
            'codex': Path(env.get('CODEX_HOME') or user / '.codex'),
            'copilot': Path(env.get('COPILOT_HOME') or user / '.copilot')}


def harness_here(harness: str) -> bool:
    """Whether this system has the harness: its command is on PATH, or its configuration directory holds
    something besides the skill, which is put there for a harness that comes later too."""
    directory = harness_dirs()[harness]
    try:
        return bool(shutil.which(harness)) or any(entry.name != 'skills' for entry in directory.iterdir()) \
            or any(entry.name != 'agensh' for entry in (directory / 'skills').iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


# The agents' band of the Claude Code skill (agensh/skill/band/): a plugin that Claude Code loads from the skill's
# own folder and that draws a running team's agents above the prompt of the session that started the team.
# BAND_COMMAND is the file that tells it this installation's command.
BAND_FILES = ('.claude-plugin/plugin.json', 'hooks/hooks.json', 'hooks/register.tsx', 'types/index.d.ts')
BAND_COMMAND = 'hooks/installed.ts'


def install_band(directory: Path, command: Path, wanted: bool = True) -> None:
    """The agents' band beside the Claude Code skill in `directory`, reading the agents with `command`; or,
    not wanted, none: one that an earlier installation put there is removed."""
    if not wanted:
        for name in (*BAND_FILES, BAND_COMMAND):
            (directory / name).unlink(missing_ok=True)
        # What Claude Code itself wrote for the plugin it loaded from there (the plugin API's types).
        shutil.rmtree(directory / '.claude-plugin/types', ignore_errors=True)
        for name in ('.claude-plugin', 'hooks', 'types'):
            try:
                (directory / name).rmdir()
            except OSError:
                pass  # not there, or it holds something that is not the band's
        return
    for name in BAND_FILES:
        write_text(directory / name, (ROOT / 'agensh/skill/band' / name).read_text(encoding='utf-8'), 0o644)
    write_text(directory / BAND_COMMAND,
               '// Written by the Agensh installer: the command the band reads the agents with.\n'
               f'export const AGENSH = {json.dumps(str(command))}\n', 0o644)


# Copilot's status line, which shows the same agents there: Copilot has it from a command that its settings name.
STATUS_LINE = 'status-line.sh'
STATUS_SECONDS = 2


def change_settings(path: Path, text: str) -> None:
    """Write a harness's settings, with the mode they have. An OSError says why it cannot be done."""
    try:
        if path.exists() and not os.access(path, os.W_OK):
            raise PermissionError(0, 'it is write-protected')
        write_text(path.resolve(), text, stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600)
    except OSError as error:
        raise OSError(f'{path} cannot be changed: {error.strerror}') from error


def json_members(text: str) -> list[tuple[str, int, int]]:
    """The members of the object that a JSON text holds: the name of each, where it begins and where it ends."""
    decoder, blank = json.JSONDecoder(), re.compile(r'[ \t\r\n]*')
    skip = lambda at: blank.match(text, at).end()
    found, at = [], skip(text.index('{') + 1)
    while text[at] != '}':
        begin = at
        name, at = decoder.raw_decode(text, at)
        _, at = decoder.raw_decode(text, skip(skip(at) + 1))
        found.append((name, begin, at))
        at = skip(at)
        if text[at] == ',':
            at = skip(at + 1)
    return found


def with_member(text: str, name: str, value: dict) -> str:
    """The JSON object in `text` with one more member, written as its last one is; all else as it was."""
    members, opened = json_members(text), text.index('{') + 1
    lead = text[opened:members[0][1]] if members else '\n  '
    newline, indent = '\r\n' if '\r\n' in text else '\n', lead.rpartition('\n')[2]
    member = f'{json.dumps(name)}: ' + json.dumps(value, ensure_ascii=False, indent=(indent or None) if '\n' in lead else None)
    member = member.replace('\n', newline + indent)
    if members:
        return text[:members[-1][2]] + ',' + (lead or ' ') + member + text[members[-1][2]:]
    return text[:opened] + newline + indent + member + newline + text[text.index('}', opened):]


def without_member(text: str, name: str) -> str:
    """The JSON object in `text` without one of its members; all else as it was."""
    members = json_members(text)
    at = [member[0] for member in members].index(name)
    if at:
        return text[:members[at - 1][2]] + text[members[at][2]:]
    if len(members) > 1:
        return text[:members[0][1]] + text[members[1][1]:]
    return text[:text.index('{') + 1] + text[text.index('}', members[0][2]):]


def install_status_line(directory: Path, command: Path, wanted: bool = True) -> str | None:
    """The agents' bar as the status line of the Copilot whose skill is in `directory`: a script beside the
    skill, and the setting that names it. Says what was left alone: a status line of the user's own stays (one
    that runs the script too), and so do settings that are not JSON as this reads it. Not wanted, both go. An
    OSError says what cannot be read or written."""
    script, settings = directory / STATUS_LINE, directory.parents[1] / 'settings.json'
    entry = dict(type='command', command=shlex.quote(str(script)), refreshInterval=STATUS_SECONDS)
    advice = f'. To have them there, set its statusLine to the command {entry["command"]}, or run that from yours'
    if not wanted:
        script.unlink(missing_ok=True)
    stored = settings.read_bytes() if settings.exists() else b'{}\n'
    text = stored.decode('utf-8', 'replace')
    try:
        held = json.loads(stored.decode('utf-8'))
    except ValueError:
        held = None
    line = held.get('statusLine') if isinstance(held, dict) else None
    # The user's own `refreshInterval` for it stays.
    ours = isinstance(line, dict) and line.get('command') == entry['command']
    if not wanted:
        if ours:
            change_settings(settings, without_member(text, 'statusLine'))
        elif str(script) in text:
            return f'{settings} still runs {script}, which is gone: take that out of it'
        return None
    write_text(script, (ROOT / 'agensh/skill' / STATUS_LINE).read_text(encoding='utf-8')
               .replace('${AGENSH}', shlex.quote(str(command))).replace('${RUNS}', shlex.quote(str(command.parents[1] / 'runs'))), 0o755)
    if not isinstance(held, dict):
        return f'{settings} is not JSON that this can change' + advice
    if 'statusLine' in held:
        return None if ours or status_line_of(directory) else f'{settings} has a status line of your own' + advice
    try:
        change_settings(settings, with_member(text, 'statusLine', entry))
    except OSError as error:
        raise OSError(f'{error}{advice}') from error
    return None


# Codex's status line, which shows the same agents in the three rows it has: Codex reads it from an MCP server
# (agensh/footer.py) that its configuration names, twice: as a server, and as the status line's provider.
CODEX_SERVER = 'agensh'
CODEX_PROVIDER = dict(server=CODEX_SERVER, tool='agents')
SERVER_ENTRY, PROVIDER_ENTRY = ('mcp_servers', CODEX_SERVER), ('tui', 'status_line_provider')


def toml_statements(text: str) -> list[tuple[tuple[str, ...], str]]:
    """The statements of a TOML text, each with what it names (a table; a key, with the tables it stands in) and
    as it is written. A comment or a blank line is one that names nothing."""
    found, table, held = [], (), ''
    for line in re.findall(r'[^\n]*\n|[^\n]+', text):
        held += line
        try:
            value = tomllib.loads(held)
        except ValueError:
            continue                                # its value goes on in the next line
        name = ()
        while isinstance(value, dict) and len(value) == 1:
            (key, value), = value.items()
            name += (key,)
        if held.lstrip().startswith('['):
            table = name
        elif name:
            name = table + name
        found.append((name, held))
        held = ''
    return found


def toml_comment(statement: str) -> str:
    """The comment at the end of a statement, with the end of the line."""
    for found in re.finditer(r'[ \t]*(#|\r?\n\Z)', statement):
        try:
            if tomllib.loads(statement[:found.start()]) == tomllib.loads(statement):
                return statement[found.start():]
        except ValueError:
            continue                                # a # in a string
    return ''


def codex_config(text: str, server: dict | None, shown: bool = True) -> str:
    """The text of a Codex configuration with the skill's status line in it (`server`: how Codex starts it;
    `shown`: and as the one it shows), or without it. Everything else stays as it is written, comments too; a
    ValueError when the outcome would say anything else than what was there and this."""
    held, newline = tomllib.loads(text), '\r\n' if '\r\n' in text else '\n'
    servers, tui = held.setdefault('mcp_servers', {}), held.setdefault('tui', {})
    parts = toml_statements(text)
    if server is None:
        servers.pop(CODEX_SERVER, None)
        gone = [SERVER_ENTRY]
        if tui.get('status_line_provider') == CODEX_PROVIDER:
            del tui['status_line_provider']
            gone.append(PROVIDER_ENTRY)
        kept = []
        for name, written in parts:
            if not any(name[:len(entry)] == entry for entry in gone):
                kept.append(written)
                continue
            if written.lstrip().startswith('[') and kept and not kept[-1].strip():
                kept.pop()                          # the blank line that set the table apart
            if '#' in toml_comment(written):
                kept.append(toml_comment(written).lstrip())
        text = ''.join(kept)
    else:
        there = servers.setdefault(CODEX_SERVER, {})
        tables = [(PROVIDER_ENTRY, CODEX_PROVIDER)] if shown and 'status_line_provider' not in tui else []
        if there:
            text = ''.join(f'{name[-1]} = {json.dumps(server[name[-1]], ensure_ascii=False)}{toml_comment(written)}'
                           if name[:-1] == SERVER_ENTRY and name[-1] in server and there[name[-1]] != server[name[-1]] else written
                           for name, written in parts)
        else:
            tables.append((SERVER_ENTRY, server))
        there.update(server)
        for name, entry in tables:
            held[name[0]][name[1]] = entry
            text += '' if not text or text.endswith('\n') else newline
            text += (newline if text else '') + f'[{".".join(name)}]' + newline
            text += ''.join(f'{key} = {json.dumps(value, ensure_ascii=False)}{newline}' for key, value in entry.items())

    def filled(value: dict) -> dict:
        return {key: item for key, item in value.items() if item != {}}
    try:
        if filled(tomllib.loads(text)) == filled(held):
            return text
    except ValueError:
        pass                                        # an inline table, say, which takes no other key
    raise ValueError('its status line cannot be set without changing something else')


def install_codex_line(directory: Path, command: Path, wanted: bool = True) -> str | None:
    """The agents' bar as the status line of the Codex whose configuration is in `directory`. Says what was left
    alone: a status line the user has chosen (none, items of Codex's own that this one does not show, another
    provider, Codex's own after this one was there), a server of theirs that has the name. Not wanted, it is
    taken out again. An OSError says what cannot be read or written."""
    from .footer import ITEMS
    path = directory / 'config.toml'
    server = dict(command=str(command), args=['bar', '--mcp'])
    text = ''
    try:
        text = path.read_bytes().decode('utf-8') if path.exists() else ''
        held = tomllib.loads(text)
        there, tui = (held.get('mcp_servers') or {}).get(CODEX_SERVER), held.get('tui') or {}
        ours = isinstance(there, dict) and list(there.get('args') or [])[-2:] == server['args']
        chosen, items = tui.get('status_line_provider'), tui.get('status_line')
        if not wanted:
            if ours or (chosen == CODEX_PROVIDER and not there):
                change_settings(path, codex_config(text, None))
            return None
        if there and not ours:
            return f'{path} has an MCP server of yours named {CODEX_SERVER}'
        if chosen and chosen != CODEX_PROVIDER:
            return f'{path} names another provider for the status line'
        left = None
        if ours and not chosen:
            left = 'you have chosen another status line since it was installed (`/statusline` in Codex has this one)'
        elif items is not None and not (items and set(items) <= set(ITEMS)):
            left = f'{path} has a status line of your own choice'
        # Where Codex shows another, a server that an earlier installation entered still starts this one's command.
        if (ours and dict(there, **server) != there) or not (left or (ours and chosen)):
            change_settings(path, codex_config(text, server, shown=not left))
        return left
    except (ValueError, AttributeError, TypeError) as error:
        if wanted or CODEX_SERVER in text:
            return f'{path}: {error}'
    return None


# How a user calls the skill by its name in each harness. Codex takes no slash command but its own (0.180
# refuses `/agensh` before anything of the user's sees it); a skill is named with a `$` there.
CALLED = {'claude': '/agensh', 'codex': '$agensh', 'copilot': '/agensh'}
NAMES = {'claude': 'Claude Code', 'codex': 'Codex', 'copilot': 'Copilot'}
# From when on a harness that was set up while it runs shows a team: when it reads its settings again.
FIRST_SHOWN = {'codex': "Codex now has a status line that shows a team's agents: from the next `/clear` or new chat on",
               'copilot': "Copilot now has a status line that shows a team's agents: once it is started again "
                          '(`copilot --resume` goes on with the conversation)'}


def band_of(directory: Path) -> str | None:
    """The agents' band beside the Claude Code skill in `directory`, when it is there whole."""
    whole = all((directory / name).is_file() for name in (*BAND_FILES, BAND_COMMAND))
    return str(directory / 'hooks/register.tsx') if whole else None


def status_line_of(directory: Path) -> str | None:
    """The settings that name the skill's status line, when Copilot's do."""
    settings = directory.parents[1] / 'settings.json'
    try:
        line = json.loads(settings.read_text(encoding='utf-8')).get('statusLine')
        return str(settings) if str(directory / STATUS_LINE) in str(line.get('command')) else None
    except (OSError, ValueError, AttributeError):
        return None


def codex_line_of(directory: Path) -> str | None:
    """The configuration that names the skill's status line, when Codex's does."""
    try:
        held = tomllib.loads((directory / 'config.toml').read_text(encoding='utf-8'))
        return str(directory / 'config.toml') if (held.get('tui') or {}).get('status_line_provider') == CODEX_PROVIDER else None
    except (OSError, ValueError, AttributeError):
        return None


def install_skill(command: Path, harnesses: list[str], band: bool = True) -> dict[str, Path]:
    """The skill for each harness named: SKILL.md with this installation's command and the harness's name in
    it, so that the team it launches runs the harness it was called from. Claude Code's has the agents' band
    beside it, and Codex and Copilot a status line that shows the same, unless `band` says not: at once where
    the harness is on this system, else when it is first used (first_use). What cannot be written for one of
    them is said, and the others get theirs."""
    template = (ROOT / 'agensh/skill/SKILL.md').read_text(encoding='utf-8')
    written, here = {}, {harness: harness_here(harness) for harness in harnesses}
    places = {harness: directory / 'skills/agensh' for harness, directory in harness_dirs().items()}
    for harness, directory in ((harness, places[harness]) for harness in harnesses):
        # Harnesses whose `skills` are links to one folder share the skill: `agensh start` then finds out itself
        # which of them it was called from.
        sharing = [name for name in HARNESSES if places[name].resolve() == directory.resolve()]
        named = template if len(sharing) == 1 else template.replace(' --harness ${HARNESS}', '')
        text = (named.replace('${AGENSH}', shlex.quote(str(command)))
                .replace('${AGENSH_HOME}', str(command.parents[1])).replace('${HARNESS}', harness)
                .replace('${HARNESS_NAME}', ' or '.join(NAMES[name] for name in sharing)))
        try:
            if (directory / 'SKILL.md').exists() and not is_agensh_skill(directory / 'SKILL.md'):
                say(f'WARNING: {NAMES[harness]} does not get the skill: {directory} is a skill of your own')
                continue
            write_text(directory / 'SKILL.md', text, 0o644)
        except OSError as error:
            say(f'WARNING: {NAMES[harness]} does not get the skill: {error}')
            continue
        written[harness] = directory / 'SKILL.md'
        if harness == 'claude':
            left, _ = install_shown(harness, directory, command, band)
        else:
            with set_up_record(command.parents[1]) as record:
                if band and not here[harness]:
                    record.pop(harness, None)
                    say(f"{NAMES[harness]} is not on this system, as far as this sees: its settings are left alone. Once it "
                        "is, the first `agensh` command that is run from it has it show a team's agents")
                    continue
                left = set_up(record, harness, directory, command, band)
        if left and not band:
            say(f"what shows a team's agents in {NAMES[harness]} is not all removed: {left}")
        elif left:
            say(f"{NAMES[harness]} does not show a team's agents: {left}")
    return written


def install_shown(harness: str, directory: Path, command: Path, wanted: bool) -> tuple[str | None, bool]:
    """What shows a team's agents in a harness, put beside its skill in `directory` or taken away. Says what
    was left as it is, and whether that is for want of a file that can be read and written."""
    try:
        if harness == 'claude':
            install_band(directory, command, wanted)
            return None, False
        if harness == 'codex':
            return install_codex_line(directory.parents[1], command, wanted), False
        return install_status_line(directory, command, wanted), False
    except OSError as error:
        return str(error), True


# What is on record, by harness, of the settings of Codex and Copilot: `done`, also where something of the user's
# was left as it is; `declined` (--no-band); `failed`, where a file could not be written.
SET_UP = 'set-up.json'


@contextlib.contextmanager
def set_up_record(base: Path, wait: bool = True):
    """The record, held against every other command, and written when it is let go. None where another command
    holds it and this one is not to wait."""
    with (base / '.set-up.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
            return
        record = set_up_so_far(base)
        yield record
        write_json(base / SET_UP, record)


def set_up_so_far(base: Path) -> dict:
    record = read_json(base / SET_UP)
    return record if isinstance(record, dict) else {}


def set_up(record: dict, harness: str, directory: Path, command: Path, wanted: bool = True) -> str | None:
    """install_shown, with its outcome put into the record."""
    left, failed = install_shown(harness, directory, command, wanted)
    record[harness] = dict(state='declined' if not wanted else 'failed' if failed else 'done', left=left, at=stamp())
    return left


def first_use(harness: str) -> str | None:
    """Have Codex or Copilot show a team's agents when a command is first run from a session of it, for one
    that was not on this system when the skill was installed. Once: what the user takes out or changes
    afterwards stays so. Returns what is to be said of it, for the user."""
    base = home()
    command, directory = base / 'bin/agensh', harness_dirs()[harness] / 'skills/agensh'

    def settled(record: dict) -> bool:
        return isinstance(record.get(harness), dict) and record[harness].get('state') in ('done', 'declined')
    if settled(set_up_so_far(base)) or not skill_is_ours(directory, command):
        return None
    with set_up_record(base, wait=False) as record:
        if record is None or settled(record):
            return None
        said = (record.get(harness) or {}).get('left')
        left = set_up(record, harness, directory, command)
    if left:
        return None if left == said else f"{NAMES[harness]} does not show a team's agents: {left}"
    return FIRST_SHOWN[harness]


def is_agensh_skill(skill: Path) -> bool:
    """Whether a SKILL.md is one that an installation wrote, this one or another."""
    text = skill.read_text(encoding='utf-8', errors='replace')
    return '\nname: agensh\n' in text and '/bin/agensh' in text


def skill_is_ours(directory: Path, command: Path) -> bool:
    """Whether there is a skill in `directory` and it is this installation's: it names its command."""
    skill = directory / 'SKILL.md'
    return skill.is_file() and shlex.quote(str(command)) in skill.read_text(encoding='utf-8')


def uninstall(base: Path) -> None:
    """Take the skill out of the harnesses, with its entries in their settings, and the command off the PATH.
    The installation's own directory stays: it holds the repository of every task."""
    command = base / 'bin/agensh'
    places = [(harness, directory / 'skills/agensh') for harness, directory in harness_dirs().items()]
    places += [(harness, Path(path).parent) for harness, path in (Install(base).installed().get('skills') or {}).items()]
    for harness, directory in dict.fromkeys(places):
        skill = directory / 'SKILL.md'
        try:
            if skill.exists() and not skill_is_ours(directory, command):
                say(f'the skill in {directory} is not of this installation: left as it is')
                continue
            left, _ = install_shown(harness, directory, command, False)
            if skill.exists():
                skill.unlink()
                say(f'removed the skill for {NAMES[harness]}: {directory}')
            if directory.is_dir():
                if any(directory.iterdir()):
                    say(f'{directory} holds files that are not of the skill: left as it is')
                else:
                    directory.rmdir()
                    if not harness_here(harness):
                        with contextlib.suppress(OSError):      # the directories the skill alone was in
                            directory.parent.rmdir()
                            directory.parents[1].rmdir()
        except OSError as error:
            left = str(error)
        if left:
            say(f'WARNING: {NAMES[harness]}: {left}')
    link = Path.home() / '.local/bin/agensh'
    if link.is_symlink() and os.readlink(link) == str(command):
        try:
            link.unlink()
            say(f'removed {link}')
        except OSError as error:
            say(f'WARNING: {link} is still there: {error}')
    (base / SET_UP).unlink(missing_ok=True)
    if base.is_dir():
        say(f'{base} is still there, with the programs, and with the repository and the results of every task. When you '
            f'need none of it: `{shlex.quote(str(command))} gitea stop`, then remove the directory')


def check(paths: Install) -> list[str]:
    """What does not run of what was installed, or is another release than this version works with (nothing: the
    installation is usable)."""
    problems = [f'{name} is missing' for name in paths.missing()]
    git = git_problem()
    if git:
        problems.append(git)
    if problems:
        return problems
    for name, version in pins().items():
        found, why = version_of(name, paths.programs[name])
        called = next((called for called, there in DIRECTORIES.items() if there == name), name)
        if found is None:
            problems.append(f'{called} does not run: {why}')
        elif not same(found, version):
            problems.append(f'{called} in {paths.programs[name]} is {found}, and this version of Agensh works with {version}: '
                            f'run {ROOT}/install.sh, which puts that beside it')
    return problems


def renew_gitea(going: bool) -> None:
    """Start the Gitea that is running anew when another release has been installed for it, unless a run is `going` in it."""
    from .gitea import Gitea
    try:
        said = Gitea().renew(going)
        if said:
            say(said)
    except Failure as error:
        say(f'WARNING: Gitea was stopped for its new release and does not start: {error}')


def install(base: Path, harnesses: list[str] | None, link: bool = False, force: bool = False,
            keep_downloads: bool = False, components_only: bool = False, band: bool = True) -> dict:
    machine()
    check_home(base)
    problem = git_problem()
    if problem:
        raise Failure(problem)
    paths = Install(base)
    paths.root.mkdir(parents=True, exist_ok=True)
    (base / HOME_MARKER).touch()
    # Only this user enters the skill's home: it holds every task's credentials. A root user's is open to
    # being entered (not listed), because PostgreSQL then runs as another user and needs its binaries.
    base.chmod(0o711 if os.geteuid() == 0 else 0o700)
    with starts_held(base):
        adopt(base)
    placed = install_components(paths, force, keep_downloads) | install_python_packages(paths, force)
    links_free_or_fail(base, placed)
    paths = Install(base, programs=placed)
    record = dict(paths.installed(), components={name: f'{version} ({sources[machine()][1][:12]})'
                                                 for name, (version, sources) in DOWNLOADS.items()},
                  python=dict(requirements=(ROOT / 'core/board-service/requirements.txt').read_text(), mattermost_mcp=list(MATTERMOST_MCP)))
    if components_only:
        # What does not change with this tree, for an image's build to keep in a layer of its own.
        make_current(base, placed)
        write_json(paths.manifest, record, 0o644)
        return dict(record, command='', skills={})
    # Not at the top of this file: an image's build has only some of this tree when it installs the components.
    from . import signin
    if not signin.into_mattermost(paths.mattermost / 'client'):
        say("WARNING: Mattermost's page is not as expected: its sign-in form is not filled in for you")

    def build(tree: Path) -> None:
        build_router(paths, tree, force)
        problems = check(Install(base, tree, placed))
        if problems:
            raise Failure('this version does not run here, and what was installed is as it was:\n  ' + '\n  '.join(problems))

    with starts_held(base):
        app = install_app(base, link, build)
        make_current(base, placed)
        command = install_command(base, app)
        # What nobody runs from any more goes; what a team is running from does with a later installation.
        from .cli import harness_module, running
        going = bool(running())
        if not going:
            used = in_use(base)
            for tree in trees(base):
                if tree.resolve() != app.resolve() and tree.resolve() not in used:
                    remove(tree)
            remove_former(base, placed)
        renew_gitea(going)
    kept = [tree.name for tree in trees(base) if tree.resolve() != app.resolve()]
    if kept:
        say('the team that is running now goes on with the version it was started with; what is started from now on has this one')
    chosen = list(HARNESSES) if harnesses is None else harnesses
    workers = harness_module()
    if not any(harness_here(name) for name in HARNESSES) and not any(workers.harness_binary(name) for name in workers.HARNESSES):
        say('WARNING: no worker harness found. Install and sign in to Claude Code, Codex, Copilot, Pi or OpenCode.')
    new = [harness for harness in chosen if not (harness_dirs()[harness] / 'skills/agensh/SKILL.md').exists()]
    skills = install_skill(command, chosen, band)
    record = dict(record, app=str(app), link=link,
                  command=str(command), skills={name: str(path) for name, path in skills.items()},
                  band=band_of(skills['claude'].parent) if band and 'claude' in skills else None,
                  status_line=status_line_of(skills['copilot'].parent) if 'copilot' in skills else None,
                  codex_line=codex_line_of(skills['codex'].parents[2]) if 'codex' in skills else None,
                  installed_at=stamp())
    write_json(paths.manifest, record, 0o644)
    return dict(record, new=new, left_out=[name for name in chosen if name not in skills])


def parse_harnesses(value: str | None) -> list[str] | None:
    if value is None:
        return None
    if value in ('none', ''):
        return []
    if value == 'all':
        return list(HARNESSES)
    names = [name.strip() for name in value.split(',') if name.strip()]
    unknown = sorted(set(names) - set(HARNESSES))
    if unknown:
        raise Failure(f'--harness: {", ".join(unknown)} is not one of {", ".join(HARNESSES)}, all or none')
    return names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='install.sh', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--home', help='install under this directory instead of ~/.agensh (AGENSH_HOME)')
    parser.add_argument('--harness', help='the harnesses to install the skill for: a comma-separated list of '
                        'claude, codex and copilot, `all` (the default: also for one that comes later), or `none`')
    parser.add_argument('--no-band', action='store_true', help="leave out the agents' band of the Claude Code "
                        'skill (a plugin in the skill\'s folder that shows a running team\'s agents above the '
                        'prompt) and the status lines of Codex and Copilot (which show the same), and remove what was installed '
                        'of them before')
    parser.add_argument('--uninstall', action='store_true', help='take the skill out of the harnesses, with its entries '
                        "in Codex's and Copilot's settings; the installation's directory, with every task's repository, stays")
    parser.add_argument('--link', action='store_true', help='use this tree in place instead of copying it')
    parser.add_argument('--force', action='store_true', help='install again what is already installed')
    parser.add_argument('--keep-downloads', action='store_true', help='keep the downloaded archives')
    parser.add_argument('--components-only', action='store_true',
                        help='install only what is downloaded (Gitea, Mattermost, PostgreSQL, Node, the MCP '
                             'servers, the Python packages): for an image build, which adds this tree after')
    args = parser.parse_args(argv)
    if args.home:
        os.environ['AGENSH_HOME'] = str(Path(args.home).expanduser().resolve())
    base = home()
    try:
        if args.uninstall:
            if args.harness is not None:
                raise Failure('--uninstall takes the skill out of every harness: it does not go with --harness')
            uninstall(base)
            return 0
        record = install(base, parse_harnesses(args.harness), args.link, args.force, args.keep_downloads,
                         args.components_only, band=not args.no_band)
    except (Failure, OSError) as error:
        sys.stderr.write(f'install.sh: {error}\n')
        return 1
    if args.components_only:
        say(f'components installed under {base / "opt"}')
        return 0
    say(f'installed under {base}')
    found = shutil.which('agensh')
    on_path = found and os.path.realpath(found) == os.path.realpath(record['command'])
    say(f'the command: {record["command"]}' + ('' if on_path else ' (`agensh` alone does not find it: it is not on your PATH)'))
    for harness, path in record['skills'].items():
        say(f'the skill for {harness}, called with {CALLED[harness]} <task>: {path}'
            + (' (a session that is open now does not know it yet: start a new one)' if harness in record['new'] else ''))
    if record.get('band'):
        say(f"the agents' band for Claude Code (above the prompt of the session that started a team, while "
            f"it runs): {record['band']}")
    if record.get('codex_line'):
        say(f"the agents' bar for Codex (its status line, while a team runs that was started from the session; from "
            f"Codex's next start or `/clear` on): {record['codex_line']}")
    if record.get('status_line'):
        say(f"the agents' bar for Copilot (under the prompt of the session that started a team, while it runs; "
            f"from Copilot's next start on): the statusLine of {record['status_line']}")
    if not record['skills'] and not record['left_out']:
        say('no skill installed (--harness none)')
    if stat.S_IMODE(base.stat().st_mode) & 0o077 and os.geteuid() != 0:
        say(f'WARNING: {base} can be entered by other users')
    if record['left_out']:
        say(f'WARNING: without the skill: {", ".join(NAMES[name] for name in record["left_out"])} (above is why)')
    return 1 if record['left_out'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
