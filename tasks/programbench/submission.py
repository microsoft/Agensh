#!/usr/bin/env python3
"""Export a team's `main` as a ProgramBench submission.

ProgramBench's evaluator unpacks `<run>/<task>/submission.tar.gz` into the cleanroom's /workspace, deletes
any `./executable`, runs `./compile.sh` and tests the `./executable` that builds. So a submission is the
committed tree of the team's `main` (`git archive`: no repository metadata, nothing uncommitted), with
`compile.sh` at its root and without a root `executable`: one the team committed is stripped, so that the
evaluator must build it.

    submission.py export --from-dir <repository> [--ref <ref>] --task <task id> --out-dir <run>
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

BANNED_ROOT_ENTRIES = ('executable',)

# For a main without a root compile.sh: the team's sources still get a build attempt.
DEFAULT_COMPILE_SH = """#!/bin/sh
set -e
cd "$(dirname "$0")"
if [ -f Makefile ] || [ -f makefile ]; then
    make
    exit $?
fi
SRCS=$(find . -name '*.c' -not -path './tests/*' -not -path './test/*' 2>/dev/null | sort)
if [ -n "$SRCS" ]; then
    ${CC:-cc} -O2 -I. -Isrc -o executable $SRCS -lm ${LDLIBS:-}
    exit $?
fi
echo "compile.sh: no Makefile and no C sources found" >&2
exit 1
"""


def _run(command, **options):
    return subprocess.run(command, check=True, **options)


def _relative(path: str) -> str:
    # A tar listing names a member "name" or "./name"; a leading dot of the name itself stays.
    return path[2:] if path.startswith('./') else path


def roots(archive: Path) -> set:
    listing = subprocess.run(['tar', '-tzf', str(archive)], capture_output=True, text=True, check=True).stdout
    return {_relative(line.strip()).split('/', 1)[0] for line in listing.splitlines() if _relative(line.strip()).strip('/')}


def _repack(archive: Path, change) -> None:
    """Unpack the archive, let `change(stage)` edit what it holds, and pack it again as `git archive` packs:
    root-owned members (the evaluator unpacks as root and then runs Git in the workspace, which refuses one
    owned by another user) and no `./` member."""
    with tempfile.TemporaryDirectory(prefix='pbench-repack-', dir=archive.parent) as scratch:
        stage = Path(scratch) / 'stage'
        stage.mkdir()
        _run(['tar', '-xzf', str(archive), '-C', str(stage)])
        change(stage)
        entries = sorted(path.name for path in stage.iterdir())
        packed = Path(scratch) / 'repacked.tar.gz'
        # Nothing left is an empty archive: tar makes one only from an empty list of names.
        _run(['tar', '-C', str(stage), '--owner=0', '--group=0', '--numeric-owner', '-czf', str(packed),
              *(['--', *entries] if entries else ['-T', '/dev/null'])])
        packed.replace(archive)


def strip_banned(archive: Path) -> list[str]:
    """Remove a root `executable` the team committed; similarly named files elsewhere stay."""
    present = sorted(roots(archive) & set(BANNED_ROOT_ENTRIES))
    if not present:
        return []

    def strip(stage: Path) -> None:
        for name in BANNED_ROOT_ENTRIES:
            path = stage / name
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists() or path.is_symlink():
                path.unlink()

    _repack(archive, strip)
    return present


def ensure_compile_sh(archive: Path) -> bool:
    """Give a submission without a root compile.sh the Make/C fallback. An empty main gets it too: the
    submission is then evaluated (and builds nothing) rather than lost."""
    if 'compile.sh' in roots(archive):
        return False

    def stage_default(stage: Path) -> None:
        script = stage / 'compile.sh'
        script.write_text(DEFAULT_COMPILE_SH)
        script.chmod(0o755)

    _repack(archive, stage_default)
    return True


def export(repository: Path, task: str, out_dir: Path, ref: str = 'HEAD') -> Path:
    """Write <out_dir>/<task>/submission.tar.gz from `ref` of the repository; returns the archive."""
    repository = Path(repository).resolve()
    destination = Path(out_dir) / task
    destination.mkdir(parents=True, exist_ok=True)
    archive = destination / 'submission.tar.gz'
    # The export's own Git configuration, in place of the operator's: their attribute rules (line endings,
    # export-ignore) must not change what a submission holds.
    with tempfile.TemporaryDirectory(prefix='pbench-export-') as scratch:
        settings = Path(scratch) / 'gitconfig'
        settings.write_text('[core]\n\tattributesFile = /dev/null\n[safe]\n\tdirectory = *\n')
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_GLOBAL=str(settings), GIT_CONFIG_NOSYSTEM='1', GIT_ATTR_NOSYSTEM='1')
        # Written whole or not at all: a failed archive leaves no empty submission behind.
        partial = archive.with_suffix('.partial')
        # What a .gitattributes on main would have `git archive` leave out or rewrite is the team's submission all the same.
        attributes = Path(subprocess.run(['git', '-C', str(repository), 'rev-parse', '--path-format=absolute', '--git-path', 'info/attributes'],
                                         env=env, capture_output=True, text=True, check=True).stdout.strip())
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text('* -export-ignore -export-subst\n')
        try:
            with partial.open('wb') as output:
                _run(['git', '-C', str(repository), 'archive', '--format=tar.gz', ref], stdout=output, env=env)
            partial.replace(archive)
        finally:
            partial.unlink(missing_ok=True)
    stripped = strip_banned(archive)
    if stripped:
        print(f'[export] stripped pre-built artifact(s) from the submission: {stripped}')
    if ensure_compile_sh(archive):
        print('[export] WARNING: main has no root compile.sh; the default one was staged so that the '
              "team's sources still get a build attempt")
    print(f'[export] wrote {archive} ({archive.stat().st_size} bytes); root entries: {sorted(roots(archive))}')
    return archive


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    exporting = commands.add_parser('export', help='a repository\'s ref as <run>/<task>/submission.tar.gz')
    exporting.add_argument('--from-dir', type=Path, required=True, help='the git repository')
    exporting.add_argument('--ref', default='HEAD', help='what to export (default HEAD)')
    exporting.add_argument('--task', required=True, help='the ProgramBench task id')
    exporting.add_argument('--out-dir', type=Path, required=True, help='the run\'s output directory')
    args = parser.parse_args(argv)
    try:
        export(args.from_dir, args.task, args.out_dir, args.ref)
    except subprocess.CalledProcessError as error:
        sys.stderr.write(f'[export] {error}\n')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
