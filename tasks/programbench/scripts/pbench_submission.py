#!/usr/bin/env python3
# Move cleanroom assets into a fresh workspace and export committed source for eval.
# Keep the reference executable outside the repository; submissions contain a root
# compile.sh and exclude the root executable so the evaluator must rebuild it.

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import uuid
from pathlib import Path


def _run(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def _redact(text: str, url: str) -> str:
    userinfo = urllib.parse.urlsplit(url).netloc.rpartition("@")[0]
    if userinfo:
        user, _, pw = userinfo.partition(":")
        secret = pw or user
        for s in sorted({userinfo, secret, urllib.parse.unquote(secret)} - {""},
                        key=len, reverse=True):
            text = text.replace(s, "***")
    return re.sub(r"://[^/\s@]+@", "://***@", text)


DOCKER = os.environ.get("PBENCH_DOCKER", "docker").split()

BANNED_ROOT_ENTRIES = ("executable",)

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


def _relative(path: str) -> str:
    # A tar listing names a member "name" or "./name"; a leading dot of the name itself stays.
    return path[2:] if path.startswith("./") else path


def _roots(dest: Path) -> set:
    listing = subprocess.run(
        ["tar", "-tzf", str(dest)], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    return {_relative(p.strip()).split("/", 1)[0] for p in listing if _relative(p.strip()).strip("/")}


def _repack(dest: Path, change) -> None:
    """Unpack the archive, let `change(stage)` edit what it holds, and pack it again as `git archive` packs:
    root-owned members (the evaluator unpacks as root and then runs Git in the workspace, which refuses one
    owned by another user) and no `./` member. Written beside the archive it replaces: the output may be on
    another filesystem than the temporary directory, where a rename cannot go."""
    with tempfile.TemporaryDirectory(prefix="pbench-repack-", dir=dest.parent) as tmp:
        stage = Path(tmp) / "stage"
        stage.mkdir()
        _run(["tar", "-xzf", str(dest), "-C", str(stage)])
        change(stage)
        entries = sorted(path.name for path in stage.iterdir())
        out = Path(tmp) / "repacked.tar.gz"
        # Nothing left (a main that held only what is stripped) is an empty archive: tar makes one only from
        # an empty list of names.
        _run(["tar", "-C", str(stage), "--owner=0", "--group=0", "--numeric-owner", "-czf", str(out),
              *(["--", *entries] if entries else ["-T", "/dev/null"])])
        out.replace(dest)


def _ensure_compile_sh(dest: Path) -> bool:
    # Supply the legacy Make/C fallback when an export lacks compile.sh. An empty main gets it too: the
    # submission is then evaluated (and builds nothing) rather than lost as an export failure.
    if "compile.sh" in _roots(dest):
        return False

    def stage_default(stage: Path) -> None:
        sh = stage / "compile.sh"
        sh.write_text(DEFAULT_COMPILE_SH)
        sh.chmod(0o755)

    _repack(dest, stage_default)
    print("[export] WARNING: submission had no root compile.sh; staged the default "
          "so the team's sources still get a build attempt")
    return True


def _strip_banned(dest: Path) -> None:
    # Strip only root-level artifacts; similarly named source assets remain valid.
    present = sorted(_roots(dest) & set(BANNED_ROOT_ENTRIES))
    if not present:
        return

    def strip(stage: Path) -> None:
        for name in BANNED_ROOT_ENTRIES:
            path = stage / name
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists() or path.is_symlink():
                path.unlink()

    _repack(dest, strip)
    print(f"[export] STRIPPED pre-built artifact(s) from submission: {present}")


def export_from_dir(repo_dir: Path, task: str, out_dir: Path, env: dict | None = None) -> Path:
    # git archive excludes uncommitted files and repository metadata by construction.
    repo_dir = repo_dir.resolve()
    if not (repo_dir / ".git").exists():
        sys.exit(f"[export] {repo_dir} is not a git repo (no .git)")

    dest_dir = out_dir / task
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "submission.tar.gz"

    # Written whole or not at all: a failed archive leaves no empty submission behind.
    partial = dest.with_suffix(".partial")
    try:
        with partial.open("wb") as f:
            _run(
                ["git", "-C", str(repo_dir), "archive", "--format=tar.gz", "HEAD"],
                stdout=f, env=env,
            )
        partial.replace(dest)
    finally:
        partial.unlink(missing_ok=True)

    _strip_banned(dest)
    _ensure_compile_sh(dest)

    roots = _roots(dest)
    if "compile.sh" not in roots:
        sys.exit(
            f"[export] FATAL: submission has no root-level compile.sh "
            f"(top entries: {sorted(roots)[:8]}). ProgramBench eval requires "
            f"./compile.sh at the workspace root."
        )
    print(f"[export] wrote {dest} ({dest.stat().st_size} bytes); "
          f"root entries: {sorted(roots)}")
    return dest


def _git_environment(tmp: Path, *repositories: Path) -> dict:
    # The export's own Git configuration, in place of the operator's: their attribute rules (line
    # endings, export-ignore) must not change what a submission holds. It names the repositories the
    # caller gave as safe: a stack's repository on disk belongs to the Gitea container's user, and Git
    # reads another user's repository only when the reader's configuration says so (a clone's source
    # gets nothing from the command line).
    def quoted(path: Path) -> str:
        return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'

    names = {path for repository in repositories for path in (repository, repository.resolve())}
    config = tmp / "gitconfig"
    config.write_text("[core]\n\tattributesFile = /dev/null\n[safe]\n"
                      + "".join(f"\tdirectory = {quoted(path)}\n" for path in sorted(names)))
    return dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1")


def export_from_gitea(url: str, task: str, out_dir: Path, ref: str = "HEAD") -> Path:
    with tempfile.TemporaryDirectory(prefix="pbench-clone-") as tmp:
        clone_dir = Path(tmp) / "repo"
        cmd = ["git", "clone", "--quiet", "--depth", "1"]
        if ref != "HEAD":
            cmd += ["--branch", ref]
        source = urllib.parse.urlsplit(url)
        trusted = [clone_dir]
        if source.scheme == "file":
            trusted.append(Path(urllib.parse.unquote(source.path)))
        env = _git_environment(Path(tmp), *trusted)
        p = subprocess.run(cmd + [url, str(clone_dir)],
                           capture_output=True, text=True, errors="replace", env=env)
        if p.returncode != 0:
            sys.exit(f"[export] git clone failed (exit {p.returncode}): "
                     f"{_redact(p.stderr.strip(), url)}")
        return export_from_dir(clone_dir, task, out_dir, env=env)


def seed_from_image(image: str, into_dir: Path, bin_out: Path | None = None) -> Path:
    into_dir.mkdir(parents=True, exist_ok=True)
    container_name = f"agensh-pbench-seed-{uuid.uuid4().hex}"
    cid = subprocess.run(
        [*DOCKER, "create", "--name", container_name, image], capture_output=True, text=True, check=True
    ).stdout.strip()
    try:
        tar_proc = subprocess.Popen(
            [*DOCKER, "cp", f"{cid}:/workspace/.", "-"], stdout=subprocess.PIPE
        )
        _run(["tar", "-xf", "-", "-C", str(into_dir)], stdin=tar_proc.stdout)
        tar_proc.stdout.close()
        if tar_proc.wait() != 0:
            sys.exit(f"[seed] docker cp from {image} failed")
    finally:
        subprocess.run([*DOCKER, "rm", "-f", container_name], capture_output=True)

    exe = into_dir / "executable"
    # Separate the reference before the seed is committed; the runner sets mode 0111.
    if exe.exists():
        if bin_out is None:
            bin_out = into_dir.parent / "bin" / "executable"
        bin_out.parent.mkdir(parents=True, exist_ok=True)
        os.replace(exe, bin_out)
        print(f"[seed] moved reference binary OUT of repo → {bin_out} "
              f"(mounted 0111; never committed)")
    else:
        print("[seed] WARN: no /workspace/executable found in cleanroom image")

    dotgit = into_dir / ".git"
    if dotgit.exists():
        shutil.rmtree(dotgit, ignore_errors=True)
        print("[seed] stripped cleanroom .git (fresh history for the team)")

    print(f"[seed] repo seed (docs + assets + compile.sh, NO binary) ready at {into_dir}")
    return into_dir


def main(argv=None):
    ap = argparse.ArgumentParser(description="pbench_submission.py — ProgramBench submission export/feed pipeline.\n\nProgramBench's I/O contract (measured from ProgramBench/src/programbench/eval/eval.py\n+ container.py):\n\n  INPUT  (seed): the cleanroom image `programbench/<task>:task_cleanroom_v6`\n                 has under /workspace the reference binary (0111) + docs + compile.sh template.\n                 The agent team must, in its own Gitea repo, rebuild the codebase based on these materials.\n\n  OUTPUT (export): after the run, the agent team's Gitea repo HEAD = the full codebase\n                 (including compile.sh at the root). eval streams submission.tar.gz into the container via\n                 `tar -xzf - -C /workspace`, then runs `./compile.sh` to produce\n                 ./executable. So the submission has hard constraints:\n                   * the tar root is the workspace content (compile.sh at the root, no nested subdirectory)\n                   * .git is not included in the tar (eval seeds a deterministic git itself)\n                   * only include committed source (git archive), do not include untracked build artifacts\n                 Written to: <run>/<task_id>/submission.tar.gz\n\nTwo subcommands:\n  export  --from-dir <repo> | --from-gitea <url> --task <id> --out-dir <run>\n  seed    --image <task_cleanroom_img> --into <gitea_repo_path>   (reference binary is separated from the repository)\n\nThis tool only does pure git/tar/docker moving, with no network side effects (unless explicit --from-gitea\nclone or seed exporting from image).\n",
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    ex = sub.add_parser("export", help="repo HEAD → <run>/<task>/submission.tar.gz")
    src = ex.add_mutually_exclusive_group(required=True)
    src.add_argument("--from-dir", type=Path, help="local git working tree")
    src.add_argument("--from-gitea", help="Gitea clone URL (may embed creds)")
    ex.add_argument("--task", required=True, help="ProgramBench task/instance id")
    ex.add_argument("--out-dir", type=Path, required=True, help="run output dir")
    ex.add_argument("--ref", default="HEAD", help="branch/ref to export (gitea)")

    sd = sub.add_parser("seed", help="cleanroom image /workspace → local dir")
    sd.add_argument("--image", required=True, help="task_cleanroom_v6 Docker image or resolved image ID")
    sd.add_argument("--into", type=Path, required=True, help="dir to populate")
    sd.add_argument("--bin-out", type=Path, default=None,
                    help="where to move the reference binary (default: <into>/../bin/executable)")

    args = ap.parse_args(argv)
    if args.cmd == "export":
        if args.from_dir:
            with tempfile.TemporaryDirectory(prefix="pbench-export-") as tmp:
                export_from_dir(args.from_dir, args.task, args.out_dir,
                                env=_git_environment(Path(tmp), args.from_dir))
        else:
            export_from_gitea(args.from_gitea, args.task, args.out_dir, args.ref)
    elif args.cmd == "seed":
        seed_from_image(args.image, args.into, args.bin_out)


if __name__ == "__main__":
    main()
