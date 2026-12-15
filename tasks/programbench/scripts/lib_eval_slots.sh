# shellcheck shell=bash disable=SC2034
# Evaluation on this host; source this file after ROOT is set. The caller defines log().
#   eval_slot_acquire / eval_slot_release   at most PBENCH_EVAL_SLOTS evaluations at once, across launchers
#   pbench_evaluate OUT_ROOT TASK TMP       run ProgramBench's evaluator on one exported submission
# An evaluation holds one of PBENCH_EVAL_SLOTS lock files in PBENCH_EVAL_LOCK_DIR through the shell that
# started it, for as long as that shell lives: sudo closes the descriptors it would pass on, so a chain that is
# killed frees its slot while its evaluation may still run (and the host then runs one more than the limit).
# Every launcher on the host must use the same directory; the default is one all users can share.
# PBENCH_EVAL_SLOTS unset or 0: no limit.
EVAL_SLOT_FD=""
EVAL_SLOT=""

eval_slot_dir() { echo "${PBENCH_EVAL_LOCK_DIR:-/tmp/pbench-eval-slots}"; }

shared_lock() {
    # Open a lock file that any user of the host can take; the descriptor is left in REPLY.
    # flock needs only a readable descriptor, so another user's 0644 file serves too.
    local file="$1" fd
    [ -e "$file" ] || ( umask 000; : >> "$file" ) 2>/dev/null || true
    exec {fd}<"$file" || return 1
    REPLY="$fd"
}

eval_slot_acquire() {
    local dir slots="${PBENCH_EVAL_SLOTS:-0}" poll="${PBENCH_EVAL_SLOT_POLL:-30}" i fd
    dir="$(eval_slot_dir)"
    [[ "$slots" =~ ^[0-9]+$ ]] || { echo "PBENCH_EVAL_SLOTS='$slots' must be a whole number" >&2; return 2; }
    [ "$slots" -gt 0 ] || return 0
    if [ ! -d "$dir" ]; then
        mkdir -p "$dir" && chmod 1777 "$dir" || { echo "cannot create the evaluation lock directory $dir" >&2; return 2; }
    fi
    while :; do
        for i in $(seq 1 "$slots"); do
            shared_lock "$dir/slot-$i.lock" || { echo "cannot open $dir/slot-$i.lock" >&2; return 2; }
            fd="$REPLY"
            if flock -n "$fd"; then
                EVAL_SLOT_FD="$fd"
                EVAL_SLOT="$i"
                return 0
            fi
            exec {fd}<&-
        done
        sleep "$poll"
    done
}

eval_slot_release() {
    [ -n "$EVAL_SLOT_FD" ] || return 0
    exec {EVAL_SLOT_FD}<&-
    EVAL_SLOT_FD=""
    EVAL_SLOT=""
}

eval_error() {
    # What went wrong in an evaluation whose result file exists: ProgramBench writes one also when a
    # compile step fails or times out, with an error code and every test not run, and when a branch of
    # tests could not run (test_branch_errors). Empty for a result.
    python3 - "$1" <<'PY' 2>/dev/null || echo "unreadable result"
import json, sys
result = json.load(open(sys.argv[1]))
branches = sorted(result.get("test_branch_errors") or {})
print(result.get("error_code") or (f"test branches that did not run: {', '.join(branches)}" if branches else ""))
PY
}

pbench_evaluate() {
    # Evaluate OUT_ROOT/TASK/submission.tar.gz and return the evaluator's status; its output is appended
    # to the file named by the fourth argument, when there is one. sudo and systemd-run drop the caller's
    # environment, so what the Docker shim (pbench_docker_sudo.sh) reads is passed on.
    local out_root="$1" task="$2" tmp="$3" output="${4:-}" name directory="$PWD"
    local repo="${PROGRAMBENCH_REPO:-$HOME/programbench}"
    local shim="${PROGRAMBENCH_DOCKER_EXECUTABLE:-$ROOT/tasks/programbench/scripts/pbench_docker_sudo.sh}"
    local -a scope=() settings=() evaluator=()
    if command -v systemd-run >/dev/null 2>&1 && systemctl cat pbench.slice >/dev/null 2>&1; then
        scope=(sudo -n systemd-run --scope --quiet --slice=pbench.slice --collect --uid="$(id -u)" --gid="$(id -g)")
        # The evaluator's containers are the Docker daemon's children, not this scope's: they join the
        # slice only through their own cgroup parent.
        : "${PBENCH_EVAL_CGROUP_PARENT=pbench.slice}"
        log "eval: $task runs inside pbench.slice; its containers under ${PBENCH_EVAL_CGROUP_PARENT:-the default Docker cgroup}"
    else
        log "WARN: pbench.slice not installed — eval $task runs UNCAPPED (see tasks/programbench/docker/pbench.slice)"
    fi
    settings=(PROGRAMBENCH_DOCKER_EXECUTABLE="$shim" TMPDIR="$tmp" PATH="$HOME/.local/bin:$PATH")
    for name in PBENCH_EVAL_MEM_CAP PBENCH_EVAL_NETWORK PBENCH_EVAL_CGROUP_PARENT PBENCH_EVAL_PYTEST_ADDOPTS; do
        [ -z "${!name:-}" ] || settings+=("$name=${!name}")
    done
    if command -v uv >/dev/null 2>&1; then
        evaluator=("$(command -v uv)" run programbench)
        directory="$repo"
    elif command -v programbench >/dev/null 2>&1; then
        evaluator=("$(command -v programbench)")
    else
        log "FATAL eval $task: neither uv nor programbench is on PATH (REPRODUCE.md lists the prerequisites)"
        return 127
    fi
    evaluator=("${scope[@]}" env "${settings[@]}" "${evaluator[@]}" eval "$out_root" --filter "$task" --image-tag task_cleanroom_v6)
    if [ -n "$output" ]; then
        ( cd "$directory" && "${evaluator[@]}" ) >>"$output" 2>&1
    else
        ( cd "$directory" && "${evaluator[@]}" )
    fi
}
