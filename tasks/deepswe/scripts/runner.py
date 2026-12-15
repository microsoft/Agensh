"""Run one isolated Agensh team per DeepSWE attempt; one worker is a team of one."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import shutil
import subprocess
import tarfile
import threading

from .attempt import StartGroup, TeamAttempt, egress_network, host_lock, stop_on_signals
from .networks import allocate_subnets, occupied_subnets
from .util import check_credentials, git_environment, now, sha256, write_json

from .prepare import Commands, load_prepared
from .settings import check_skill_environment
from .tasks import DEFAULT_SKILL_CONFIG, load_plan

# Where a run's stacks get their subnets unless the configuration names a pool (subnet_pool).
DEFAULT_SUBNET_POOL = "10.240.0.0/12"


def scheduling_batches(attempts: list[dict], selected: list[int], limit: int, paired: bool):
    if not paired:
        return [(limit // count, [[a] for a in attempts if a["workers"] == count]) for count in selected]
    if len(selected) < 2 or sum(selected) > limit:
        raise ValueError("Paired scheduling needs at least two methods fitting within max_active_workers")
    groups = {}
    for attempt in attempts:
        groups.setdefault((attempt["task"], attempt["repeat"]), []).append(attempt)
    for group in groups.values():
        if sorted(a["workers"] for a in group) != sorted(selected):
            raise ValueError("Paired methods must have matching task/repeat counts")
        if len({a["budget"] for a in group}) != 1:
            raise ValueError("Paired methods must share the same task budget")
    return [(limit // sum(selected), list(groups.values()))]


def export_patch(commands: Commands, git_prefix: list, base: str, head: str, directory: Path, env=None) -> dict:
    """Export only a pinned committed tree; never stage or commit agent changes."""
    env = git_environment() if env is None else env
    commands.run(git_prefix + ["merge-base", "--is-ancestor", base, head], env=env,
                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    temporary = directory / "model.patch.tmp"
    with temporary.open("wb") as stream:
        commands.run(git_prefix + ["diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
                                   base, head, "--"], env=env, stdout=stream, stderr=subprocess.PIPE)
    temporary.chmod(0o600)
    temporary.replace(directory / "model.patch")
    patch = directory / "model.patch"
    record = dict(base_commit=base, head_commit=head, patch_sha256=sha256(patch.read_bytes()),
                  tree_id=commands.capture(git_prefix + ["rev-parse", head + "^{tree}"], env=env),
                  patch_bytes=patch.stat().st_size, captured_at=now())
    write_json(directory / "submission.json", record)
    return record


# Archive a worker's uncommitted state as an ungraded diagnostic. New objects go to a
# scratch store, so the worker's repository, index and refs are never written.
WORKTREE_SNAPSHOT = r"""set -eu
repo=$1 base=$2
gitdir=$(git -c safe.directory="$repo" -C "$repo" rev-parse --absolute-git-dir)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
out=$tmp/out
mkdir -p "$out" "$tmp/objects"
g() { git -c safe.directory="$repo" -c core.hooksPath=/dev/null -c core.fsmonitor=false -C "$repo" "$@"; }
g rev-parse HEAD > "$out/head.txt"
g branch --show-current > "$out/branch.txt" || true
g --no-optional-locks status --porcelain=v1 --untracked-files=all > "$out/status.txt"
g stash list --format='%H %gs' > "$out/stashes.txt"
export GIT_OBJECT_DIRECTORY="$tmp/objects" GIT_ALTERNATE_OBJECT_DIRECTORIES="$gitdir/objects" \
       GIT_INDEX_FILE="$tmp/index"
cp "$gitdir/index" "$tmp/index" 2>/dev/null || g read-tree HEAD
g add -A
g diff --cached --binary --full-index --no-ext-diff --no-textconv "$base" > "$out/worktree.patch"
n=0
while read -r stash _; do
    n=$((n + 1))
    g diff --binary --full-index --no-ext-diff --no-textconv "$base" "$stash" > "$out/stash-$n.patch"
    if g rev-parse -q --verify "$stash^3" >/dev/null; then
        g diff --binary --full-index --no-ext-diff --no-textconv 4b825dc642cb6eb9a060e54bf8d69288fbee4904 \
            "$stash^3" >> "$out/stash-$n.patch"
    fi
done < "$out/stashes.txt"
tar -C "$out" -cf - .
"""


def sanitize_seed(git_dir: Path, env: dict) -> None:
    """The task image's repository configuration is the image's: of it the seed keeps only what Git needs
    to read the repository (its format and extensions), so that the runner's Git, which holds the team's
    credentials, runs nothing it names. Its hooks go too."""
    kept = subprocess.run(["git", "config", "--file", str(git_dir / "config"), "--get-regexp",
                           r"^(core\.repositoryformatversion|extensions\..*)$"],
                          env=env, capture_output=True, text=True).stdout
    replacement = git_dir / "config.agensh"
    replacement.unlink(missing_ok=True)
    pairs = [line.split(" ", 1) for line in kept.splitlines() if line.strip()]
    for key, value in [("core.bare", "false"), *((pair[0], pair[1] if len(pair) > 1 else "") for pair in pairs)]:
        subprocess.run(["git", "config", "--file", str(replacement), key, value], env=env, check=True)
    replacement.replace(git_dir / "config")
    (git_dir / "config.worktree").unlink(missing_ok=True)
    shutil.rmtree(git_dir / "hooks", ignore_errors=True)


def snapshot_worktree(commands: Commands, exec_prefix: list, repo: str, base: str, directory: Path) -> dict:
    """Save the working tree, untracked files and stashes against `base`; not graded."""
    directory.mkdir(parents=True)
    archive = directory / "snapshot.tar"
    with archive.open("wb") as stream:
        commands.run(exec_prefix + ["sh", "-c", WORKTREE_SNAPSHOT, "sh", repo, base],
                     stdout=stream, stderr=subprocess.PIPE, timeout=300)
    with tarfile.open(archive) as files:
        files.extractall(directory, filter="data")
    archive.unlink()
    for path in directory.iterdir():
        path.chmod(0o600)
    patch = directory / "worktree.patch"
    status = (directory / "status.txt").read_text().splitlines()
    return dict(head_commit=(directory / "head.txt").read_text().strip(),
                branch=(directory / "branch.txt").read_text().strip(),
                worktree_patch_sha256=sha256(patch.read_bytes()), worktree_patch_bytes=patch.stat().st_size,
                uncommitted_paths=len(status), stashes=len((directory / "stashes.txt").read_text().splitlines()),
                captured_at=now())


class Attempt(TeamAttempt):
    BENCHMARK = "deepswe"
    ORG = "deepswe"
    CHANNEL_TITLE = "DeepSWE task"
    DEFAULT_SKILL_CONFIG = DEFAULT_SKILL_CONFIG

    @property
    def task_key(self):
        return self.attempt["task"]

    def plan_task(self):
        return next(task for task in self.plan["tasks"] if task["name"] == self.attempt["task"])

    @property
    def base_commit(self):
        return self.images["base_commit"]

    def task_variables(self):
        return dict(DEEPSWE_BASE_COMMIT=self.base_commit)

    def runtime_record(self):
        return dict(copilot_version=self.config["copilot_version"])

    def skill_options(self):
        return dict(base=self.base_commit, environment=self.worker_environment(),
                    statement=str(self.prompts / "benchmark_brief.txt"))

    def seed_team(self):
        """Keep the original base history while fast-forwarding the bootstrapped main."""
        repository = self.directory / "submission-repo"
        repository.mkdir()
        container = self.commands.docker_capture("create", "--network", "none", "--entrypoint", "sh",
                                                 self.images["base"]["id"])
        try:
            # Stream through tar so copied .git files are owned/readable by this launcher.
            with (self.directory / "seed-git.tar").open("wb") as stream:
                self.commands.docker_run("cp", f"{container}:/app/.git", "-", stdout=stream)
            with tarfile.open(self.directory / "seed-git.tar") as archive:
                archive.extractall(repository, filter="data")
        finally:
            self.commands.docker_run("rm", container, stdout=subprocess.DEVNULL)
        (self.directory / "seed-git.tar").unlink()
        sanitize_seed(repository / ".git", self.git_env)
        git = self.git_prefix(repository)
        quiet = dict(env=self.git_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.commands.run(git + ["config", "user.name", "chairman"], env=self.git_env)
        self.commands.run(git + ["config", "user.email", "chairman@deepswe.local"], env=self.git_env)
        self.commands.run(git + ["reset", "--hard", self.base_commit], **quiet)
        self.commands.run(git + ["checkout", "-B", "main", self.base_commit], **quiet)
        with self.git_auth() as env:
            quiet["env"] = env
            self.commands.run(git + ["fetch", self.repository_url(), "main"], **quiet)
            self.commands.run(git + ["merge", "--allow-unrelated-histories", "--strategy=ours", "--no-edit",
                                     "FETCH_HEAD"], **quiet)
            self.commands.run(git + ["push", self.repository_url(), "HEAD:main"], **quiet)

    def render_brief(self, team_id, channel_id):
        # Workers read the team and channel IDs from their role prompt, which the bridge completes;
        # the brief is the one the plan recorded.
        return (self.prompts / "benchmark_brief.txt").read_text()

    def fetch_extra(self, git, url, env):
        # The workers' own tests, kept outside the submission on new_test (absent when nobody pushed).
        try:
            self.commands.run(git + ["fetch", "-q", url, "+refs/heads/new_test:refs/heads/new_test"], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError:
            pass

    def export(self, git, head):
        return export_patch(self.commands, git, self.base_commit, head, self.directory, self.git_env)

    def snapshot(self, service, submitted):
        # As the worker, whose repository it is: what its configuration runs (a filter, say) runs with its rights.
        return snapshot_worktree(self.commands, self.commands.docker + [
            "exec", "-u", "10000:10000", "-e", "HOME=/opt/data/home", self.container(service)], "/app",
            self.base_commit, self.directory / "worktrees" / service)


def execute_group(plan, prepared, group, stop, network, subnets):
    start_group = StartGroup(len(group)) if len(group) > 1 else None
    failures = []

    def execute(attempt):
        try:
            Attempt(plan, prepared, attempt, stop=stop, egress_network=network, start_group=start_group,
                    network_subnets=subnets[attempt["directory"]]).run()
            print(f"[deepswe] exported {attempt['directory']}", flush=True)
        except Exception as error:
            if start_group:
                start_group.abort()
            failures.append(attempt["directory"])
            print(f"[deepswe] failed {attempt['directory']}: {type(error).__name__}; inspect its status.json",
                  flush=True)

    if len(group) == 1:
        execute(group[0])
    else:
        with ThreadPoolExecutor(max_workers=len(group)) as pool:
            for future in [pool.submit(execute, a) for a in group]:
                future.result()
    return failures


def run_all(run_dir: Path, workers: list[int] | None = None, paired: bool = False):
    plan = load_plan(run_dir)
    check_skill_environment(plan["config"])
    if not plan["dataset_verified"]:
        raise ValueError("Inference requires the pinned download lock; use the download command to materialize the suite")
    prepared = load_prepared(run_dir, plan)
    check_credentials(Path(plan["config"]["model_env_file"]))
    selected = plan["config"]["workers"] if workers is None else workers
    if not selected or len(selected) != len(set(selected)):
        raise ValueError("Select distinct preplanned worker counts")
    if not set(selected) <= set(plan["config"]["workers"]):
        raise ValueError("Requested worker count was not in the locked plan")
    attempts = [a for a in plan["attempts"] if a["workers"] in selected]
    batches = scheduling_batches(attempts, selected, plan["config"]["max_active_workers"], paired)
    if any((run_dir / a["directory"] / "status.json").exists() for a in attempts):
        raise ValueError("Selected attempts already have state; there are no automatic trial retries")
    failures = []
    stop = threading.Event()
    commands = Commands(plan["config"]["docker"])
    # One new Agensh job at a time; per-condition concurrency counts workers, not teams.
    with stop_on_signals(stop), host_lock("agensh-deepswe-inference", "Another DeepSWE inference job is running"), \
            egress_network(commands, run_dir, plan["plan_sha256"]) as network:
        # Every stack has two networks of its own, also a team of one: sixteen of them at a time are more
        # than Docker's own address pools hold, so each attempt gets its subnets here.
        subnets = allocate_subnets([a["directory"] for a in attempts], occupied_subnets(commands),
                                   plan["config"].get("subnet_pool") or DEFAULT_SUBNET_POOL)
        write_json(run_dir / "launch.json", dict(started_at=now(), workers=selected, paired=paired,
                   max_active_workers=plan["config"]["max_active_workers"], egress_network=network,
                   simultaneous_groups=batches[0][0] if paired else None, subnets=subnets))
        for concurrency, groups in batches:
            if stop.is_set():
                break
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                pending = [pool.submit(execute_group, plan, prepared, group, stop, network, subnets)
                           for group in groups]
                for future in as_completed(pending):
                    failures.extend(future.result())
    if stop.is_set():
        raise InterruptedError("Inference cancelled; stopped workers and retained their state")
    if failures:
        raise RuntimeError(f"{len(failures)} attempts failed; no attempts were retried")
