"""Freeze a team's `main` as a submission: the graded outputs, as `main` has them.

    artifacts.tar       every graded output's files, at the absolute path the task names (without the leading /)
    submission.json     base_commit, head_commit, the outputs (whether each is there, its files and bytes) and the
                        archive's hash

An output that is not on `main` is recorded as absent, and is absent for the grader too (grading.py). Of an output that
is the whole workspace, the files the task gave and `main` no longer has are recorded (`removed`).
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import tempfile

from tasks.deepswe.submission import NotFrozen, git_environment


def freeze(repository: Path, base: str, head: str, outputs: list, directory: Path) -> dict:
    """Write <directory>/artifacts.tar and submission.json for the commit `head`; returns the record."""
    with tempfile.TemporaryDirectory(prefix='tbscience-freeze-') as scratch:
        env = git_environment(Path(scratch))

        def git(*arguments: str) -> bytes:
            done = subprocess.run(['git', '-C', str(repository), *arguments], env=env, capture_output=True)
            if done.returncode:
                raise NotFrozen(f'git {arguments[0]} failed: {done.stderr.decode(errors="replace").strip()[-300:]}')
            return done.stdout

        git('merge-base', '--is-ancestor', base, head)
        # What a .gitattributes on main would have `git archive` leave out or rewrite is the team's output all the same.
        attributes = repository / os.fsdecode(git('rev-parse', '--git-path', 'info/attributes')).strip()
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text('* -export-ignore -export-subst\n')
        records, partial = [], directory / 'artifacts.tar.partial'
        with tarfile.open(partial, 'w', format=tarfile.PAX_FORMAT) as archive:
            for path, place in outputs:
                record = dict(path=path, place=place, present=False, files=0, bytes=0)
                records.append(record)
                whole = place == '.'
                if whole:
                    given, kept = (set(os.fsdecode(git('ls-tree', '-r', '-z', '--name-only', commit)).split('\0')) for commit in (base, head))
                    record['removed'] = sorted(given - kept)
                if not git('ls-tree', '-r', '-z', head, *([] if whole else ['--', place])):
                    continue
                record['present'] = True
                with tarfile.open(fileobj=io.BytesIO(git('-c', 'tar.umask=0022', 'archive', '--format=tar', head,
                                                                 *([] if whole else ['--', place])))) as tree:
                    for member in tree:
                        if not PurePosixPath(member.name).is_relative_to(place):
                            continue                # a directory that leads to the output
                        member.name = str(PurePosixPath(path) / PurePosixPath(member.name).relative_to(place)).lstrip('/')
                        member.pax_headers.pop('path', None)       # a long name's, which would be written in its place
                        member.uid = member.gid = 0
                        member.uname = member.gname = 'root'
                        archive.addfile(member, tree.extractfile(member) if member.isfile() else None)
                        if not member.isdir():
                            record['files'] += 1
                            record['bytes'] += member.size
        partial.chmod(0o644)
        partial.replace(directory / 'artifacts.tar')
        (directory / 'changes.txt').write_bytes(git('diff', '--stat=200', base, head))
    data = (directory / 'artifacts.tar').read_bytes()
    record = dict(base_commit=base, head_commit=head, outputs=records, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
                  captured_at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'))
    (directory / 'submission.json').write_text(json.dumps(record, indent=2) + '\n')
    return record
