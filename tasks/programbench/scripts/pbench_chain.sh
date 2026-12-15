#!/usr/bin/env bash
# Sequence inference, verified trajectory copies, profile cleanup and evaluation.
# PHASE separates run/eval so the launcher can overlap evaluation with later tasks.
# Exit status: 0 when every task ran and was evaluated, 3 when nothing failed but evaluation was
# skipped on request (SKIP_EVAL=1), 2 when the run phase refused to start anything, 1 when a run,
# a snapshot or an evaluation failed, or a skill paused a run (its data and output are then kept).

set -u
PROFILE="${PROFILE:?PROFILE=pbench-<mode>-<task> required}"
: "${TASKS_ENV:?TASKS_ENV (comma-separated task ids) required}"
: "${SUFFIX:?SUFFIX (<mode>.<RUN_ID>) required}"
: "${TRAJ_ROOT:?TRAJ_ROOT required}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SCRIPTS="$ROOT/tasks/programbench/scripts"
source "$SCRIPTS/lib_setup.sh"
source "$SCRIPTS/lib_eval_slots.sh"
LOG="${LOG:-$ROOT/out/chain-${PROFILE}.log}"
SUMMARY="${SUMMARY:-$ROOT/out/chain-${PROFILE}.summary}"
OUT_ROOT="${OUT_ROOT:-$ROOT/out/$PROFILE}"
PB_REPO="${PROGRAMBENCH_REPO:-$HOME/programbench}"
ENV_FILE="$ROOT/.env.$PROFILE"

profile_value() {
    [ -f "$ENV_FILE" ] || return 0
    # The last line of the key, as Compose and the generator read a profile (local additions come last).
    awk -F= -v k="$1" '$1==k{sub(/\r$/, ""); v=substr($0, length(k) + 2); found=1} END{if (found) print v}' "$ENV_FILE"
}
# Compose and the runner take the data directory from the profile alone; a relative one is relative to
# core/docker, Compose's project directory, as they read it.
DATA_ROOT="$(profile_value DATA_ROOT)"
DATA_ROOT="${DATA_ROOT:-$ROOT/.claude-team-data}"
case "$DATA_ROOT" in /*) ;; *) DATA_ROOT="$ROOT/core/docker/$DATA_ROOT" ;; esac
DATA_DIR="$DATA_ROOT/$PROFILE"
PBENCH_EVAL_SLOTS="${PBENCH_EVAL_SLOTS:-$(profile_value PBENCH_EVAL_SLOTS)}"
HOURS="${HOURS:-$(profile_value HOURS)}"
HOURS="${HOURS:-$PBENCH_DEFAULT_HOURS}"
SKIP_EVAL="${SKIP_EVAL:-$(profile_value SKIP_EVAL)}"

mkdir -p "$TRAJ_ROOT" "$ROOT/out"
touch "$SUMMARY"

log() { echo "[chain $(date -u +%H:%M:%S)] $*" | tee -a "$LOG"; }
# The summary holds, under each launch's header, one line per outcome: RUN <task>: FAILED|PAUSED|... (...)
# for a run or its snapshot, EVAL <task>: FAILED|SKIPPED (...), NOTE <task>: ..., and SCORE <task>: ... once evaluated.
summarize() { echo "$*" | tee -a "$LOG" "$SUMMARY" >/dev/null; }
summary_header() {
    [ "$(grep '^LAUNCH ' "$SUMMARY" | tail -n1)" = "LAUNCH $SUFFIX" ] || summarize "LAUNCH $SUFFIX"
}

port_is_free() {
    python3 - "$1" <<'PY' >/dev/null 2>&1
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
}

pick_free_port() {
    python3 - <<'PY'
import socket
s = socket.socket()
s.bind(("0.0.0.0", 0))
print(s.getsockname()[1])
s.close()
PY
}

ENV_BACKUP=""
restore_env() {
    if [ -n "$ENV_BACKUP" ] && [ -f "$ENV_BACKUP" ]; then
        sudo mv "$ENV_BACKUP" "$ENV_FILE" \
            && log "restored $ENV_FILE from $ENV_BACKUP" \
            || log "WARN: failed to restore $ENV_FILE from $ENV_BACKUP"
        ENV_BACKUP=""
    fi
}

allocate_ports() {
    # Temporarily rewrite occupied profile ports and restore the original file on exit.
    if [ ! -f "$ENV_FILE" ]; then
        log "FATAL: $ENV_FILE missing — cannot resolve ports for profile $PROFILE"
        return 1
    fi
    local orig_http orig_mm stale="$ENV_FILE.chain-orig" ports='^(EDGE_HTTP_PORT|EDGE_MM_PORT|MATTERMOST_SITE_URL)='
    if [ -f "$stale" ]; then
        # A chain that died while it held rewritten ports left its backup. It is this profile's
        # original only if the two differ in nothing but those ports: a profile that was generated
        # again or edited since is the one the launch has checked, and must not be replaced.
        if diff -q <(sudo grep -vE "$ports" "$stale") <(sudo grep -vE "$ports" "$ENV_FILE") >/dev/null; then
            log "WARN: restoring $stale, left by a chain that died"
            sudo mv "$stale" "$ENV_FILE" || { log "FATAL: cannot restore stale $stale"; return 1; }
        else
            log "FATAL: $stale, left by a chain that died, differs from $ENV_FILE in more than its ports; keep the one you want and remove the other"
            return 1
        fi
    fi
    orig_http=$(sudo grep -E '^EDGE_HTTP_PORT=' "$ENV_FILE" | tail -n1 | cut -d= -f2- | tr -d '\r')
    orig_mm=$(  sudo grep -E '^EDGE_MM_PORT='   "$ENV_FILE" | tail -n1 | cut -d= -f2- | tr -d '\r')
    EDGE_HTTP_PORT="$orig_http"
    EDGE_MM_PORT="$orig_mm"
    local changed=0
    if [ -z "$EDGE_HTTP_PORT" ] || ! port_is_free "$EDGE_HTTP_PORT"; then
        local new; new=$(pick_free_port)
        log "EDGE_HTTP_PORT ${EDGE_HTTP_PORT:-unset} unavailable → reallocating to $new"
        EDGE_HTTP_PORT="$new"; changed=1
    fi
    if [ -z "$EDGE_MM_PORT" ] || [ "$EDGE_MM_PORT" = "$EDGE_HTTP_PORT" ] || ! port_is_free "$EDGE_MM_PORT"; then
        local new; new=$(pick_free_port)
        while [ "$new" = "$EDGE_HTTP_PORT" ]; do new=$(pick_free_port); done
        log "EDGE_MM_PORT ${EDGE_MM_PORT:-unset} unavailable → reallocating to $new"
        EDGE_MM_PORT="$new"; changed=1
    fi
    if [ $changed -eq 1 ]; then
        ENV_BACKUP="$stale"
        sudo cp -a "$ENV_FILE" "$ENV_BACKUP" || { log "FATAL: cannot back up $ENV_FILE"; return 1; }
        sudo sed -i -E "s|^EDGE_HTTP_PORT=.*|EDGE_HTTP_PORT=$EDGE_HTTP_PORT|" "$ENV_FILE"
        sudo sed -i -E "s|^EDGE_MM_PORT=.*|EDGE_MM_PORT=$EDGE_MM_PORT|"       "$ENV_FILE"
        sudo sed -i -E "s|^MATTERMOST_SITE_URL=http://localhost:[0-9]+$|MATTERMOST_SITE_URL=http://localhost:$EDGE_MM_PORT|" "$ENV_FILE"
        trap 'restore_env' EXIT
        log "rewrote $ENV_FILE: EDGE_HTTP_PORT=$EDGE_HTTP_PORT EDGE_MM_PORT=$EDGE_MM_PORT (orig at $ENV_BACKUP)"
    else
        log "ports free: EDGE_HTTP_PORT=$EDGE_HTTP_PORT EDGE_MM_PORT=$EDGE_MM_PORT"
    fi
    export EDGE_HTTP_PORT EDGE_MM_PORT
}

wait_for_docker() {
    local i=0
    while ! sudo docker info >/dev/null 2>&1; do
        i=$((i+1))
        if [ $i -gt 60 ]; then
            log "FATAL: docker daemon did not become ready in 5 min"
            return 1
        fi
        sleep 5
    done
    log "docker daemon ready"
}

refuse_leftovers() {
    # A profile's data and a task's output are single-use: what an earlier run left behind is never
    # mixed into a new one or cleaned up automatically.
    local task rc=0
    if [ -d "$DATA_DIR" ] && [ -n "$(sudo ls -A "$DATA_DIR" 2>/dev/null)" ]; then
        log "FATAL: $DATA_DIR is not empty — export what you need from it, then run make -C tasks/programbench/scripts clean PROFILE=$PROFILE"
        rc=1
    fi
    for task in "${TASKS[@]}"; do
        [ -e "$OUT_ROOT/$task" ] || continue
        log "FATAL: $OUT_ROOT/$task exists — evaluate it (PHASE=eval) or move it away before running $task again"
        rc=1
    done
    return $rc
}

reserve_run() {
    # The run ID names a task's trajectory and its run log: one launch may hold them.
    local task dst rc=0
    for task in "${TASKS[@]}"; do
        [ ! -d "$OUT_ROOT/${task}.${SUFFIX}.archived" ] || continue
        dst="$TRAJ_ROOT/${task}.${SUFFIX}"
        if ! mkdir "$dst" 2>/dev/null && ! sudo mkdir "$dst" 2>/dev/null; then
            if [ -e "$dst" ]; then
                log "FATAL: $dst exists — run $SUFFIX already has a trajectory of $task; launch with another RUN_ID"
            else
                log "FATAL: cannot create $dst for the trajectory of $task"
            fi
            rc=1
        elif ! ( set -o noclobber; : > "$ROOT/out/pbench-${task}-${SUFFIX}.log" ) 2>/dev/null; then
            log "FATAL: out/pbench-${task}-${SUFFIX}.log exists — another launch of $task from this checkout uses run $SUFFIX; launch with another RUN_ID"
            rc=1
        fi
    done
    return $rc
}

snapshot_run_and_clean() {
    # Preserve both service data and task output, then verify source and copied archives.
    local task="$1"
    local dst="$TRAJ_ROOT/${task}.${SUFFIX}"
    log "snapshotting $task -> $dst"
    sudo mkdir -p "$dst" || return 1
    if [ -d "$DATA_DIR" ]; then
        sudo cp -a "$DATA_DIR/." "$dst/data-root/" \
            && log "copied DATA_ROOT -> $dst/data-root/" \
            || { log "ERROR: DATA_ROOT copy failed; refusing cleanup"; return 1; }
    else
        log "WARN: $DATA_DIR missing, nothing to snapshot from data-root"
    fi
    if [ -d "$OUT_ROOT/$task" ]; then
        sudo cp -a "$OUT_ROOT/$task/." "$dst/out/" \
            && log "copied out/$task -> $dst/out/" \
            || { log "ERROR: out/$task copy failed; refusing cleanup"; return 1; }
    fi
    sudo chown -R "$(id -u):$(id -g)" "$dst" 2>/dev/null || true
    # A trajectory is a record to keep and to pass on: the stack's service tokens and the reference
    # executable (every run extracts it from the task image again) are left out of it.
    sudo rm -rf -- "$dst/data-root/tokens" "$dst/out/bin" \
        || log "WARN: could not remove the stack's tokens and the reference executable from $dst"
    # The check refuses symlinked components, so it gets the real paths.
    if [ -d "$DATA_DIR" ]; then
        sudo -n python3 "$ROOT/core/agent/archive.py" check "$(realpath "$DATA_DIR")" \
            && sudo -n python3 "$ROOT/core/agent/archive.py" check "$(realpath "$dst/data-root")" \
            || { log "ERROR: worker shutdown archives of $task did not verify; $DATA_DIR and its containers are kept"; return 1; }
    fi
    if [ -f "$OUT_ROOT/$task/EXPORT_FAILED" ]; then
        # The team's work is in the stack's Gitea data and nowhere else yet: it is kept, as the
        # recovery that EXPORT_FAILED names needs it.
        log "ERROR: the submission of $task was not exported; $DATA_DIR is kept for its recovery (see EXPORT_FAILED in the run's output)"
        return 3
    fi
    log "make clean PROFILE=$PROFILE (out/$task preserved for Phase 2 eval)"
    pmake clean PROFILE="$PROFILE" >>"$LOG" 2>&1 \
        || { log "ERROR: make clean failed for $PROFILE"; return 1; }
}

eval_and_archive() {
    # Returns 0 when the task was evaluated, 3 when evaluation was skipped on request, 1 otherwise.
    local task="$1" rc reason
    local task_out="$OUT_ROOT/$task"
    local dst="$TRAJ_ROOT/${task}.${SUFFIX}"
    if [ ! -d "$task_out" ]; then
        summarize "EVAL $task: FAILED (no run output at $task_out)"
        return 1
    fi
    if [ -f "$task_out/RUN_PAUSED" ] && [ ! -f "$task_out/submission.tar.gz" ]; then
        # Nothing was exported when the run was paused: its output stays where it is, with its data,
        # and is evaluated once somebody exports the team's main into it.
        summarize "EVAL $task: SKIPPED (the run is paused and has no submission: $(head -n1 "$task_out/RUN_PAUSED"))"
        return 1
    fi
    reason=""
    if [ -f "$task_out/RUN_FAILED" ]; then
        reason="$(head -n1 "$task_out/RUN_FAILED")"
    elif [ -f "$task_out/EXPORT_FAILED" ]; then
        reason="submission export failed: $(head -n1 "$task_out/EXPORT_FAILED")"
    elif [ ! -f "$task_out/submission.tar.gz" ]; then
        reason="no submission.tar.gz"
    fi
    if [ -n "$reason" ]; then
        summarize "EVAL $task: FAILED ($reason)"
        log "moving $task_out to ${task_out}.${SUFFIX}.aborted"
        sudo mv "$task_out" "${task_out}.${SUFFIX}.aborted" 2>/dev/null || true
        return 1
    fi
    [ ! -f "$task_out/ARCHIVES_INCOMPLETE" ] \
        || log "NOTE: $task was exported at its deadline, before its worker archives failed to verify; evaluating the submission"
    [ ! -f "$task_out/SKILLS_RUNTIME_DIED" ] \
        || summarize "NOTE $task: the skill runtime died during the run ($(wc -l < "$task_out/SKILLS_RUNTIME_DIED") time(s)); SKILLS_RUNTIME_DIED in the run's output has the times"
    [ ! -f "$task_out/WAKE_INCOMPLETE" ] \
        || summarize "NOTE $task: $(head -n1 "$task_out/WAKE_INCOMPLETE")"
    if [ "${SKIP_EVAL:-0}" = "1" ]; then
        summarize "EVAL $task: SKIPPED (SKIP_EVAL=1; the submission stays in $task_out — evaluate it with SKIP_EVAL=0 PHASE=eval)"
        return 3
    fi
    local pbench_tmp="$task_out/_evaltmp"
    rm -rf "$pbench_tmp"; mkdir -p "$pbench_tmp"
    if [ "${PBENCH_EVAL_SLOTS:-0}" != 0 ]; then
        log "eval: $task waits for one of $PBENCH_EVAL_SLOTS evaluation slots on this host ($(eval_slot_dir))"
        # Acquired in this shell, which then holds the slot's lock; a command substitution would drop it.
        if ! eval_slot_acquire 2>"$pbench_tmp/slot.err"; then
            summarize "EVAL $task: FAILED (no evaluation slot: $(tr '\n' ' ' < "$pbench_tmp/slot.err"); the submission stays in $task_out)"
            return 1
        fi
        log "eval: $task holds slot $EVAL_SLOT"
    fi
    log "eval: $task"
    PROGRAMBENCH_REPO="$PB_REPO" PROGRAMBENCH_DOCKER_EXECUTABLE="$SCRIPTS/pbench_docker_sudo.sh" \
        pbench_evaluate "$OUT_ROOT" "$task" "$pbench_tmp" "$LOG"
    rc=$?
    eval_slot_release
    local eval_json="$task_out/$task.eval.json"
    if [ ! -f "$eval_json" ]; then
        summarize "EVAL $task: FAILED (the evaluator exited $rc without $task.eval.json; the submission stays in $task_out)"
        return 1
    fi
    [ "$rc" = 0 ] || log "WARN: eval $task returned $rc"
    local problem
    problem="$(eval_error "$eval_json")"
    if [ -n "$problem" ]; then
        # Not a score: the evaluator itself evaluates such a submission again from scratch.
        summarize "EVAL $task: FAILED (the evaluation ended in an error, $problem, with no result; the submission stays in $task_out)"
        return 1
    fi
    report_score "$task"
    if [ -d "$dst/out" ]; then
        sudo cp -a "$eval_json" "$dst/out/" \
            && sudo chown "$(id -u):$(id -g)" "$dst/out/$task.eval.json" 2>/dev/null || true
        log "eval.json copied into trajectory: $dst/out/"
    fi
    sudo mv "$task_out" "${task_out}.${SUFFIX}.archived" 2>/dev/null || true
}

report_score() {
    # A quick check over every row of test_results, ignored tests and inactive branches included: neither the
    # CLI's raw score nor the canonical-kept one. Compare experiments with pbench_score_report.py.
    local task="$1"
    python3 - "$OUT_ROOT/$task/$task.eval.json" "$task" <<'PY' | tee -a "$LOG" "$SUMMARY"
import json,sys,collections
p=sys.argv[1]; task=sys.argv[2]
d=json.load(open(p))
tr=d.get("test_results",[])
c=collections.Counter(t.get("status","unknown") for t in tr)
passed=c.get("passed",0); total=len(tr)
pct=(100*passed/total) if total else 0
print(f"SCORE {task}: {pct:.2f}% ({passed}/{total}) breakdown={dict(c)}")
PY
}

launch_task() {
    # Keep inference alive across terminal disconnects and record its exit separately.
    # Returns 1 when the run left no usable result or left its state behind.
    local task="$1"
    log "launching $task (${HOURS}h, SKIP_EVAL=1)"
    cd "$ROOT" || { log "FATAL: cd $ROOT failed"; return 1; }
    local run_log="$ROOT/out/pbench-${task}-${SUFFIX}.log"
    local rcfile="$ROOT/out/pbench-${task}-${SUFFIX}.rc"
    rm -f "$rcfile"
    { nohup env \
        TASK="$task" \
        HOURS="$HOURS" \
        PROFILE="$PROFILE" \
        OUT_DIR="$OUT_ROOT" \
        PROGRAMBENCH_REPO="$PB_REPO" \
        PATH="$HOME/.local/bin:$PATH" \
        SKIP_EVAL=1 \
        "$SCRIPTS/pbench_run.sh" \
        > "$run_log" 2>&1
      echo $? > "$rcfile"
    } &
    local pid=$!
    disown
    log "launched $task pid=$pid"
    while kill -0 "$pid" 2>/dev/null; do sleep 60; done
    local rc; rc="$(cat "$rcfile" 2>/dev/null || true)"; rc="${rc:-unknown}"
    log "$task pid=$pid exited rc=$rc"
    case "$rc" in
        0) return 0 ;;
        5)  # A skill asked for a pause: pbench_run.sh stopped the stack and left the team's state in place.
            mkdir -p "$OUT_ROOT/$task" 2>/dev/null || true
            [ -f "$OUT_ROOT/$task/RUN_PAUSED" ] \
                || echo "paused at $(date -u +%FT%TZ); see out/pbench-${task}-${SUFFIX}.log" > "$OUT_ROOT/$task/RUN_PAUSED" 2>/dev/null || true
            summarize "RUN $task: PAUSED (a skill asked for it; the stack is stopped, and $DATA_DIR and the run's output are kept: nothing was exported or evaluated)"
            return 5 ;;
        4)  # pbench_run.sh exported the submission at the deadline, then could not seal every worker archive.
            mkdir -p "$OUT_ROOT/$task" 2>/dev/null || true
            echo "worker shutdown archives incomplete at $(date -u +%FT%TZ); see out/pbench-${task}-${SUFFIX}.log" \
                > "$OUT_ROOT/$task/ARCHIVES_INCOMPLETE" 2>/dev/null || true
            summarize "RUN $task: ARCHIVES INCOMPLETE (the submission was exported at the deadline; containers and data are kept; see out/pbench-${task}-${SUFFIX}.log)"
            return 1 ;;
        *)  mkdir -p "$OUT_ROOT/$task" 2>/dev/null || true
            echo "run failed rc=$rc at $(date -u +%FT%TZ); see out/pbench-${task}-${SUFFIX}.log" \
                > "$OUT_ROOT/$task/RUN_FAILED" 2>/dev/null || true
            summarize "RUN $task: FAILED (rc=$rc; it will not be evaluated; see out/pbench-${task}-${SUFFIX}.log)"
            return 1 ;;
    esac
}

IFS=',' read -r -a TASKS <<< "$TASKS_ENV"
# A profile is one task's (pbench-single-node-<task>), and so is a chain.
[ "${#TASKS[@]}" = 1 ] || { echo "[chain] FATAL: TASKS_ENV names ${#TASKS[@]} tasks; a chain runs its profile's one task" >&2; exit 2; }

log "=== chain start (${#TASKS[@]} tasks x ${HOURS}h; profile=$PROFILE; suffix=$SUFFIX; traj=$TRAJ_ROOT) ==="

PHASE="${PHASE:-both}"
failures=0
skipped=0

if [ "$PHASE" = "eval" ]; then
    wait_for_docker || exit 1
else
    # Nothing of this launch exists yet, so there is nothing for an evaluation phase to pick up.
    { wait_for_docker && refuse_leftovers && allocate_ports && reserve_run; } || exit 2
fi

if [ "$PHASE" = "both" ] || [ "$PHASE" = "run" ]; then
log "=== Phase 1: RUN (SKIP_EVAL=1) ==="
summary_header
for t in "${TASKS[@]}"; do
    if [ -d "$OUT_ROOT/${t}.${SUFFIX}.archived" ]; then
        log "skipping $t (already archived by this launch)"
        continue
    fi
    launch_task "$t"
    case "$?" in
        0)  ;;
        5)  # The paused team's state is the profile's data: it is not copied away and cleaned.
            failures=$((failures + 1))
            break ;;
        *)  failures=$((failures + 1)) ;;
    esac
    snapshot_run_and_clean "$t"
    case "$?" in
        0)  ;;
        3)  summarize "RUN $t: DATA KEPT (the submission was not exported; EXPORT_FAILED in the run's output says how to recover it from the profile's data)"
            failures=$((failures + 1))
            break ;;
        *)  summarize "RUN $t: SNAPSHOT FAILED (the profile's data and containers are kept; see out/chain-$PROFILE.log)"
            failures=$((failures + 1))
            break ;;
    esac
done
log "=== Phase 1 complete ==="
fi

if [ "$PHASE" = "both" ] || [ "$PHASE" = "eval" ]; then
log "=== Phase 2: EVAL ==="
summary_header
for t in "${TASKS[@]}"; do
    if [ -d "$OUT_ROOT/${t}.${SUFFIX}.archived" ]; then
        log "eval-skip $t (already archived)"
        continue
    fi
    eval_and_archive "$t"
    case "$?" in
        0) ;;
        3) skipped=$((skipped + 1)) ;;
        *) failures=$((failures + 1)) ;;
    esac
done
log "=== Phase 2 complete ==="
fi

if [ "$PHASE" = "eval" ] || [ "$PHASE" = "both" ]; then
    log "=== chain complete: $failures failed, $skipped skipped on request ==="
    log "summary written to $SUMMARY:"
    tee -a "$LOG" < "$SUMMARY"
else
    log "=== run phase complete (eval detached; summary follows from it) ==="
fi
[ "$failures" = 0 ] || exit 1
[ "$skipped" = 0 ] || exit 3
