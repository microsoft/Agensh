#!/usr/bin/env bash
# Build one worker image per task from its v6 cleanroom and the cached MCP artifact.
# JOBS bounds concurrent builds; individual logs and a summary are written under out/.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"; cd "$ROOT" || exit 1
SCRIPTS="$ROOT/tasks/programbench/scripts"
source "$SCRIPTS/lib_setup.sh"
pbench_setup "$@" || exit $?
JOBS="${JOBS:-6}"
CLEANROOM_TAG="${PBENCH_CLEANROOM_TAG:-task_cleanroom_v6}"
LOGDIR="$ROOT/out/pertask-build"
# The image core/agent/Dockerfile.base builds (REPRODUCE.md 3.3): a host shared with other checkouts gives it a
# private tag.
AGENT_BASE_IMAGE="${AGENT_BASE_IMAGE:-agensh-agent-base:pbench}"
SUMMARY="$LOGDIR/summary.txt"

TASKS="${TASKS:-$PBENCH_DEFAULT_TASKS}"
# shellcheck disable=SC2086
pbench_require_tasks $TASKS || exit $?

log() { echo "[build $(date -u +%H:%M:%S)] $*"; }

fail=0
# Require all base images before spending time on any per-task build.
for t in $TASKS; do
    img="programbench/${t/__/_1776_}:${CLEANROOM_TAG}"
    sudo docker image inspect "$img" >/dev/null 2>&1 || { log "FATAL: base missing: $img"; fail=1; }
done
sudo docker image inspect "$AGENT_BASE_IMAGE" >/dev/null 2>&1 \
    || { log "FATAL: $AGENT_BASE_IMAGE missing (source of gitea-mcp)"; fail=1; }
[ "$fail" = 0 ] || exit 1
# Only a build that starts replaces the last one's summary.
mkdir -p "$LOGDIR"
: > "$SUMMARY"

short() { t="${1#*__}"; echo "${t%%.*}" | tr -cd 'a-z0-9-'; }

build_one() {
    local t="$1"
    local base="programbench/${t/__/_1776_}:${CLEANROOM_TAG}"
    local lg="$LOGDIR/$(short "$t").log"
    # The harness, release and image name the task's profile will hold (pbench_gen_env.sh).
    # shellcheck disable=SC2034
    local settings expected_harness expected_version expected_model expected_workers expected_image
    if ! settings="$(python3 "$SCRIPTS/pbench_profile.py" expect --task "$t" -- "${HARNESS_ARGS[@]}" 2>"$lg")"; then
        echo "FAIL $t (settings; see $lg)" >> "$SUMMARY"
        return
    fi
    eval "$settings"
    local name="$expected_image"
    if sudo docker build -f core/agent/Dockerfile \
         --build-arg TASK_IMAGE="$base" --build-arg AGENT_BASE_IMAGE="$AGENT_BASE_IMAGE" \
         --build-arg AGENT_HARNESS="$expected_harness" \
         --build-arg "${expected_harness^^}_CLI_VERSION=$expected_version" -t "$name" . >>"$lg" 2>&1; then
        local ok
        if ! sudo docker run --rm --network none --entrypoint python3 "$name" \
            /opt/agensh/check_harness.py "$expected_harness" "$expected_version" >>"$lg" 2>&1; then
            echo "FAIL $name (harness check; see $lg)" >> "$SUMMARY"
            return
        fi
        ok=$(sudo docker run --rm --network none --entrypoint sh "$name" -c '
            n=$(command -v node >/dev/null && echo onpath || echo private)
            m=$(python3 -c "import json;print(\"board\" in json.load(open(\"/opt/agensh/config/mcp.json.tmpl\"))[\"mcpServers\"])" 2>/dev/null)
            echo "node=$n board=$m harness=$AGENT_HARNESS"' 2>/dev/null)
        echo "OK   $name  $ok" >> "$SUMMARY"
    else
        echo "FAIL $name  (see $lg)" >> "$SUMMARY"
    fi
}

log "building $(echo $TASKS | wc -w) images, ${JOBS} at a time -> $LOGDIR"
# Each build appends one result; wait for a slot before starting another.
for t in $TASKS; do
    build_one "$t" &
    while [ "$(jobs -rp | wc -l)" -ge "$JOBS" ]; do sleep 5; done
done
wait
log "=== done ==="
sort "$SUMMARY"
failed=$(grep -c '^FAIL' "$SUMMARY" || true)
echo "  ok=$(grep -c '^OK' "$SUMMARY" || true)  failed=$failed"
[ "$failed" -eq 0 ]
