#!/usr/bin/env bash
# Stop all running agensh-* Compose projects, assuming they are orphaned after boot (and the omcgitea-* ones of
# revisions before the name changed).
# Driver liveness is not checked; profile data is preserved.
# PBENCH_GUARD_DRY_RUN=1 lists affected projects without stopping containers.
set -u
ROOT="${PBENCH_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}"
LOG="${PBENCH_GUARD_LOG:-$ROOT/out/reboot-guard.log}"
DRY="${PBENCH_GUARD_DRY_RUN:-0}"

DOCKER="docker"
command -v sudo >/dev/null 2>&1 && DOCKER="sudo docker"

projects=$($DOCKER ps --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null \
           | grep -E '^(agensh|omcgitea)-' | sort -u)

if [ "$DRY" = "1" ]; then
    printf '%s\n' "$projects"
    exit 0
fi

if [ -z "$projects" ]; then
    # Said to the journal only: at boot this runs as root, and a directory it made in the checkout
    # (out/) would be root's, where the launcher writes later.
    echo "[reboot-guard $(date -u +%FT%TZ)] no agensh stacks running; nothing to do"
    exit 0
fi
# The log goes where the checkout already keeps its output; otherwise to the journal alone.
if [ -d "$(dirname "$LOG")" ]; then
    say() { echo "[reboot-guard $(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }
else
    LOG=/dev/null
    say() { echo "[reboot-guard $(date -u +%FT%TZ)] $*"; }
fi

say "found $(printf '%s\n' "$projects" | grep -c .) orphaned stack(s) after boot:"
printf '%s\n' "$projects" | sed 's/^/    /' | tee -a "$LOG"

for proj in $projects; do
    profile="${proj#agensh-}"
    n=$($DOCKER ps -q --filter "label=com.docker.compose.project=$proj" 2>/dev/null | grep -c . || true)
    say "stopping $proj ($n containers, profile=$profile) — data preserved"
    # An earlier revision's stack (omcgitea-*) is not this checkout's `make down`: it is stopped by label.
    if [ "$profile" = "$proj" ] \
        || ! timeout 300 make -C "$ROOT/tasks/programbench/scripts" down PROFILE="$profile" >>"$LOG" 2>&1; then
        # Label-scoped fallback handles projects of other benchmarks and ones whose profile is gone.
        say "WARN: make down failed for $proj; stopping its containers by label"
        ids=$($DOCKER ps -q --filter "label=com.docker.compose.project=$proj" 2>/dev/null)
        [ -n "$ids" ] && $DOCKER stop -t 10 $ids >>"$LOG" 2>&1 || true
    fi
done

say "done; the launcher did not survive the reboot, so these were orphans"
say "an interrupted task keeps its data directory and partial output, and a new launch refuses to start over them"
say "to keep its work: export the team repository with tasks/programbench/scripts/pbench_submission.py export"
say "    --from-gitea file://<data-root>/<profile>/gitea/git/repositories/<org>/<repo>.git --task <task> --out-dir out/<profile>,"
say "    evaluate it with PHASE=eval tasks/programbench/scripts/pbench_chain.sh, and copy what else you need from the data directory"
say "then, or to discard it: make -C tasks/programbench/scripts clean PROFILE=<profile>, and move out/<profile>/<task> away"
