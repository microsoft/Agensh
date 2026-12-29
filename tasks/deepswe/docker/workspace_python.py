#!/usr/bin/env python3
"""Make the Python packages a task's image installed in development mode follow a worker's own checkout.

A DeepSWE task's image has the task's repository at /app and, for a Python project, the project installed
from it in development mode (`pip install -e`): its site-packages name /app, so that `import <package>`
takes the package from there. A team's workers each work in a copy of that checkout, somewhere else: there,
unchanged, their tests would import the code in /app, not the code they are changing. This rewrites the two
forms such an install takes, so that a process of a worker's session takes the package from the worker's
copy, and every other process from /app as before:

    <site>/<name>.pth                     a line that is a directory under /app (hatch, pdm, flit, setuptools'
                                          own older form) becomes a line that adds the same directory of the
                                          session's checkout
    <site>/__editable___<name>_finder.py  setuptools' finder: its MAPPING and NAMESPACES, which name
                                          directories under /app, are re-read for the session's checkout

Both ask <site>/_agensh_workspace.py (written here) where the session's checkout is: AGENT_WORKSPACE, which
every worker session has (core/agent/acp_bridge.py), or else, for a process whose environment was emptied,
the checkout its working directory is in. Anything else that names /app is reported and left as it is.

    workspace_python.py apply  [--template /app] [--runs /opt/agensh/runs] [--record FILE]    (as root, at build)
    workspace_python.py verify [--record FILE]     in a copy of the checkout, each rewritten install resolves
                                                   into the copy; exit 1 when one does not
"""

from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HELPER = '_agensh_workspace'
MARKER = '# ---- agensh: the session\'s own checkout (tasks/deepswe/docker/workspace_python.py)'
RECORD = '/opt/deepswe/workspace_python.json'
# Not looked into: what is no file system of the image's, and the skill's own Python.
SKIPPED = ('/proc', '/sys', '/dev', '/run', '/tmp', '/opt/agensh')
FINDER = re.compile(r'__editable___.+_finder\.py')
# A .pth line this has rewritten.
REWRITTEN = re.compile(rf'import {HELPER}; {HELPER}\.add\((.+)\)')

HELPER_SOURCE = '''\
"""Where this process's copy of the task's checkout is (agensh: tasks/deepswe/docker/workspace_python.py).

This image installed its packages in development mode from TEMPLATE. A team's workers each work in a copy of
that checkout; a process of a worker's session takes those packages from the worker's copy, and any other
process from TEMPLATE, as the image had it.
"""
import os
import sys

TEMPLATE = %(template)r
# A run keeps its workers' checkouts in RUNS/<run>/work/<worker>.
RUNS = %(runs)r


def workspace():
    named = os.environ.get('AGENT_WORKSPACE')
    if named and os.path.isabs(named) and os.path.isdir(named):
        return named.rstrip('/') or '/'
    # A process whose environment was emptied: by the checkout it runs in.
    try:
        here = os.getcwd().split('/')
    except OSError:
        return TEMPLATE
    runs = RUNS.split('/')
    if here[:len(runs)] == runs and len(here) >= len(runs) + 3 and here[len(runs) + 1] == 'work':
        return '/'.join(here[:len(runs) + 3])
    return TEMPLATE


def path(original):
    """`original`, a path in TEMPLATE, in this process's checkout."""
    if original == TEMPLATE or original.startswith(TEMPLATE + '/'):
        return workspace() + original[len(TEMPLATE):]
    return original


def add(original):
    """What a .pth line that names a directory does, for that directory of this process's checkout."""
    entry = path(original)
    if os.path.exists(entry) and entry not in sys.path:
        sys.path.append(entry)
'''

FINDER_BLOCK = f'''

{MARKER}
import {HELPER}
MAPPING = {{_name: {HELPER}.path(_path) for _name, _path in MAPPING.items()}}
NAMESPACES = {{_name: [{HELPER}.path(_path) for _path in _paths] for _name, _paths in NAMESPACES.items()}}
'''


def inside(path: str, template: str) -> bool:
    return path == template or path.startswith(template + '/')


def site_directories() -> list[Path]:
    """Every site-packages and dist-packages directory of the image, the checkout's own included."""
    found = []
    for directory, names, _ in os.walk('/'):
        if directory in SKIPPED:
            names[:] = []
            continue
        names[:] = [name for name in names if not os.path.islink(os.path.join(directory, name))]
        if os.path.basename(directory) in ('site-packages', 'dist-packages'):
            found.append(Path(directory))
            names[:] = []
    return sorted(found)


def rewrite_pth(file: Path, template: str) -> tuple[list[str], list[str]]:
    """Rewrite the .pth file's lines that are directories of the checkout; returns those directories (the
    ones an earlier pass rewrote too), and what else in it names the checkout."""
    try:
        lines = file.read_text(encoding='utf-8').split('\n')
    except (UnicodeDecodeError, OSError):
        return [], [f'{file}: cannot be read as text']
    moved, left, changed = [], [], False
    for index, line in enumerate(lines):
        entry = line.rstrip()
        if not entry or entry.startswith('#'):
            continue
        if entry.startswith(('import ', 'import\t')):
            done = REWRITTEN.fullmatch(entry)
            if done:
                moved.append(ast.literal_eval(done.group(1)))
            elif template in entry:
                left.append(f'{file}: {entry[:200]}')
        elif inside(entry, template):
            lines[index] = f'import {HELPER}; {HELPER}.add({entry!r})'
            moved.append(entry)
            changed = True
    if changed:
        file.write_text('\n'.join(lines), encoding='utf-8')
    return moved, left


def declared(text: str, name: str):
    """The value a module's source first gives `name` at its top level, when that is a literal."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    for node in tree.body:
        targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets if isinstance(node, ast.Assign) else []
        if any(isinstance(target, ast.Name) and target.id == name for target in targets) and node.value is not None:
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return None
    return None


def rewrite_finder(file: Path, template: str) -> tuple[dict | None, list[str]]:
    """Have setuptools' editable finder re-read its directories for the session's checkout; returns the
    packages it finds in the checkout (None when it names none)."""
    try:
        text = file.read_text(encoding='utf-8')
    except (UnicodeDecodeError, OSError):
        return None, [f'{file}: cannot be read as text']
    mapping, namespaces = declared(text, 'MAPPING'), declared(text, 'NAMESPACES')
    if not isinstance(mapping, dict) or not isinstance(namespaces, dict) \
            or not all(isinstance(paths, list) for paths in namespaces.values()):
        return None, [f'{file}: names {template} in a form that is not known'] if template in text else []
    named = {name: path for name, path in mapping.items() if isinstance(path, str) and inside(path, template)}
    spaces = any(isinstance(path, str) and inside(path, template) for paths in namespaces.values() for path in paths)
    if not named and not spaces:
        return None, []
    if MARKER not in text:
        file.write_text(text.rstrip('\n') + '\n' + FINDER_BLOCK, encoding='utf-8')
        # The compiled module is the unchanged one's.
        for compiled in (file.parent / '__pycache__').glob(file.stem + '.*.pyc'):
            compiled.unlink(missing_ok=True)
    return named, []


def apply(template: str, runs: str, record: Path) -> dict:
    report: dict = dict(template=template, sites=[], left=[])
    for site in site_directories():
        entry: dict = dict(site=str(site), paths=[], packages={})
        for file in sorted(site.iterdir()):
            if file.is_symlink() or not file.is_file():
                continue
            if file.suffix == '.pth':
                moved, left = rewrite_pth(file, template)
                entry['paths'] += moved
                report['left'] += left
            elif FINDER.fullmatch(file.name):
                named, left = rewrite_finder(file, template)
                entry['packages'].update(named or {})
                report['left'] += left
                if named is not None:
                    entry.setdefault('finders', []).append(file.name)
        if entry['paths'] or entry.get('finders'):
            (site / f'{HELPER}.py').write_text(HELPER_SOURCE % dict(template=template, runs=runs), encoding='utf-8')
            report['sites'].append(entry)
    # What else points into the checkout from outside it: reported, and left as it is.
    for directory, names, files in os.walk('/'):
        if directory in SKIPPED or inside(directory, template):
            names[:] = []
            continue
        for name in [*names, *files]:
            path = os.path.join(directory, name)
            if os.path.islink(path) and inside(os.readlink(path), template):
                report['left'].append(f'{path}: a link to {os.readlink(path)}')
        names[:] = [name for name in names if not os.path.islink(os.path.join(directory, name))]
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(report, indent=2) + '\n')
    record.chmod(0o644)
    return report


def interpreter(site: Path) -> str | None:
    """The Python whose packages the directory holds: <prefix>/lib/pythonX.Y/site-packages is
    <prefix>/bin/pythonX.Y's; Debian's dist-packages are its own Pythons'."""
    version = re.fullmatch(r'python(\d+\.\d+)', site.parent.name)
    prefix = site.parent.parent.parent
    candidates = []
    if version:
        candidates += [prefix / 'bin' / f'python{version.group(1)}', Path('/usr/bin') / f'python{version.group(1)}']
    candidates += [prefix / 'bin/python3', Path('/usr/bin/python3')]
    return next((str(candidate) for candidate in candidates if os.access(candidate, os.X_OK)), None)


PROBE = '''
import importlib.util, json, sys
names = json.loads(sys.argv[1])
found = {}
for name in names:
    try:
        spec = importlib.util.find_spec(name)
    except Exception as error:
        spec = None
    found[name] = (spec.origin or (list(spec.submodule_search_locations or [None])[0])) if spec else None
print(json.dumps(dict(path=sys.path, found=found)))
'''


def verify(record: Path) -> int:
    """In a copy of the checkout, as a worker's session names it, every rewritten install resolves into the
    copy; outside any session it resolves into the checkout itself, as the image had it."""
    if not record.is_file():
        print(f'workspace_python: {record} is missing: the image was not prepared', file=sys.stderr)
        return 1
    report = json.loads(record.read_text())
    template = report['template']
    if not report['sites']:
        print('workspace_python: the image has no development-mode install to follow a checkout')
        return 0
    failures = []
    with tempfile.TemporaryDirectory(prefix='agensh-workspace-') as scratch:
        copy, nowhere = os.path.join(scratch, 'copy'), os.path.join(scratch, 'nowhere')
        subprocess.run(['cp', '-a', '--no-preserve=ownership', template, copy], check=True)
        # Run from a directory that holds nothing: the directory a Python runs in is on its path.
        os.mkdir(nowhere)
        for site in report['sites']:
            python = interpreter(Path(site['site']))
            if python is None:
                failures.append(f'{site["site"]}: no Python found for it')
                continue
            for where, environment in ((copy, dict(AGENT_WORKSPACE=copy)), (template, {})):
                env = {key: value for key, value in os.environ.items() if key != 'AGENT_WORKSPACE'}
                done = subprocess.run([python, '-c', PROBE, json.dumps(sorted(site['packages']))], cwd=nowhere,
                                      env=dict(env, **environment), capture_output=True, text=True)
                if done.returncode:
                    failures.append(f'{site["site"]}: {python} failed: {done.stderr.strip()[-300:]}')
                    continue
                seen = json.loads(done.stdout)
                for directory in site['paths']:
                    expected = where + directory[len(template):]
                    if expected not in seen['path']:
                        failures.append(f'{site["site"]}: {directory} is not on the path as {expected}')
                for name, directory in site['packages'].items():
                    expected = where + directory[len(template):]
                    origin = seen['found'].get(name)
                    if not origin or not origin.startswith(expected):
                        failures.append(f'{site["site"]}: {name} resolves to {origin}, not into {expected}')
    for failure in failures:
        print(f'workspace_python: {failure}', file=sys.stderr)
    if not failures:
        count = sum(len(site['paths']) + len(site['packages']) for site in report['sites'])
        print(f'workspace_python: {count} development-mode install(s) follow a session\'s checkout')
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    applying = commands.add_parser('apply', help='rewrite the image\'s development-mode installs')
    applying.add_argument('--template', default='/app', help='the checkout the image installed from')
    applying.add_argument('--runs', default='/opt/agensh/runs', help='where runs keep the workers\' checkouts')
    applying.add_argument('--record', default=RECORD, help='where what was done is recorded')
    verifying = commands.add_parser('verify', help='check the rewritten installs in a copy of the checkout')
    verifying.add_argument('--record', default=RECORD)
    args = parser.parse_args(argv)
    if args.command == 'verify':
        return verify(Path(args.record))
    template = args.template.rstrip('/')
    if not os.path.isdir(template) or shutil.which('cp') is None:
        print(f'workspace_python: {template} is not a directory', file=sys.stderr)
        return 1
    report = apply(template, args.runs.rstrip('/'), Path(args.record))
    for site in report['sites']:
        print(f'workspace_python: {site["site"]}: {", ".join([*site["paths"], *sorted(site["packages"])])}')
    for left in report['left']:
        print(f'workspace_python: left as it is: {left}')
    if not report['sites']:
        print(f'workspace_python: nothing in the image is installed in development mode from {template}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
