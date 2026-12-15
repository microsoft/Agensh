#!/usr/bin/env bash
# Generate private per-task Compose profiles with model, image and network settings.
# Regenerating a profile keeps its passwords and the local additions below its marker line.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SCRIPTS="$ROOT/tasks/programbench/scripts"
source "$SCRIPTS/lib_setup.sh"
pbench_setup "$@" || exit $?
ENV_DIR="${ENV_DIR:-$ROOT}"
umask 077

MODE="${MODE:-single-node}"
[ "$MODE" = "single-node" ] || { echo "FATAL: MODE='$MODE'; this release supports single-node only" >&2; exit 2; }
PROFILE_SUFFIX="${PROFILE_SUFFIX:-}"
[[ -z "$PROFILE_SUFFIX" || "$PROFILE_SUFFIX" =~ ^[a-z0-9][a-z0-9-]*$ ]] \
    || { echo "FATAL: PROFILE_SUFFIX must begin with a lowercase letter or digit and contain only lowercase letters, digits and hyphens" >&2; exit 2; }
PORT_BASE="${PORT_BASE:-22000}"
SUBNET_OCTET="${SUBNET_OCTET:-216}"
WORKERS="${WORKERS:-$PBENCH_DEFAULT_WORKERS}"
# What the harness does around the workers' loop is steered by one Python skills config
# (SKILL_CONFIG, default tasks/programbench/skill_pack.py; see skills/README.md), with optional
# SKILL_PARAMS overrides and SKILLS / SKILL_DISABLE group filters.
# Leaving SKILLS unset runs the skills SKILL_CONFIG has on; SKILLS=none disables them.
export PBENCH_SKILLS="${SKILLS-}"
export SKILL_CONFIG="${SKILL_CONFIG:-}"
export SKILL_PARAMS="${SKILL_PARAMS:-}"
export SKILL_DISABLE="${SKILL_DISABLE:-}"
TASKS="${TASKS:-$PBENCH_DEFAULT_TASKS}"
# shellcheck disable=SC2086
pbench_require_tasks $TASKS || exit $?

creds="$HOME/.pbench-upstream.env"
cred() { [ -r "$creds" ] && awk -F= -v k="$1" '$1==k{print substr($0, length(k) + 2); exit}' "$creds"; }
LLM_UPSTREAM="${LLM_UPSTREAM:-$(cred LLM_UPSTREAM)}"
LLM_UPSTREAM_TOKEN="${LLM_UPSTREAM_TOKEN:-$(cred LLM_UPSTREAM_TOKEN)}"
[ -n "$LLM_UPSTREAM" ] && [ -n "$LLM_UPSTREAM_TOKEN" ] \
    || { echo "FATAL: LLM_UPSTREAM and LLM_UPSTREAM_TOKEN must be set in $creds or the environment" >&2; exit 1; }
export LLM_UPSTREAM LLM_UPSTREAM_TOKEN

mkdir -p "$ENV_DIR"
for task in $TASKS; do
    t="${task#*__}"; short="$(echo "${t%%.*}" | tr -cd 'a-z0-9-')"
    out="$ENV_DIR/.env.pbench-$MODE-$short${PROFILE_SUFFIX:+-$PROFILE_SUFFIX}"
    # Subnets are sized for the team's agent/router pairs; the profile is published atomically, mode 600.
    python3 "$SCRIPTS/pbench_profile.py" generate "$out" "$MODE" "$task" "$(pbench_task_index "$task")" \
        "$PORT_BASE" "$SUBNET_OCTET" "$WORKERS" -- "${HARNESS_ARGS[@]}" \
        || { echo "FATAL: generating $out failed" >&2; exit 1; }
done
