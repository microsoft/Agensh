#!/usr/bin/env python3
"""Freeze a team's `main` as a DeepSWE submission.

A DeepSWE submission is one patch: the committed difference from the task's base commit to the team's
`main`, binary changes included. Nothing is committed on a worker's behalf: what is not on `main` is not in
it. The patch is recorded with the tree it must produce, so that the grading can tell that it applied to
exactly what the team had (grading.py, PatchReplayAgent):

    model.patch         `git diff --binary --full-index <base> <head>`
    submission.json     base_commit, head_commit, tree_id (the head's tree), patch_sha256, patch_bytes

    submission.py freeze --from-dir <repository> --base <commit> --head <commit or ref> --out-dir <directory>
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

QUOTED = re.compile(rb'\\([0-7]{3}|.)', re.S)
ESCAPES = {b'a': b'\a', b'b': b'\b', b'f': b'\f', b'n': b'\n', b'r': b'\r', b't': b'\t', b'v': b'\v'}


class NotFrozen(Exception):
    """The submission could not be made."""


def unquote(name: bytes) -> bytes:
    """A path as Git writes it in a patch: in double quotes with C escapes when it has unusual bytes."""
    if not name.startswith(b'"'):
        return name
    return QUOTED.sub(lambda m: bytes([int(m[1], 8)]) if len(m[1]) == 3 else ESCAPES.get(m[1], m[1]), name[1:-1])


def created_paths(patch: bytes) -> list[bytes]:
    """The paths a Git patch creates (new files, and the targets of renames and copies), relative to the
    repository: where the patch is replayed, whatever is in their place makes way for them."""
    paths, current = [], None
    for line in patch.split(b'\n'):
        if line.startswith(b'diff --git '):
            rest = line[len(b'diff --git '):]
            if rest.startswith(b'"'):
                second = rest.index(b' "', 1) + 1 if b'" "' in rest else rest.index(b' b/') + 1
                current = unquote(rest[second:])[2:]
            else:
                half = (len(rest) - 1) // 2
                current = rest[half + 1:][2:] if rest[:half][2:] == rest[half + 1:][2:] else None
        elif line.startswith(b'new file mode ') and current is not None:
            paths.append(current)
        elif line.startswith((b'rename to ', b'copy to ')):
            paths.append(unquote(line.split(b' to ', 1)[1]))
    return paths


def git_environment(scratch: Path) -> dict[str, str]:
    """Git with a configuration of this command's own, in place of the user's and the system's: their
    attribute rules, diff settings and filters must not shape a patch."""
    settings = scratch / 'gitconfig'
    settings.write_text('[core]\n\tattributesFile = /dev/null\n\thooksPath = /dev/null\n[safe]\n\tdirectory = *\n'
                        '[diff]\n\tnoprefix = false\n\tmnemonicPrefix = false\n\trenames = true\n')
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return dict(env, GIT_CONFIG_GLOBAL=str(settings), GIT_CONFIG_NOSYSTEM='1', GIT_ATTR_NOSYSTEM='1',
                GIT_TERMINAL_PROMPT='0')


def freeze(repository: Path, base: str, head: str, directory: Path) -> dict:
    """Write <directory>/model.patch and submission.json for `head` of the repository; returns the record."""
    repository, directory = Path(repository).resolve(), Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='deepswe-freeze-') as scratch:
        env = git_environment(Path(scratch))

        def git(*arguments: str, **options):
            return subprocess.run(['git', '-C', str(repository), *arguments], env=env, **options)

        resolved = git('rev-parse', '--verify', '--quiet', f'{head}^{{commit}}', capture_output=True, text=True)
        if resolved.returncode:
            raise NotFrozen(f'{head} is no commit of {repository}')
        commit = resolved.stdout.strip()
        if git('merge-base', '--is-ancestor', base, commit, capture_output=True).returncode:
            raise NotFrozen(f'{commit} does not descend from the base commit {base}')
        partial = directory / 'model.patch.partial'
        try:
            with partial.open('wb') as output:
                done = git('diff', '--binary', '--full-index', '--no-ext-diff', '--no-textconv', '--no-color',
                           base, commit, '--', stdout=output, stderr=subprocess.PIPE)
            if done.returncode:
                raise NotFrozen(f'git diff failed: {done.stderr.decode(errors="replace").strip()[-300:]}')
            partial.chmod(0o644)
            partial.replace(directory / 'model.patch')
        finally:
            partial.unlink(missing_ok=True)
        tree = git('rev-parse', f'{commit}^{{tree}}', capture_output=True, text=True, check=True).stdout.strip()
    patch = directory / 'model.patch'
    record = dict(base_commit=base, head_commit=commit, tree_id=tree,
                  patch_sha256=hashlib.sha256(patch.read_bytes()).hexdigest(), patch_bytes=patch.stat().st_size,
                  captured_at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'))
    (directory / 'submission.json').write_text(json.dumps(record, indent=2) + '\n')
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    freezing = commands.add_parser('freeze', help='a repository\'s commit as model.patch and submission.json')
    freezing.add_argument('--from-dir', type=Path, required=True, help='the git repository')
    freezing.add_argument('--base', required=True, help='the task\'s base commit')
    freezing.add_argument('--head', default='HEAD', help='what to submit (default HEAD)')
    freezing.add_argument('--out-dir', type=Path, required=True, help='where the submission is written')
    args = parser.parse_args(argv)
    try:
        record = freeze(args.from_dir, args.base, args.head, args.out_dir)
    except (NotFrozen, subprocess.CalledProcessError) as error:
        sys.stderr.write(f'[freeze] {error}\n')
        return 1
    print(f'[freeze] {record["head_commit"][:12]}: {record["patch_bytes"]} bytes, sha256 {record["patch_sha256"][:16]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
