#!/usr/bin/env bash
# Run one task for a team: seed Gitea, start workers and the run's harness skills, enforce the
# budget and export. Graceful worker shutdown seals archives that must verify before profile teardown.
# Exit status: 0 for a finished run, 4 when the submission was exported at the deadline but a worker's
# shutdown archive is incomplete (containers and data are then kept), 5 when a skill asked for a pause
# (the stack is stopped; its data and the run's output are kept, and nothing is exported), anything
# else for a failed run.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$ROOT"
SCRIPTS="$ROOT/tasks/programbench/scripts"
source "$SCRIPTS/lib_setup.sh"

TASK="${TASK:?TASK=<instance_id> required (e.g. jgm__pandoc.5caad90)}"
OUT_DIR="${OUT_DIR:-$ROOT/out/pbench}"
PROFILE="${PROFILE:?PROFILE=pbench-single-node-<task> required}"
case "$PROFILE" in
    pbench-single-node-?*) ;;
    *) echo "[pbench] FATAL: this release supports PROFILE=pbench-single-node-<task> only" >&2; exit 1 ;;
esac
ENV_FILE="$ROOT/.env.$PROFILE"

env_default() {
    # Read one key from ENV_FILE when present; caller env always wins. The last line of the key counts, as
    # Compose and the generator read a profile (local additions come last).
    local key="$1"
    [ -r "$ENV_FILE" ] || return 0
    awk -F= -v k="$key" '$1==k{sub(/\r$/, ""); v=substr($0, length(k) + 2); found=1} END{if (found) print v}' "$ENV_FILE"
}
HOURS="${HOURS:-$(env_default HOURS)}"
HOURS="${HOURS:-$PBENCH_DEFAULT_HOURS}"
PBENCH_REPO="${PBENCH_REPO:-$(env_default PBENCH_REPO)}"
AGENSH_WAKE_SCHEDULE="${AGENSH_WAKE_SCHEDULE:-$(env_default AGENSH_WAKE_SCHEDULE)}"
PBENCH_BRINGUP_SETTLE_S="${PBENCH_BRINGUP_SETTLE_S:-$(env_default PBENCH_BRINGUP_SETTLE_S)}"
PBENCH_STAGGERED_BRINGUP="${PBENCH_STAGGERED_BRINGUP:-$(env_default PBENCH_STAGGERED_BRINGUP)}"
KICKOFF_WAIT_MS="${KICKOFF_WAIT_MS:-$(env_default KICKOFF_WAIT_MS)}"

run_budget_seconds() {
    # HOURS is hours (6, 1.5), or a duration as setup(hours=...) takes it (90m, 1h, 3600s).
    pbench_run_seconds "$HOURS"
}

run_budget_remaining() {
    local remain=$(( $1 - $2 )) floor
    floor=60
    [ "$remain" -lt "$floor" ] && remain="$floor"
    echo "$remain"
}
export AGENSH_RUN_START_MS="${AGENSH_RUN_START_MS:-$(python3 -c 'import time; print(int(time.time()*1000))')}"
DOCKER_ORG="${PROGRAMBENCH_DOCKER_ORG:-programbench}"
REPO="${PBENCH_REPO:-main}"
PB_REPO="${PROGRAMBENCH_REPO:-$HOME/programbench}"
export PBENCH_DOCKER="${PBENCH_DOCKER:-sudo docker}"

BIN_PATH="$OUT_DIR/$TASK/bin/executable"
# What the workers mount at /opt/pbench/executable: the reference once it is staged, /dev/null until then.
export PBENCH_BIN=/dev/null

log() { echo "[pbench] $*" >&2; }
die() { echo "[pbench] FATAL: $*" >&2; exit 1; }

wake_schedule() {
    # The wake ramp (core/common/wake_schedule.py): AGENSH_WAKE_SCHEDULE, seconds apart by minute of the ramp,
    # or by default 30 seconds apart in the first hour and 3 after it. $1 is the command (describe,
    # staggers WORKERS, ramp WORKERS).
    python3 "$ROOT/core/common/wake_schedule.py" "$@" ${AGENSH_WAKE_SCHEDULE:+"$AGENSH_WAKE_SCHEDULE"}
}

source "$SCRIPTS/lib_pbench_images.sh"
source "$SCRIPTS/lib_eval_slots.sh"

# ProgramBench's own prompts (its briefs); the role and the kickoff are the run's skills'.
TASK_PROMPTS="$ROOT/tasks/programbench/prompts"

render_prompt() {
    local file="$1" names="" kv
    shift
    [ -s "$file" ] || { echo "render_prompt: $file is missing" >&2; return 1; }
    # Restrict envsubst so shell examples and unrelated placeholders stay literal.
    for kv in "$@"; do names+="\${${kv%%=*}}"; done
    env "$@" envsubst "$names" < "$file"
}

command -v envsubst >/dev/null 2>&1 || die "envsubst not found (apt install gettext-base); it renders the task brief and the kickoff"

ORCH="$(env_default PBENCH_ORCHESTRATOR | tr -d ' ')"
ORCH="${PBENCH_ORCHESTRATOR:-${ORCH:-compose}}"
[ "$ORCH" = "compose" ] || die "PBENCH_ORCHESTRATOR='$ORCH'; this release supports single-node Compose only"

SKILLS_PID=""
SKILLS_STOP_S="${PBENCH_SKILLS_STOP_S:-60}"
[[ "$SKILLS_STOP_S" =~ ^[0-9]+$ ]] || die "PBENCH_SKILLS_STOP_S must be a nonnegative integer"

stop_skills() {
    # The skill runtime (skills/README.md) ends its runs and removes their containers and the network of
    # their agents when told to stop. Only a running child registered by this shell may be signalled,
    # and we wait for confirmed exit before touching run state or removing leftover skill containers.
    local pid="$SKILLS_PID" child owned=0 deadline=$((SECONDS + SKILLS_STOP_S))
    local config="${PROFILE_DATA_DIR:-}/skills/run.json" left
    if [ -n "$pid" ]; then
        if kill -0 "$pid" 2>/dev/null; then
            for child in $(jobs -pr); do
                [ "$child" != "$pid" ] || owned=1
            done
            [ "$owned" = 1 ] || { log "ERROR: cannot confirm ownership of skill runtime $pid"; return 1; }
            log "stopping skill runtime $pid"
            kill -TERM "$pid" 2>/dev/null || {
                ! kill -0 "$pid" 2>/dev/null || return 1
            }
            while kill -0 "$pid" 2>/dev/null; do
                if [ "$SECONDS" -ge "$deadline" ]; then
                    # It is this shell's own child, and a run must not go on (workers running, the
                    # submission unevaluated) because its runtime hangs: kill it, and what it left
                    # behind is removed below.
                    log "ERROR: skill runtime $pid did not stop in ${SKILLS_STOP_S}s; killing it"
                    kill -KILL "$pid" 2>/dev/null || true
                    deadline=$((SECONDS + 10))
                    while kill -0 "$pid" 2>/dev/null; do
                        [ "$SECONDS" -lt "$deadline" ] || { log "ERROR: skill runtime $pid could not be killed"; return 1; }
                        sleep 1
                    done
                    break
                fi
                sleep 1
            done
        fi
        wait "$pid" 2>/dev/null || true
        SKILLS_PID=""
    fi
    [ -f "$config" ] || return 0
    left="$(PYTHONPATH="$ROOT" python3 -m skills clean --config "$config" 2>/dev/null || true)"
    case "$left" in
        ''|'{"containers": 0, "network": "absent"}') ;;
        *) log "removed what the skills left behind: $left" ;;
    esac
}

[ -f "$ENV_FILE" ] || die "$ENV_FILE missing — generate it with tasks/programbench/scripts/pbench_gen_env.sh"
# The wake ramp, checked before anything is started; the settings it replaced are refused, not ignored.
for retired in PBENCH_WAKE_STAGGER_S PBENCH_WAKE_FAST_STAGGER_S PBENCH_WAKE_RAMP_SUBJ_S; do
    [ -z "${!retired:-}$(env_default "$retired")" ] \
        || die "$retired is no longer a setting: the wake ramp is AGENSH_WAKE_SCHEDULE (setup(wake_schedule=...)), such as 30:-60,3:61-"
done
WAKE_DESCRIBED="$(wake_schedule describe)" || die "AGENSH_WAKE_SCHEDULE='$AGENSH_WAKE_SCHEDULE' is not a wake schedule"

img_base="$DOCKER_ORG/$(printf '%s' "$TASK" | sed 's/__/_1776_/')"
CLEANROOM_TAG="$(pbench_cleanroom_tag "$ENV_FILE")" || die "reference image configuration mismatch"
CLEANROOM_IMG="$img_base:$CLEANROOM_TAG"

if [ -e "$OUT_DIR/$TASK" ]; then
    die "$OUT_DIR/$TASK already exists — leftover output from a prior run would be mixed in. Remove it (\`rm -rf $OUT_DIR/$TASK\`) before re-running."
fi
mkdir -p "$OUT_DIR/$TASK"

profile_required() {
    # A key the stack and the runner both need: a profile without it is regenerated, not guessed.
    local value
    value="$(env_default "$1")"
    [ -n "$value" ] || die "$ENV_FILE has no $1; generate the profile again (tasks/programbench/scripts/pbench_gen_env.sh)"
    printf '%s\n' "$value"
}
RUN_BUDGET_SECONDS="$(run_budget_seconds)" || die "the run's length cannot be read (HOURS=$HOURS)"
DATA_ROOT="$(env_default DATA_ROOT)"
DATA_ROOT="${DATA_ROOT:-../../.claude-team-data}"
case "$DATA_ROOT" in
    /*) ;;
    *) DATA_ROOT="$ROOT/core/docker/$DATA_ROOT" ;;
esac
DATA_ROOT="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve())' "$DATA_ROOT")"
ORG_NAME="$(profile_required ORG_NAME)" || exit 1

PROFILE_DATA_DIR="$DATA_ROOT/$PROFILE"
# The same test as the launcher's and the chain's: an empty directory is not leftover state.
if [ -e "$PROFILE_DATA_DIR" ] && { [ ! -d "$PROFILE_DATA_DIR" ] || [ -n "$(sudo ls -A "$PROFILE_DATA_DIR" 2>/dev/null)" ]; }; then
    die "$PROFILE_DATA_DIR is not empty — leftover state from a prior run would leak into this one (acp_session_id, gitea repo, mattermost history). Run \`make -C tasks/programbench/scripts clean PROFILE=$PROFILE\` first."
fi
# The stack's board and task channel: the profile's BOARD_ID and CHANNEL_NAME, else ProgramBench's.
stack_names="$(python3 "$SCRIPTS/pbench_profile.py" stack --profile "$ENV_FILE")" || die "cannot read the board and channel of $ENV_FILE"
eval "$stack_names"

EDGE_PORT="$(profile_required EDGE_HTTP_PORT)" || exit 1
GITEA_ADMIN_USER="$(profile_required GITEA_ADMIN_USER)" || exit 1
GITEA_ADMIN_PASSWORD="$(profile_required GITEA_ADMIN_PASSWORD)" || exit 1

EDGE_MM_PORT="$(profile_required EDGE_MM_PORT)" || exit 1
MATTERMOST_ADMIN_USER="$(profile_required MATTERMOST_ADMIN_USER)" || exit 1
MATTERMOST_ADMIN_PASSWORD="$(profile_required MATTERMOST_ADMIN_PASSWORD)" || exit 1
MATTERMOST_TEAM_NAME="$(env_default MATTERMOST_TEAM_NAME)"
MATTERMOST_TEAM_NAME="${MATTERMOST_TEAM_NAME:-$ORG_NAME}"
MM_BASE="http://localhost:${EDGE_MM_PORT}"
TEAM_REPO_URL="http://localhost:${EDGE_PORT}/${ORG_NAME}/${REPO}.git"

team_git() {
    # Run a command whose Git reaches the team repository as its administrator. The password comes from
    # an askpass helper: in a URL it would stay in the clone's configuration, which is kept with the
    # run's output, and show in the process list. The operator's own Git settings (credential helpers,
    # signing, line endings, ignore and attribute rules) must not shape what a team is seeded with or
    # what is exported from it.
    [ -x "$SCRIPTS/git_askpass.sh" ] || die "$SCRIPTS/git_askpass.sh is not executable; Git cannot sign in to the team repository"
    GIT_ASKPASS="$SCRIPTS/git_askpass.sh" GIT_TERMINAL_PROMPT=0 \
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_ATTR_NOSYSTEM=1 \
    GIT_CONFIG_COUNT=3 GIT_CONFIG_KEY_0=core.excludesFile GIT_CONFIG_VALUE_0=/dev/null \
    GIT_CONFIG_KEY_1=core.attributesFile GIT_CONFIG_VALUE_1=/dev/null \
    GIT_CONFIG_KEY_2=credential.helper GIT_CONFIG_VALUE_2='' \
    AGENSH_GIT_USER="$GITEA_ADMIN_USER" AGENSH_GIT_PASSWORD="$GITEA_ADMIN_PASSWORD" "$@"
}

export_submission() {
    # Export committed repository HEAD; retain a failure marker for manual recovery.
    mkdir -p "$OUT_DIR/$TASK"

    log "exporting submission from Gitea repo ${ORG_NAME}/${REPO} → $OUT_DIR/$TASK/"
    local attempt
    for attempt in 1 2 3; do
        if team_git python3 "$ROOT/tasks/programbench/scripts/pbench_submission.py" export \
            --from-gitea "$TEAM_REPO_URL" --task "$TASK" --out-dir "$OUT_DIR" \
            2>>"$OUT_DIR/$TASK/export.log"; then
            log "submission.tar.gz written (attempt $attempt)"
            rm -f "$OUT_DIR/$TASK/EXPORT_FAILED"
            return 0
        fi
        log "WARN: gitea export attempt $attempt/3 failed (see export.log)"
        [ "$attempt" -lt 3 ] && sleep $(( attempt * 15 ))
    done

    log "ERROR: gitea export FAILED after 3 attempts — this task has NO submission."
    log "ERROR: the repo is still intact under $PROFILE_DATA_DIR; recover with:"
    log "ERROR:   python3 tasks/programbench/scripts/pbench_submission.py export --from-gitea file://$PROFILE_DATA_DIR/gitea/git/repositories/${ORG_NAME}/${REPO}.git --task $TASK --out-dir $OUT_DIR"
    {
        echo "export failed after 3 attempts at $(date -u +%FT%TZ)"
        echo "task=$TASK profile=$PROFILE url=localhost:${EDGE_PORT}/${ORG_NAME}/${REPO}.git"
        echo "the gitea repo under DATA_ROOT is intact; this is an export failure, not a zero"
        echo "recover with: python3 tasks/programbench/scripts/pbench_submission.py export --from-gitea file://$PROFILE_DATA_DIR/gitea/git/repositories/${ORG_NAME}/${REPO}.git --task $TASK --out-dir $OUT_DIR"
    } > "$OUT_DIR/$TASK/EXPORT_FAILED"
    tar -czf "$OUT_DIR/$TASK/submission.tar.gz" -C "$OUT_DIR/$TASK" --files-from /dev/null 2>/dev/null || \
        : > "$OUT_DIR/$TASK/submission.tar.gz"
    return 1
}

dump_board_lifecycle() {
    local bs
    bs=$(sudo docker ps --filter "name=agensh-$PROFILE-board-service" \
         --format '{{.Names}}' 2>/dev/null | head -1)
    [ -z "$bs" ] && return 0
    log "dumping board lifecycle from $bs"
    sudo docker exec "$bs" python3 -c "
import json, urllib.request
try:
    boards = json.load(urllib.request.urlopen('http://127.0.0.1:8660/healthz', timeout=5))['boards']
except Exception as e:
    print('healthz failed:', e); raise SystemExit(0)
for b in boards:
    try:
        req = urllib.request.Request(
            f'http://127.0.0.1:8660/board/{b}/lifecycle?viewer=harness', method='POST')
        print(b, json.load(urllib.request.urlopen(req, timeout=15)).get('path'))
    except Exception as e:
        print(b, 'FAILED', e)
" >>"$OUT_DIR/$TASK/board-lifecycle.log" 2>&1 || true
}

quiesce_agents() {
    # Stop routers/CI first, then let workers archive while Gitea/MySQL stay up.
    local proj="agensh-$PROFILE"
    local ids agents
    ids=$(sudo docker ps -q \
            --filter "label=com.docker.compose.project=$proj" \
            --filter "name=mini-router" \
            --filter "name=act-runner" 2>/dev/null | sort -u)
    if [ -n "$ids" ]; then
        log "quiesce: stopping routers/runners for $proj before worker snapshots"
        sudo docker stop -t 10 $ids >/dev/null 2>&1 \
            || log "WARN: some routers/runners did not stop cleanly for $proj"
    fi
    agents=$(sudo docker ps -q \
            --filter "label=com.docker.compose.project=$proj" \
            --filter "name=agent-worker" 2>/dev/null | sort -u)
    if [ -n "$agents" ]; then
        log "quiesce: saving worker sessions for $proj (up to 600s; gitea/mysql stay up)"
        sudo docker stop -t 600 $agents >/dev/null 2>&1 \
            || log "WARN: some workers did not stop cleanly for $proj"
    fi
    sudo -n python3 "$ROOT/core/agent/archive.py" check "$PROFILE_DATA_DIR"
}

save_service_logs() {
    # Preserve router/proxy stdout before Compose removes the container records.
    local directory="$OUT_DIR/$TASK/service-logs" container service
    mkdir -p "$directory"
    while read -r container service; do
        [ -n "$container" ] && [ -n "$service" ] || continue
        sudo docker logs --timestamps "$container" >"$directory/$service.log" 2>&1 \
            || log "WARN: could not save $service logs for $PROFILE"
    done < <(sudo docker ps -a --filter "label=com.docker.compose.project=agensh-$PROFILE" \
        --format '{{.ID}} {{.Label "com.docker.compose.service"}}')
    date -u +%FT%TZ >"$directory/captured-at.txt"
    log "saved service stdout/stderr to $directory"
}

teardown() {
    # The exit trap also preserves recoverable state when the main path fails early.
    local rc="${1:-$?}" archives_ok=1 pid
    trap - EXIT
    log "teardown (rc=$rc): stopping skills, quiescing agents, exporting submission, stopping profile"
    # A wake still in flight would start containers behind the teardown.
    for pid in ${WAKE_PIDS[@]+"${WAKE_PIDS[@]}"}; do kill "$pid" 2>/dev/null || true; done
    if ! stop_skills; then
        log "ERROR: skill runtime termination unconfirmed; preserving containers and DATA_ROOT for recovery"
        [ "$rc" != 0 ] || rc=1
        exit "$rc"
    fi
    dump_board_lifecycle || true
    quiesce_agents || archives_ok=0
    export_submission || true
    save_service_logs || true
    if [ "$archives_ok" = 1 ]; then
        if ! pmake down PROFILE="$PROFILE" >/dev/null 2>&1; then
            log "ERROR: profile teardown failed; preserving exit status"
            [ "$rc" != 0 ] || rc=1
        fi
    else
        log "ERROR: incomplete shutdown archives; preserving containers and DATA_ROOT for recovery"
        [ "$rc" != 0 ] || rc=1
    fi
    exit "$rc"
}

seed_repo() {
    log "seeding cleanroom workspace from $CLEANROOM_IMG"
    if ! sudo docker image inspect "$CLEANROOM_IMG" >/dev/null 2>&1; then
        log "pulling $CLEANROOM_IMG (first run; agents get NO internet so this MUST happen host-side now)"
        sudo docker pull "$CLEANROOM_IMG" >/dev/null 2>&1 \
            || die "cannot pull $CLEANROOM_IMG (check task id / dockerhub access)"
    fi
    local cleanroom_id
    # Resolve the tag once so extracted assets and recorded provenance agree.
    cleanroom_id="$(sudo docker image inspect --format '{{.Id}}' "$CLEANROOM_IMG")" \
        || die "cannot identify reference image"
    local seed_dir="$OUT_DIR/$TASK/_seed"
    rm -rf "$seed_dir"; mkdir -p "$seed_dir"
    PROGRAMBENCH_DOCKER_ORG="$DOCKER_ORG" \
        python3 "$ROOT/tasks/programbench/scripts/pbench_submission.py" seed --image "$cleanroom_id" \
        --into "$seed_dir" --bin-out "$BIN_PATH" \
        || die "seed extraction failed"
    if [ -f "$BIN_PATH" ]; then
        # Workers may execute the reference as UID 10000, but may not read its bytes.
        sudo chown 0:0 "$BIN_PATH"
        sudo chmod 0111 "$BIN_PATH"
        sudo -n python3 - "$BIN_PATH" "$OUT_DIR/$TASK/reference.json" "$CLEANROOM_IMG" "$cleanroom_id" <<'PY'
import hashlib, json, pathlib, sys
binary, metadata, image, image_id = sys.argv[1:]
# Read in blocks: root's python3 may be older than 3.11, which has hashlib.file_digest.
value = hashlib.sha256()
with open(binary, 'rb') as stream:
    for block in iter(lambda: stream.read(1 << 20), b''):
        value.update(block)
digest = value.hexdigest()
pathlib.Path(metadata).write_text(json.dumps(dict(image=image, image_id=image_id,
    executable_sha256=digest, executable_bytes=pathlib.Path(binary).stat().st_size), indent=2) + '\n')
PY
        export PBENCH_BIN="$BIN_PATH"
        log "reference binary staged 0111 at $BIN_PATH (mounted /opt/pbench/executable)"
    else
        log "WARN: no reference binary extracted; agents will get /dev/null mount"
    fi
    log "seed workspace ready at $seed_dir (pushed to the team repository once the stack is up)"
    echo "$seed_dir" > "$OUT_DIR/$TASK/.seed_path"
}

# Passwords and tokens never go on a command line, which every user of the host can read in the process list:
# curl gets them from a config on a file descriptor (-K) and request bodies on its standard input.
curl_cfg() {   # curl_cfg NAME VALUE: one line of a curl config
    local value="${2//\\/\\\\}"
    value="${value//\"/\\\"}"
    printf '%s = "%s"\n' "$1" "$value"
}
mm_curl() { curl -K <(curl_cfg header "Authorization: Bearer $MM_ADMIN_TOKEN") "$@"; }

MM_ADMIN_TOKEN=""
mm_login() {
    [ -n "$MM_ADMIN_TOKEN" ] && return 0
    [ -n "$EDGE_MM_PORT" ] || { log "WARN: EDGE_MM_PORT unset; MM drive disabled"; return 1; }
    MM_ADMIN_TOKEN=$(PASSWORD="$MATTERMOST_ADMIN_PASSWORD" jq -nc --arg u "$MATTERMOST_ADMIN_USER" \
            '{login_id:$u, password:env.PASSWORD}' \
        | curl -sS -i --data-binary @- "${MM_BASE}/api/v4/users/login" \
        | awk -F': ' '/^[Tt]oken:/ {gsub(/\r/,""); print $2; exit}')
    [ -n "$MM_ADMIN_TOKEN" ] || { log "WARN: mattermost admin login failed; MM drive disabled"; return 1; }
    return 0
}
mm_user_id() {
    mm_login || return 1
    mm_curl -sS --max-time 30 \
        "${MM_BASE}/api/v4/users/username/$1" \
        | jq -r 'select(.status_code == null) | .id // empty'
}
mm_post() {
    mm_login || return 1
    mm_curl -fsS --max-time 30 -H 'Content-Type: application/json' \
        -X POST -d "$(jq -nc --arg c "$1" --arg m "$2" '{channel_id:$c, message:$m}')" \
        "${MM_BASE}/api/v4/posts" >/dev/null 2>&1
}

mm_dm_channel() {
    local user="$1"
    mm_login || return 1
    local me_id user_id
    me_id="$(mm_user_id "$MATTERMOST_ADMIN_USER")" || return 1
    user_id="$(mm_user_id "$user")" || return 1
    [ -n "$me_id" ] && [ -n "$user_id" ] || return 1
    local ch
    ch=$(mm_curl -sS --max-time 30 -H 'Content-Type: application/json' \
        -X POST -d "[\"$me_id\",\"$user_id\"]" \
        "${MM_BASE}/api/v4/channels/direct" | jq -r '.id // empty')
    [ -n "$ch" ] || return 1
    printf '%s' "$ch"
}

TASK_CHANNEL_ID=""
MM_TEAM_ID=""
mm_ensure_task_channel() {
    mm_login || return 1
    local team_id
    team_id=$(mm_curl -sS \
        "${MM_BASE}/api/v4/teams/name/${MATTERMOST_TEAM_NAME}" | jq -r 'select(.status_code == null) | .id // empty')
    if [ -z "$team_id" ]; then
        log "MM team ${MATTERMOST_TEAM_NAME} missing; creating it"
        team_id=$(mm_curl -sS -H 'Content-Type: application/json' \
            -X POST -d "$(jq -nc --arg n "$MATTERMOST_TEAM_NAME" \
                '{name:$n, display_name:$n, type:"O"}')" \
            "${MM_BASE}/api/v4/teams" | jq -r '.id // empty')
        [ -n "$team_id" ] || { log "WARN: could not create MM team"; return 1; }
    fi
    local admin_id; admin_id=$(mm_user_id "$MATTERMOST_ADMIN_USER") || true
    local n_workers
    n_workers="$(env_default PBENCH_WORKERS_PER_TEAM)"
    [[ "$n_workers" =~ ^[1-9][0-9]*$ ]] || { log "WARN: PBENCH_WORKERS_PER_TEAM is not set in .env.$PROFILE"; return 1; }
    local extra_team_members=()
    local wi
    for wi in $(seq 1 "$n_workers"); do
        extra_team_members+=("${ORG_NAME}-worker${wi}")
    done
    local m agent
    [ -n "$admin_id" ] && mm_curl -sS -H 'Content-Type: application/json' \
        -X POST -d "$(jq -nc --arg t "$team_id" --arg u "$admin_id" '{team_id:$t, user_id:$u}')" \
        "${MM_BASE}/api/v4/teams/${team_id}/members" >/dev/null 2>&1 || true
    for agent in "${extra_team_members[@]}"; do
        m=$(mm_user_id "$agent") || true
        [ -n "$m" ] && mm_curl -sS -H 'Content-Type: application/json' \
            -X POST -d "$(jq -nc --arg t "$team_id" --arg u "$m" '{team_id:$t, user_id:$u}')" \
            "${MM_BASE}/api/v4/teams/${team_id}/members" >/dev/null 2>&1 || true
    done
    local chan_name="$CHANNEL_NAME"
    local ch
    ch=$(mm_curl -sS \
        "${MM_BASE}/api/v4/teams/${team_id}/channels/name/${chan_name}" \
        | jq -r 'select(.status_code == null) | .id // empty')
    if [ -z "$ch" ]; then
        ch=$(mm_curl -sS -H 'Content-Type: application/json' \
            -X POST -d "$(jq -nc --arg t "$team_id" --arg n "$chan_name" \
                '{team_id:$t, name:$n, display_name:($n | gsub("-"; " ")), type:"P"}')" \
            "${MM_BASE}/api/v4/channels" | jq -r '.id // empty')
        [ -n "$ch" ] || { log "WARN: could not create MM task channel"; return 1; }
    fi
    local uid code
    for agent in "${extra_team_members[@]}"; do
        uid=$(mm_user_id "$agent") || true
        [ -n "$uid" ] || { log "WARN: no MM user id for $agent"; continue; }
        code=$(mm_curl -sS -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
            -X POST -d "$(jq -nc --arg u "$uid" '{user_id:$u}')" \
            "${MM_BASE}/api/v4/channels/${ch}/members" 2>/dev/null || echo 000)
        case "$code" in
            2*) ;;
            *) log "WARN: MM channel join failed for $agent (http=$code)" ;;
        esac
    done
    TASK_CHANNEL_ID="$ch"
    MM_TEAM_ID="$team_id"
    printf '%s %s' "$team_id" "$ch"
}

task_brief() {
    local tpl="$TASK_PROMPTS/task_brief.txt"
    [ ! -f "$PROFILE_DATA_DIR/skills/shared/prompts/task_brief.txt" ] || tpl="$PROFILE_DATA_DIR/skills/shared/prompts/task_brief.txt"
    render_prompt "$tpl" \
        TASK="$TASK" REPO="$REPO" MM_TEAM_ID="$MM_TEAM_ID" TASK_CHANNEL_ID="$TASK_CHANNEL_ID"
}

WAKE_STAGGERS=()
load_wake_staggers() {
    # The seconds to wait after each of the $1 wakes but the last, as the schedule plans them.
    local planned
    planned="$(wake_schedule staggers "$1")" || die "AGENSH_WAKE_SCHEDULE='$AGENSH_WAKE_SCHEDULE' is not a wake schedule"
    read -r -a WAKE_STAGGERS <<< "$planned" || true
}

prepare_worker_dirs() {
    # The router writes group messages into the worker's HOME, which the worker (UID 10000) owns.
    local wname="$1"
    local msg_dir="$PROFILE_DATA_DIR/agents/$wname/home/group-messages"
    mkdir -p "$msg_dir" 2>/dev/null \
        || sudo install -d -o 10000 -g 10000 "$msg_dir" 2>/dev/null \
        || true
    if [ -d "$msg_dir" ]; then
        sudo chown 10000:10000 "$PROFILE_DATA_DIR/agents/$wname" "$PROFILE_DATA_DIR/agents/$wname/home" "$msg_dir" 2>/dev/null || true
    fi
}

start_agent_containers() {
    # Returns 1 when the worker's containers could not be started before the run's deadline.
    local wi="$1" wname="$2" out try=1
    prepare_worker_dirs "$wname"
    until out="$(pmake start PROFILE="$PROFILE" UP_FLAGS=--no-deps \
            SERVICES="agent-worker${wi} mini-router-worker${wi}" 2>&1)"; do
        [ "$(date +%s)" -lt "$RUN_DEADLINE" ] \
            || { log "ERROR: containers of $wname could not be started before the deadline"; return 1; }
        log "WARN: container start failed for $wname (try $try); retrying in ${PBENCH_START_RETRY_S:-30}s"
        printf '%s\n' "$out" | tail -n 5 | while IFS= read -r l; do log "    $l"; done
        try=$((try + 1))
        sleep "${PBENCH_START_RETRY_S:-30}"
    done
    log "started containers for $wname"
}

kickoff_wait_ms() {
    # How long a worker's router holds other events for the kickoff (KICKOFF_WAIT_MS): the time from the
    # start of its container to its direct message, with room for a slow start and the message's retries.
    local workers="$1" seconds="${PBENCH_BRINGUP_SETTLE_S:-20}" margin=300
    if [ "${PBENCH_STAGGERED_BRINGUP:-1}" != "1" ]; then
        # Every router starts at once, and the last worker's message comes a whole ramp later.
        seconds="$(wake_schedule ramp "$workers")" || die "AGENSH_WAKE_SCHEDULE='$AGENSH_WAKE_SCHEDULE' is not a wake schedule"
        margin=$(( margin + 2 * workers ))
    fi
    echo $(( (seconds + margin) * 1000 ))
}

wake_worker() {
    # One worker's wake: its containers, the time its router needs to connect, then the kickoff by
    # direct message. Each wake runs beside the others, so a slow start does not stretch the ramp.
    # Until the kickoff arrives the router holds everything else, so a kickoff that fails is retried.
    local wi="$1" wname="${ORG_NAME}-worker$1" dmch try
    if [ "${PBENCH_STAGGERED_BRINGUP:-1}" = "1" ]; then
        start_agent_containers "$wi" "$wname" || return 1
        sleep "${PBENCH_BRINGUP_SETTLE_S:-20}"
    fi
    for try in 1 2 3; do
        dmch="$(mm_dm_channel "$wname" 2>/dev/null)" || dmch=""
        if [ -n "$dmch" ] && mm_post "$dmch" "$KICKOFF"; then
            log "woke $wname"
            return 0
        fi
        [ "$try" -ge 3 ] || sleep "${PBENCH_KICKOFF_RETRY_S:-5}"
    done
    log "ERROR: the kickoff could not be delivered to $wname in 3 attempts; it was not woken"
    return 1
}

wake_team() {
    # Wakes begin a stagger apart whatever each one takes, and none begins after the budget is spent.
    local n_workers="$1" wi woke
    local wake_dir="$OUT_DIR/$TASK/_wake"
    mkdir -p "$wake_dir"
    load_wake_staggers "$n_workers"
    for wi in $(seq 1 "$n_workers"); do
        if [ "$(date +%s)" -ge "$RUN_DEADLINE" ]; then
            log "ERROR: the run's budget was spent during the wake ramp; workers $wi..$n_workers were never started"
            break
        fi
        ( wake_worker "$wi" && : > "$wake_dir/$wi" ) &
        WAKE_PIDS+=($!)
        watch_skills
        [ "$wi" -ge "$n_workers" ] || sleep "${WAKE_STAGGERS[wi - 1]}"
    done
    [ ${#WAKE_PIDS[@]} -eq 0 ] || wait "${WAKE_PIDS[@]}" || true
    WAKE_PIDS=()
    woke="$(find "$wake_dir" -type f | wc -l)"
    rm -rf "$wake_dir"
    # The kickoff reaches workers only by direct message; issue #1 is the task's record.
    [ "$woke" -gt 0 ] || die "no worker was woken (0/$n_workers)"
    if [ "$woke" -lt "$n_workers" ]; then
        log "ERROR: wake incomplete: $woke/$n_workers agents"
        echo "woke $woke of $n_workers workers" > "$OUT_DIR/$TASK/WAKE_INCOMPLETE"
    else
        log "wake complete: $woke/$n_workers agents"
    fi
}

RUN_CONFIG=""
RUN_DEADLINE=0
SKILLS_RESTARTS=0
WAKE_PIDS=()

start_skills() {
    PYTHONPATH="$ROOT" python3 -m skills run --config "$RUN_CONFIG" >> "$OUT_DIR/$TASK/skills.log" 2>&1 &
    SKILLS_PID=$!
}

watch_skills() {
    # The skill runtime ends with the run's clock. Gone earlier, the run has lost its deadline reminders,
    # watchdogs and testers: say so, record it beside the run's output, and start it once more. It
    # resumes from the state, schedule and event offsets it saved (skills/infra/runtime.py).
    local rc=0 now restarted=no
    [ -n "$SKILLS_PID" ] || return 0
    ! kill -0 "$SKILLS_PID" 2>/dev/null || return 0
    wait "$SKILLS_PID" 2>/dev/null || rc=$?
    SKILLS_PID=""
    now=$(date +%s)
    [ "$rc" != 0 ] || [ "$now" -lt $((RUN_DEADLINE - 5)) ] || return 0
    log "ERROR: the skill runtime exited (status $rc) $((now - PBENCH_RUN_T0))s into the run; see $OUT_DIR/$TASK/skills.log"
    if [ "$SKILLS_RESTARTS" -lt 1 ] && [ "$now" -lt "$RUN_DEADLINE" ]; then
        SKILLS_RESTARTS=$((SKILLS_RESTARTS + 1))
        restarted=yes
        # What its agents left running would otherwise work on, unsupervised, beside the new runtime's.
        PYTHONPATH="$ROOT" python3 -m skills clean --config "$RUN_CONFIG" >/dev/null 2>&1 || true
        start_skills
        log "ERROR: restarted the skill runtime once (pid $SKILLS_PID); if it exits again the run goes on without its skills"
    else
        log "ERROR: the run goes on WITHOUT its skills: no deadline reminders, watchdogs or testers from here on"
    fi
    echo "$(date -u +%FT%TZ) status=$rc elapsed=$((now - PBENCH_RUN_T0))s restarted=$restarted" \
        >> "$OUT_DIR/$TASK/SKILLS_RUNTIME_DIED"
}

seed_team_repository() {
    # Commit the cleanroom workspace on top of the team repository's main.
    local seed_dir="$1" push_tmp="$OUT_DIR/$TASK/_push"
    log "cloning team repo to seed initial commit"
    local _seeded=0 _try
    for _try in 1 2 3 4 5; do
        rm -rf "$push_tmp"
        if team_git git clone --quiet "$TEAM_REPO_URL" "$push_tmp" 2>/dev/null; then _seeded=1; break; fi
        log "WARN: clone attempt $_try/5 failed; retrying in $((_try * 5))s"
        sleep $((_try * 5))
    done
    [ "$_seeded" = 1 ] || die "could not clone the team repository after 5 attempts; the task was not seeded"
    cp -a "$seed_dir/." "$push_tmp/" || die "could not copy the cleanroom workspace into the team repository"
    ( cd "$push_tmp" \
        && git config user.email "chairman@${ORG_NAME}.local" \
        && git config user.name "$GITEA_ADMIN_USER" \
        && team_git git add -A \
        && team_git git commit -qm "pbench: seed cleanroom workspace ($TASK)" \
        && team_git git push -q origin HEAD ) \
        || die "seed push failed; workers would start from an empty repository"
}

push_seed_and_drive() {
    seed_team_repository "$(cat "$OUT_DIR/$TASK/.seed_path")"

    local _mm
    _mm="$(mm_ensure_task_channel)" || die "could not prepare the Mattermost team and its task channel"
    MM_TEAM_ID="${_mm%% *}"
    TASK_CHANNEL_ID="${_mm##* }"
    mm_login || die "Mattermost admin login failed; no worker can be woken"

    # Charge activation time to the shared wall-clock budget, starting before ramp-up.
    PBENCH_RUN_T0=$(date +%s)
    export PBENCH_RUN_T0
    export AGENSH_RUN_START_MS="$((PBENCH_RUN_T0 * 1000))"
    RUN_DEADLINE=$(( PBENCH_RUN_T0 + $(run_budget_seconds) ))
    # The run's clock, for the bridges and the identity service, and the run's harness skills: everything
    # the harness does around the workers' loop (skills/README.md). The profile names them (PBENCH_SKILLS).
    RUN_CONFIG="$(python3 "$SCRIPTS/pbench_skills.py" --profile "$PROFILE" \
        --start-ms "$AGENSH_RUN_START_MS" --seconds "$(run_budget_seconds)" --reference "$BIN_PATH" \
        --mm-team-id "$MM_TEAM_ID" --task-channel-id "$TASK_CHANNEL_ID" --repo "$REPO")" \
        || die "could not configure the run's clock and skills"
    # What a worker's session begins with, before the task issue is opened or a worker starts: the
    # workers' role and the kickoff (the worker skill's), what the run's skills tell the workers, and
    # any brief a skills config overrides.
    PYTHONPATH="$ROOT" python3 -m skills export-prompts --config "$RUN_CONFIG" \
        --out-dir "$PROFILE_DATA_DIR/skills/shared" >/dev/null \
        || die "could not export the workers' role, the kickoff and the skill briefs"

    local brief; brief="$(task_brief)"
    KICKOFF="$(render_prompt "$PROFILE_DATA_DIR/skills/shared/prompts/kickoff.txt" TASK_BRIEF="$brief")"
    # The brief as given: the identity service wakes a replacement worker with it (issue #1 can be edited).
    printf '%s\n' "$brief" > "$PROFILE_DATA_DIR/control/task_brief.md" || die "cannot record the task brief"

    # Issue #1 is the task's record: the role prompt points workers at it, and a replacement worker's
    # first message is its body.
    log "opening task issue (no assignee; peers self-select)"
    local issue_try
    for issue_try in 1 2 3; do
        if curl -fsS -K <(curl_cfg user "${GITEA_ADMIN_USER}:${GITEA_ADMIN_PASSWORD}") \
            -H 'Content-Type: application/json' \
            -d "$(python3 -c 'import json,sys; print(json.dumps({"title": f"[pbench] {sys.argv[1]}", "body": sys.argv[2]}))' "$TASK" "$brief")" \
            "http://localhost:${EDGE_PORT}/api/v1/repos/${ORG_NAME}/${REPO}/issues" \
            >/dev/null 2>&1; then
            log "task issue opened"
            break
        fi
        if [ "$issue_try" -ge 3 ]; then
            log "ERROR: could not open the task issue; a replacement worker will find no task brief in issue #1"
            break
        fi
        sleep 5
    done

    local n_workers_wake wi
    n_workers_wake="$(env_default PBENCH_WORKERS_PER_TEAM)"
    [[ "$n_workers_wake" =~ ^[1-9][0-9]*$ ]] || die "PBENCH_WORKERS_PER_TEAM is not set in .env.$PROFILE"
    log "waking $n_workers_wake agents by DM: $WAKE_DESCRIBED"
    # The routers take this from the runner (tasks/programbench/scripts/Makefile forwards it) unless the profile sets it.
    export KICKOFF_WAIT_MS="${KICKOFF_WAIT_MS:-$(kickoff_wait_ms "$n_workers_wake")}"
    [[ "$KICKOFF_WAIT_MS" =~ ^[0-9]+$ ]] || die "KICKOFF_WAIT_MS='$KICKOFF_WAIT_MS' must be a whole number of milliseconds"
    log "routers hold other events for the kickoff for up to $((KICKOFF_WAIT_MS / 1000))s"
    start_skills
    log "skills started (pid $SKILLS_PID): $(PYTHONPATH="$ROOT" python3 -m skills check --config "$RUN_CONFIG")"
    if [ "${PBENCH_STAGGERED_BRINGUP:-1}" != "1" ]; then
        local worker_services=""
        for wi in $(seq 1 "$n_workers_wake"); do
            prepare_worker_dirs "${ORG_NAME}-worker${wi}"
            worker_services+=" agent-worker${wi} mini-router-worker${wi}"
        done
        pmake start PROFILE="$PROFILE" UP_FLAGS=--no-deps SERVICES="$worker_services" \
            || die "could not start workers"
    fi

    wake_team "$n_workers_wake"
}

agent_image() {
    # Compose takes the image from the profile alone.
    local img
    img="$(env_default AGENT_IMAGE | tr -d ' \r')"
    [ -n "$img" ] && printf '%s\n' "$img"
}

clear_stale_containers() {
    local stale
    stale="$(sudo docker ps -aq --filter "label=com.docker.compose.project=agensh-$PROFILE" 2>/dev/null || true)"
    [ -n "$stale" ] || return 0
    log "clearing $(echo "$stale" | wc -l) stale container record(s) for $PROFILE"
    echo "$stale" | xargs -r sudo docker rm -f >/dev/null 2>&1 || true
}

main() {
    log "TASK=$TASK HOURS=$HOURS OUT_DIR=$OUT_DIR PROFILE=$PROFILE"
    trap 'teardown "$?"' EXIT

    # The run's skills, as the profile names them, and what they begin a worker's session with: refused here
    # rather than once the stack is up.
    python3 "$SCRIPTS/pbench_skills.py" --profile "$PROFILE" --check >/dev/null \
        || die "the skill config of .env.$PROFILE cannot run (pbench_skills.py --profile $PROFILE --check says why)"
    [ "${AGENSH_EVALUATE_WITH_SERVICES:-$(env_default AGENSH_EVALUATE_WITH_SERVICES)}" != 1 ] \
        || die "ProgramBench evaluates a submission after its stack is down: setup(evaluate_with_services=True) is not for it"
    seed_repo
    local agent_img
    agent_img="$(agent_image)" || die "AGENT_IMAGE is not set in .env.$PROFILE"
    log "agent image: $agent_img"
    sudo docker image inspect "$agent_img" >/dev/null 2>&1 \
        || die "agent image missing: $agent_img (build it with tasks/programbench/scripts/pbench_build_pertask_images.sh)"
    log "bringing up $PROFILE stack"
    pmake render PROFILE="$PROFILE" || die "the stack of $PROFILE could not be rendered"
    local _want_w _got_w _base
    _base="$(pmake compose-file PROFILE="$PROFILE")"
    _want_w="$(env_default PBENCH_WORKERS_PER_TEAM | tr -d ' ')"
    [ -f "$_base" ] || die "the stack was not rendered: $_base"
    _got_w="$(grep -cE '^  agent-worker[0-9]+:' "$_base" || true)"
    [ "$_got_w" = "$_want_w" ] \
        || die "the rendered stack $_base has $_got_w workers, .env.$PROFILE asks for ${_want_w:-none}"
    log "stack rendered: $_want_w workers/team"
    local up_lock="/tmp/pbench-make-up.lock" up_lock_fd
    # Serialize infrastructure bring-up across experiments, and users, sharing this host.
    shared_lock "$up_lock" || die "cannot open $up_lock"
    up_lock_fd="$REPLY"
    flock -w 900 "$up_lock_fd" || die "could not acquire $up_lock in 15min"
    log "acquired make-up lock (pid $$)"
    local infra
    infra="$(pmake compose-services PROFILE="$PROFILE" \
             | grep -vE '^(agent|mini-router)-worker[0-9]+$' | tr '\n' ' ')"
    [ -n "$infra" ] || die "could not enumerate infrastructure services for $PROFILE"
    clear_stale_containers
    # This user's skill runtime writes here, and the workers read what it shares; the run's clock is
    # written here too. Docker would create these as root.
    mkdir -p "$PROFILE_DATA_DIR/skills/shared" "$PROFILE_DATA_DIR/control"
    pmake up PROFILE="$PROFILE" SERVICES="$infra" || die "make up (infra) failed"
    exec {up_lock_fd}<&-

    push_seed_and_drive

    local secs
    secs="$(run_budget_seconds)"
    if [ -n "${PBENCH_RUN_T0:-}" ]; then
        _elapsed=$(( $(date +%s) - PBENCH_RUN_T0 ))
        [ "$_elapsed" -lt 0 ] && _elapsed=0
        _remain="$(run_budget_remaining "$secs" "$_elapsed")"
        log "agents working for ${HOURS}h (${secs}s); ${_elapsed}s spent waking, sleeping ${_remain}s"
        secs="$_remain"
    else
        log "agents working for ${HOURS}h (${secs}s); waiting…"
    fi
    local stop_file="$PROFILE_DATA_DIR/control/stop.json"
    local stop_mode="" stop_reason=""
    local deadline_ts=$(( $(date +%s) + secs ))
    # A stop a skill asked for during the wake ramp is acted on now (the data directory started empty).
    while [ "$(date +%s)" -lt "$deadline_ts" ]; do
        if [ -f "$stop_file" ]; then
            read -r stop_mode stop_reason < <(python3 - "$stop_file" <<'PYEOF'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    print(d.get("mode", "finalize"), d.get("reason", ""))
except Exception:
    print("finalize", "parse_error")
PYEOF
            )
            log "stop signal received from skills: mode=${stop_mode:-finalize} reason=${stop_reason:-none}"
            break
        fi
        watch_skills
        local _left=$(( deadline_ts - $(date +%s) ))
        if [ "$_left" -gt 5 ]; then
            sleep 5
        elif [ "$_left" -gt 0 ]; then
            sleep "$_left"
        fi
    done

    if [ "$stop_mode" = "pause" ]; then
        log "pausing run (reason=${stop_reason:-requested}); preserving volumes and state in $PROFILE_DATA_DIR"
        trap - EXIT
        dump_board_lifecycle || true
        stop_skills || die "skill runtime termination unconfirmed during pause; preserving containers and DATA_ROOT"
        quiesce_agents || {
            save_service_logs || true
            die "incomplete shutdown archives during pause; preserving containers and DATA_ROOT"
        }
        save_service_logs
        pmake down PROFILE="$PROFILE" >/dev/null 2>&1 || true
        # Not a finished run: the team's work is in the profile's data, which whoever started this
        # run must keep (no snapshot-and-clean, no evaluation).
        echo "paused at $(date -u +%FT%TZ) (reason: ${stop_reason:-requested}); the team's state is in $PROFILE_DATA_DIR" \
            > "$OUT_DIR/$TASK/RUN_PAUSED"
        exit 5
    fi

    if [ -n "$stop_mode" ]; then
        log "early finalize requested (reason=${stop_reason:-requested}); exporting + evaluating"
    else
        log "wall-clock budget elapsed; exporting + evaluating"
    fi

    trap - EXIT
    # main is read at the deadline; the skill runtime, which ends with the clock, is stopped after.
    dump_board_lifecycle || true
    local exported=0
    export_submission && exported=1
    stop_skills || {
        save_service_logs || true
        die "skill runtime termination unconfirmed; preserving containers and DATA_ROOT for recovery"
    }
    quiesce_agents || {
        save_service_logs || true
        log "ERROR: incomplete shutdown archives; preserving containers and DATA_ROOT for recovery"
        # The submission was taken at the deadline, before shutdown: it can still be evaluated.
        [ "$exported" = 1 ] && exit 4
        exit 1
    }
    save_service_logs
    pmake down PROFILE="$PROFILE" >/dev/null 2>&1 || true
    [ "$exported" = 1 ] || die "the submission could not be exported (see $OUT_DIR/$TASK/EXPORT_FAILED); nothing to evaluate"
    # The chain (pbench_chain.sh) evaluates it once the run's data is copied away.
    log "submission exported to $OUT_DIR/$TASK/submission.tar.gz"
}

main "$@"
