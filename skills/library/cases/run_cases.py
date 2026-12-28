#!/usr/bin/env python3
"""Run a tester's cases against a repository (skills/library/tester.py). Standard library only.

A case is a directory cases/<area>/<name>/ in a suite, holding case.json ({"command": ..., "grounds": ...}) and
files/, the test files it needs at their paths in the repository. For each case the runner puts its files in place
(it never replaces a file the repository has), runs its command (with bash) from the repository root with a time limit, and
removes the files again. A case passes when its command exits 0.

Testers and workers run it, and the skill scores released suites with it (--reset, --json). It prints one line
per case and "ran=N failed=M invalid=K skipped=S" last; exit status 1 when a case fails. The --json file is removed
first and written only once every case has a result, so a run that fails leaves none. --failed-in names such a file
of an earlier run: only the cases that failed in it are run.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import subprocess
import sys
import tempfile
import time

CASE_KEYS = {"command", "grounds"}
FILE_BYTES = 256 * 1024
CASE_BYTES = 1024 * 1024
OUTPUT_HEAD, OUTPUT_TAIL = 8 * 1024, 24 * 1024
SHELL = shutil.which("bash") or "sh"


def cases(suite: Path) -> dict:
    """Case ids (<area>/<name>) and their directories, in name order."""
    return {f"{path.parent.parent.name}/{path.parent.name}": path.parent
            for path in sorted((suite / "cases").glob("*/*/case.json")) if path.is_file()}


def case_files(directory: Path) -> list:
    """The case's files as (repository path, bytes), or ValueError for a file it may not carry."""
    found, total = [], 0
    root = directory / "files"
    if root.is_symlink():
        raise ValueError("files is a link")
    for path in sorted(root.rglob("*")) if root.is_dir() else []:
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"files/{path.relative_to(root)} is not a regular file")
        if path.is_dir():
            continue
        relative = PurePosixPath(path.relative_to(root).as_posix())
        if relative.parts[0] == ".git":
            raise ValueError(f"files/{relative} is inside .git")
        data = path.read_bytes()
        if len(data) > FILE_BYTES:
            raise ValueError(f"files/{relative} has {len(data):,} bytes; the limit is {FILE_BYTES:,}")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"files/{relative} is not UTF-8 text") from None
        total += len(data)
        found.append((str(relative), data))
    if total > CASE_BYTES:
        raise ValueError(f"the case's files have {total:,} bytes; the limit is {CASE_BYTES:,}")
    return found


def load(directory: Path) -> dict:
    """A validated case: its command, grounds and files."""
    try:
        value = json.loads((directory / "case.json").read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read case.json ({error})") from None
    if not isinstance(value, dict) or set(value) != CASE_KEYS:
        raise ValueError('case.json must be {"command": ..., "grounds": ...}')
    for key in sorted(CASE_KEYS):
        if not isinstance(value[key], str) or not value[key].strip():
            raise ValueError(f"case.json needs a non-empty {key}")
    return dict(command=value["command"], grounds=value["grounds"], files=case_files(directory))


def digest(directory: Path) -> str:
    """The case's content: case.json and its files. An edited case is a new case."""
    hasher = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file() and not p.is_symlink()):
        hasher.update(str(path.relative_to(directory).as_posix()).encode() + b"\0" + path.read_bytes() + b"\0")
    return hasher.hexdigest()


def shown(output) -> str:
    """What a case has printed: its beginning and its end, when it is long."""
    left_out = output.seek(0, os.SEEK_END) - OUTPUT_HEAD - OUTPUT_TAIL
    output.seek(0)
    if left_out <= 0:
        return output.read().decode("utf-8", "replace")
    head = output.read(OUTPUT_HEAD).decode("utf-8", "replace")
    output.seek(-OUTPUT_TAIL, os.SEEK_END)
    return head + f"\n… ({left_out:,} bytes not shown) …\n" + output.read().decode("utf-8", "replace")


def git(repo: Path, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def restore(repo: Path):
    """The repository's committed tree and nothing else, whatever a case has left there."""
    try:
        git(repo, "reset", "-q", "--hard")
        git(repo, "clean", "-ffdq")
    except subprocess.CalledProcessError:
        # A directory without the right to write in it, say (Go's module cache has such).
        subprocess.run(["chmod", "-R", "u+rwX", "--", str(repo)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(repo, "reset", "-q", "--hard")
        git(repo, "clean", "-ffdq")


def run_case(case: dict, repo: Path, timeout: float) -> dict:
    clash = [path for path, _ in case["files"] if os.path.lexists(repo / path)]
    if clash:
        return dict(status="INVALID", reason="its files would replace " + ", ".join(clash))
    written, made = [], []
    began = time.monotonic()
    try:
        for path, data in case["files"]:
            target = repo / path
            if not target.parent.resolve().is_relative_to(repo.resolve()):
                return dict(status="INVALID", reason=f"its file {path} would be written outside the repository")
            missing, parent = [], target.parent
            try:
                while not parent.is_dir():
                    missing.append(parent)
                    parent = parent.parent
                for directory in reversed(missing):
                    directory.mkdir()
                    made.append(directory)
                target.write_bytes(data)
            except OSError as error:
                # A file the case cannot place (a parent that is a file, say) makes the case invalid, not the run.
                return dict(status="INVALID", reason=f"its file {path} cannot be placed ({error.strerror})")
            written.append(target)
        with tempfile.TemporaryFile() as output:
            # No file of more than 1 GiB, what it prints among them: a program that runs away would fill the disk.
            process = subprocess.Popen([SHELL, "-c", 'ulimit -f 1048576; exec "$0" -c "$1"', SHELL, case["command"]], cwd=repo, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code, timed_out = process.wait(timeout=timeout), False
            except subprocess.TimeoutExpired:
                code, timed_out = None, True
            # What the case started in the background ends with it, whether it passed or not.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if timed_out:
                code = process.wait()
            text = shown(output)
    finally:
        for target in written:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                shutil.rmtree(target, ignore_errors=True)       # the case has put a directory in its place
        for directory in reversed(made):
            try:
                directory.rmdir()
            except OSError:
                pass
    passed = code == 0 and not timed_out
    return dict(status="PASS" if passed else "FAIL", exit=code, timed_out=timed_out,
                seconds=round(time.monotonic() - began, 1), output=text)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("ids", nargs="*", help="cases to run, as <area>/<name> (default: all)")
    parser.add_argument("--suite", type=Path, default=Path(__file__).resolve().parent,
                        help="the suite (default: the one this file is in, as a released suite has it)")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="the repository (default: this directory)")
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds per case")
    parser.add_argument("--budget", type=float, default=600.0,
                        help="seconds for the whole run; later cases are skipped")
    parser.add_argument("--reset", action="store_true",
                        help="restore the repository's committed tree before each case and at the end")
    parser.add_argument("--json", type=Path, help="write every case's result here")
    parser.add_argument("--failed-in", type=Path, help="run only the cases that failed in this earlier --json file")
    parser.add_argument("-v", "--verbose", action="store_true", help="show each case's output")
    args = parser.parse_args()
    found = cases(args.suite)
    unknown = [case for case in args.ids if case not in found]
    if unknown:
        parser.error("no such case: " + ", ".join(unknown))
    selected = args.ids or list(found)
    if args.failed_in:
        earlier = json.loads(args.failed_in.read_text())["cases"]
        selected = [case for case in selected if earlier.get(case, {}).get("status") == "FAIL"]
    if args.json:
        args.json.unlink(missing_ok=True)
    results, end = {}, time.monotonic() + args.budget
    for case_id in selected:
        if time.monotonic() >= end:
            result = dict(status="SKIPPED", reason="the run's time limit was reached")
        else:
            try:
                case = load(found[case_id])
            except ValueError as error:
                result = dict(status="INVALID", reason=str(error))
            else:
                try:
                    if args.reset:
                        restore(args.repo)
                    result = run_case(case, args.repo, min(args.timeout, max(1.0, end - time.monotonic())))
                except subprocess.CalledProcessError as error:
                    result = dict(status="INVALID", reason="what an earlier case left cannot be removed: "
                                                           + error.stderr.decode("utf-8", "replace").strip()[-300:])
        result["digest"] = digest(found[case_id])
        results[case_id] = result
        detail = (f": {result['reason']}" if "reason" in result
                  else f" ({result['seconds']}s{', timed out' if result.get('timed_out') else ''})")
        print(f"{result['status']} {case_id}{detail}", flush=True)
        if args.verbose and "output" in result:
            print(result["output"].rstrip() + "\n", flush=True)
    if args.reset:
        try:
            restore(args.repo)
        except subprocess.CalledProcessError:
            pass        # the cases have their results
    counts = {status: sum(r["status"] == status for r in results.values())
              for status in ("PASS", "FAIL", "INVALID", "SKIPPED")}
    print(f"ran={counts['PASS'] + counts['FAIL']} failed={counts['FAIL']} invalid={counts['INVALID']} "
          f"skipped={counts['SKIPPED']}", flush=True)
    if args.json:
        args.json.write_text(json.dumps(dict(cases=results), indent=1) + "\n")
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
