"""Two workers, two files and one rule: a + b must not exceed 10.

A rejected push to a local bare repository stands in for a refused pull request
merge. The workers are scripted; the Git operations and board notes are real.
"""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core" / "board-service"))
from shared_lessons import SharedLessons
from verifier import verify_note


def git(repo, *args):
    # Do not inherit a caller's Git directory, hooks, signing rules or remote URL rewrites.
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Example",
            "-c",
            "user.email=worker@example.invalid",
            *args,
        ],
        cwd=repo,
        text=True,
        stderr=subprocess.STDOUT,
        env={
            "PATH": os.environ["PATH"],
            "LC_ALL": "C",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TEMPLATE_DIR": "",
        },
    ).strip()


def push(repo):
    try:
        git(repo, "push", "--porcelain", "origin", "HEAD:main")
    except subprocess.CalledProcessError as error:
        reasons = ("[rejected] (fetch first)", "[rejected] (non-fast-forward)")
        if error.returncode != 1 or not any(
            reason in error.output for reason in reasons
        ):
            raise
        print(f"  {repo.name} push rejected: main moved")
        return False
    print(f"  {repo.name} push accepted")
    return True


def settings(repo, ref):
    return tuple(int(git(repo, "show", f"{ref}:{name}")) for name in ("a", "b"))


def check(repo):
    a, b = settings(repo, "HEAD")
    passed = a + b <= 10
    evidence = f"{a} + {b} = {a + b} (limit 10)"
    print(f"  {repo.name} check: {evidence} {'passed' if passed else 'failed'}")
    return passed, evidence


async def post(board, worker, kind, content):
    note, reason = verify_note({"type": kind, "content": content})
    if note is None:
        raise ValueError(f"Invalid {kind}: {reason}")
    if await board.note(worker, **note) is None:
        raise ValueError(f"Board rejected {kind}: {content}")
    print(f"  worker{worker} {kind}: {content}")


async def run_case(root, b, order, expected):
    print(f"\na = 6, b = {b}; {order[0]} pushes first")
    tasks = {"a": 6, "b": b}
    board = SharedLessons("recheck")
    git(root, "init", "-b", "main", "seed")
    seed = root / "seed"
    for name in tasks:
        (seed / name).write_text("0\n")
    git(seed, "add", "a", "b")
    git(seed, "commit", "-m", "Start both settings at zero")
    git(root, "clone", "--bare", "seed", "team.git")

    # Both workers finish their own checks before either pushes. Claims are advisory, not locks.
    workers = {}
    for worker in (1, 2):
        repo = root / f"worker{worker}"
        git(root, "clone", "team.git", repo.name)
        git(repo, "switch", "-c", "change")
        claimed = {e["content"] for e in await board.read() if e["type"] == "CLAIM"}
        name = next(task for task in tasks if task not in claimed)
        await post(board, worker, "CLAIM", name)
        (repo / name).write_text(f"{tasks[name]}\n")
        git(repo, "commit", "-am", f"Set {name} to {tasks[name]}")
        passed, evidence = check(repo)
        if not passed:
            raise AssertionError("Both changes must pass on their own")
        workers[name] = worker, repo, evidence

    for name in order:
        worker, repo, evidence = workers[name]
        accepted = push(repo)
        if accepted != (name == order[0]):
            raise AssertionError(
                "Only the first push should go through without a merge"
            )
        if not accepted:
            print(f"  {repo.name} merging origin/main and checking again")
            git(repo, "fetch", "origin")
            git(repo, "merge", "--no-edit", "origin/main")
            passed, evidence = check(repo)
            if not passed:
                await post(board, worker, "FAIL", f"After merging main: {evidence}")
                continue
            if not push(repo):
                raise AssertionError("The retry should succeed after the merge")
        await post(
            board,
            worker,
            "UPDATE_SUMMARY",
            f"files={name} | idea=set {name} to {tasks[name]} | evidence={evidence}",
        )

    final = settings(root / "team.git", "main")
    print(f"  main: {final}")
    if final != expected:
        raise AssertionError(f"Expected main to contain {expected}, got {final}")
    notes = await board.read()
    for name, value in zip(("a", "b"), expected):
        worker = workers[name][0]
        kinds = [e["type"] for e in notes if e["thread_id"] == worker]
        outcome = "UPDATE_SUMMARY" if value else "FAIL"
        if kinds != ["CLAIM", outcome]:
            raise AssertionError(
                f"Expected worker{worker} to claim and post {outcome}, got {kinds}"
            )


async def main():
    for b, order, expected in [
        (4, "ab", (6, 4)),
        (4, "ba", (6, 4)),
        (5, "ab", (6, 0)),
        (5, "ba", (0, 5)),
    ]:
        with tempfile.TemporaryDirectory() as directory:
            await run_case(Path(directory), b, order, expected)
    print("\nAll four cases passed, including the two expected recheck failures.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except subprocess.CalledProcessError as error:
        sys.exit(f"{error}\n{error.output}")
