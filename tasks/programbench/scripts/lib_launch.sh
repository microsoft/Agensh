# shellcheck shell=bash
# Shared launch helpers; source after lib_setup.sh, once ROOT, MODE, TASKS and HOURS are set.
# Profile names isolate live state; the run ID names the archived trajectory.
: "${ROOT:?}" "${MODE:?}" "${TASKS:?}" "${HOURS:?}"
PB_REPO="${PROGRAMBENCH_REPO:-$HOME/programbench}"
PROFILE_SUFFIX="${PROFILE_SUFFIX:-}"
[[ -z "$PROFILE_SUFFIX" || "$PROFILE_SUFFIX" =~ ^[a-z0-9][a-z0-9-]*$ ]] \
    || { echo "FATAL: PROFILE_SUFFIX must begin with a lowercase letter or digit and contain only lowercase letters, digits and hyphens" >&2; exit 2; }
# Launches of one task that differ by profile suffix may start in the same second; each needs its own run ID.
RUN_ID="${RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)${PROFILE_SUFFIX:+-$PROFILE_SUFFIX}}"
[[ "$RUN_ID" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "FATAL: RUN_ID='$RUN_ID' must match [A-Za-z0-9._-]+" >&2; exit 1; }
SUFFIX="$MODE.$RUN_ID"
TRAJ_ROOT="${TRAJ_ROOT:-$HOME/pbench-trajectories}"
DRIVER_LOG="$ROOT/out/$MODE.driver.log"

log() { echo "[$MODE $(date -u +%H:%M:%S)] $*" | tee -a "$DRIVER_LOG"; }
short() { local t="${1#*__}"; echo "${t%%.*}" | tr -cd 'a-z0-9-'; }
task_profile() { echo "pbench-$MODE-$(short "$1")${PROFILE_SUFFIX:+-$PROFILE_SUFFIX}"; }
# A profile's value: the last line of the key, as Compose and the generator read it (local additions come last).
pv() { awk -F= -v k="$2" '$1==k{sub(/\r$/, ""); v=substr($0, length(k) + 2); found=1} END{if (found) print v}' "$ROOT/.env.$1"; }

task_hours() {
    # The caller's HOURS applies to every task; otherwise each task runs for its profile's HOURS.
    local hours=""
    caller_set HOURS || hours="$(pv "$(task_profile "$1")" HOURS 2>/dev/null)"
    echo "${hours:-$HOURS}"
}

upstream_auth_header() {
    # The header the egress proxy adds for each UPSTREAM_AUTH_STYLE.
    local style="${1,,}"
    case "${style//[[:space:]]/}" in
        api-key)   printf 'api-key: %s\n' "$2" ;;
        x-api-key) printf 'x-api-key: %s\n' "$2" ;;
        *)         printf 'Authorization: Bearer %s\n' "$2" ;;
    esac
}

refuse_double_launch() {
    local rc=0 task p pid pr
    for task in $TASKS; do
        p="$(task_profile "$task")"
        for pid in $(pgrep -f 'pbench_chain\.sh|pbench_run\.sh' 2>/dev/null); do
            # awk reads the whole environment, so tr never writes to a closed pipe.
            pr="$(sudo cat "/proc/$pid/environ" 2>/dev/null | tr '\0' '\n' \
                  | awk '/^PROFILE=/ && !found {print substr($0, 9); found = 1}')"
            [ "$pr" = "$p" ] || continue
            log "FATAL: $p is already running (pid $pid) — refusing to double-launch"
            rc=1
        done
    done
    return $rc
}

unfinished_runs() {
    local entry
    for entry in "$1"/*__*; do
        case "$entry" in *.archived|*.aborted) continue ;; esac
        [ ! -e "$entry" ] || basename "$entry"
    done
}

run_chain() {
    # Returns 0 when every task was evaluated or its evaluation was skipped on request.
    local task p rc hours name i failed=0 skipped=0
    local -a common=() profile_only=() eval_pids=() eval_tasks=()
    # A profile holds what the skill config set for its task; only what the caller exported may outrank it.
    for name in "${CONFIG_ENV_KEYS[@]}"; do profile_only+=(-u "$name"); done
    for task in $TASKS; do
        p="$(task_profile "$task")"
        hours="$(task_hours "$task")"
        common=(
            PROFILE="$p"
            SUFFIX="$SUFFIX"
            TASKS_ENV="$task"
            TRAJ_ROOT="$TRAJ_ROOT"
            OUT_ROOT="$ROOT/out/$p"
            PROGRAMBENCH_REPO="$PB_REPO"
            HOURS="$hours"
        )
        log "starting $task (${hours}h) profile=$p"
        env "${profile_only[@]}" "${common[@]}" PHASE=run PATH="$HOME/.local/bin:$PATH" \
            "$ROOT/tasks/programbench/scripts/pbench_chain.sh" > "$ROOT/out/chain-$p.driver.log" 2>&1
        rc=$?
        if [ "$rc" = 2 ]; then
            log "ERROR: RUN $task was not started (see out/chain-$p.driver.log)"
            failed=$((failed + 1))
            continue
        fi
        if [ "$rc" = 0 ]; then
            log "finished RUN $task — eval detached"
        else
            log "ERROR: RUN $task ended with rc=$rc (see out/chain-$p.driver.log) — eval detached"
            failed=$((failed + 1))
        fi
        # Evaluation consumes the exported submission while the next task runs.
        env "${profile_only[@]}" "${common[@]}" PHASE=eval PATH="$HOME/.local/bin:$PATH" \
            nohup "$ROOT/tasks/programbench/scripts/pbench_chain.sh" >> "$ROOT/out/chain-$p.driver.log" 2>&1 &
        eval_pids+=($!)
        eval_tasks+=("$task")
        log "  eval $task pid=$! (runs alongside the next task)"
    done
    [ ${#eval_pids[@]} -eq 0 ] || log "waiting on ${#eval_pids[@]} detached eval(s)"
    for i in "${!eval_pids[@]}"; do
        wait "${eval_pids[$i]}" 2>/dev/null
        rc=$?
        task="${eval_tasks[$i]}"
        case "$rc" in
            0) ;;
            3) skipped=$((skipped + 1)); log "eval $task skipped on request (SKIP_EVAL)" ;;
            *) failed=$((failed + 1))
               log "ERROR: eval $task ended with rc=$rc — see out/chain-$(task_profile "$task").summary" ;;
        esac
    done
    if [ "$failed" -gt 0 ]; then
        log "FINISHED WITH ERRORS: $failed run or evaluation step(s) failed; the chain summaries under out/ say which"
        return 1
    fi
    if [ "$skipped" -gt 0 ]; then
        log "ALL DONE ($skipped evaluation(s) skipped on request)"
    else
        log "ALL DONE"
    fi
}
