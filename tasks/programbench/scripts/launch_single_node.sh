#!/usr/bin/env bash
# Preflight the recorded team configuration, then launch tasks sequentially.
# lib_launch.sh runs each inference phase and overlaps its evaluation with the next.

set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$ROOT" || { echo "FATAL: cannot cd $ROOT" >&2; exit 1; }
SCRIPTS="$ROOT/tasks/programbench/scripts"
source "$SCRIPTS/lib_setup.sh"
# A launch runs each profile's own harness release unless the caller names one: none is looked up.
PBENCH_KEEP_LATEST=1 pbench_setup "$@" || exit $?
REQUESTED_AGENT_HARNESS="$AGENT_HARNESS"

MODE=single-node
TASKS="${TASKS:-$PBENCH_DEFAULT_TASKS}"
HOURS="${HOURS:-$PBENCH_DEFAULT_HOURS}"
WORKERS="${WORKERS:-$PBENCH_DEFAULT_WORKERS}"
source "$SCRIPTS/lib_launch.sh"
source "$SCRIPTS/lib_pbench_images.sh"
mkdir -p "$TRAJ_ROOT" "$ROOT/out"

n_tasks=$(wc -w <<<"$TASKS")

log "preflight over $n_tasks tasks, run $SUFFIX"

# What each task's profile must hold, by the documented precedence: harness.json defaults, the skill
# config (setup() then for_task()), the caller's environment, then --agent-harness/--harness-version.
declare -A EXPECTED_HARNESS=() EXPECTED_VERSION=() EXPECTED_MODEL=() EXPECTED_WORKERS=()
for task in $TASKS; do
    profile_file="$ROOT/.env.$(task_profile "$task")"
    [ -f "$profile_file" ] || { log "FATAL: $profile_file missing — generate profiles first"; exit 1; }
    expectation="$(python3 "$SCRIPTS/pbench_profile.py" expect --task "$task" --profile "$profile_file" \
        -- "${HARNESS_ARGS[@]}")" || { log "FATAL: $(basename "$profile_file") does not hold the requested settings — nothing launched"; exit 1; }
    eval "$expectation"
    EXPECTED_HARNESS[$task]="$expected_harness"
    EXPECTED_VERSION[$task]="$expected_version"
    EXPECTED_MODEL[$task]="$expected_model"
    EXPECTED_WORKERS[$task]="${expected_workers:-$WORKERS}"
done

fail=0
# Check every selected profile before starting task stacks; image probes use containers.
refuse_double_launch || fail=1
for task in $TASKS; do
    p="$(task_profile "$task")"

    # The run's length, as the runner will read it (pbench_run.sh): refused here rather than once a stack is up.
    problem="$(pbench_run_seconds "$(task_hours "$task")" 2>&1 >/dev/null)" || { log "FATAL: [$p] $problem"; fail=1; }

    o="$(pv "$p" PBENCH_ORCHESTRATOR)"
    [ "${o:-compose}" = "compose" ] || { log "FATAL: .env.$p supports single-node Compose only"; fail=1; }
    [ "${PBENCH_ORCHESTRATOR:-compose}" = "compose" ] || { log "FATAL: PBENCH_ORCHESTRATOR supports single-node Compose only"; fail=1; }

    k="$(pv "$p" AGENT_HARNESS)"
    expected_harness="${EXPECTED_HARNESS[$task]}"
    expected_version="${EXPECTED_VERSION[$task]}"
    expected_model="${EXPECTED_MODEL[$task]}"
    expected_workers="${EXPECTED_WORKERS[$task]}"
    case "$k" in
        pi) prefix=PI ;;
        copilot) prefix=COPILOT ;;
        codex) prefix=CODEX ;;
        claude) prefix=CLAUDE ;;
        *) log "FATAL: .env.$p AGENT_HARNESS=$k must be pi, copilot, codex or claude"; fail=1; continue ;;
    esac
    if [ "$k" != "$expected_harness" ]; then
        log "FATAL: .env.$p selects $k, but launch requested $expected_harness; regenerate profiles with --agent-harness $expected_harness"
        fail=1
        continue
    fi
    v="$(pv "$p" HARNESS_VERSION)"
    if [ "$v" != "$expected_version" ]; then
        log "FATAL: .env.$p selects $k $v, but launch requested $expected_version; regenerate profiles with --harness-version $expected_version"
        fail=1
        continue
    fi
    img="$(pv "$p" AGENT_IMAGE)"
    [ -n "$img" ] || { log "FATAL: .env.$p AGENT_IMAGE missing"; fail=1; continue; }
    sudo docker image inspect "$img" >/dev/null 2>&1 || { log "FATAL: image missing: $img"; fail=1; }
    runtime_env=()
    for key in AGENT_HARNESS HARNESS_VERSION LLM_MODEL REASONING_EFFORT PROMPT_TOKENS OUTPUT_TOKENS TOOL_OUTPUT_BYTES COMPACT_FRACTION; do
        runtime_env+=(-e "$key=$(pv "$p" "$key")")
    done
    if ! runtime=$(sudo docker run --rm --network none "${runtime_env[@]}" --entrypoint python3 "$img" \
            /opt/agensh/check_harness.py "$k" "$v") \
        || ! python3 -c 'import json,sys;sys.path.insert(0,"core/agent");from harness_config import PROFILE;assert json.loads(sys.argv[1]).get("limits_profile")==PROFILE' "$runtime"; then
        log "FATAL: $img needs a rebuild for the selected $k harness/resource policy"; fail=1
    fi
    m="$(pv "$p" ANTHROPIC_MODEL)"
    [ "$m" = "$expected_model" ] || { log "FATAL: .env.$p ANTHROPIC_MODEL=$m expected $expected_model"; fail=1; }
    w="$(pv "$p" "${prefix}_PROVIDER_WIRE_API")"
    expected_wire=responses
    [ "$k" = claude ] && expected_wire=messages
    [ "$w" = "$expected_wire" ] || { log "FATAL: .env.$p ${prefix}_PROVIDER_WIRE_API='$w' expected $expected_wire"; fail=1; }

    gw="$(pv "$p" PBENCH_WORKERS_PER_TEAM)"
    [ "$gw" = "$expected_workers" ] || { log "FATAL: .env.$p PBENCH_WORKERS_PER_TEAM=$gw expected $expected_workers"; fail=1; }
    # The run's skills: the profile's, which a launch may name to be sure of them. They must compile, their
    # texts for the workers must render (the role with every part it names, and the kickoff) as the run
    # renders them, and the wake ramp must be one, before any stack starts.
    gs="$(pv "$p" PBENCH_SKILLS)"
    ! caller_set SKILLS || [ "$gs" = "$SKILLS" ] || { log "FATAL: .env.$p PBENCH_SKILLS='$gs' expected '$SKILLS'"; fail=1; }
    # So are the parameters, the skills turned off and the skill config: a launch that names them runs them.
    for name in SKILL_PARAMS SKILL_DISABLE; do
        ! caller_set "$name" || [ "$(pv "$p" "$name")" = "${!name}" ] \
            || { log "FATAL: .env.$p $name='$(pv "$p" "$name")' expected '${!name}'; generate the profile again"; fail=1; }
    done
    if [ -n "${SKILL_CONFIG:-}" ]; then
        named="$(cd "$ROOT" && realpath -m -- "$SKILL_CONFIG")"
        recorded="$(pv "$p" SKILL_CONFIG)"
        recorded="$(cd "$ROOT" && realpath -m -- "${recorded:-$PBENCH_SKILL_PACK}")"
        [ "$named" = "$recorded" ] \
            || { log "FATAL: .env.$p SKILL_CONFIG is $recorded, the launch names $named; generate the profile again"; fail=1; }
    fi
    if skills="$(python3 "$SCRIPTS/pbench_skills.py" --profile "$p" --check 2>&1)"; then
        log "skills OK [$p]: ${skills:-none}"
    else
        log "FATAL: .env.$p skills: $skills"; fail=1
    fi
    sn="$(pv "$p" PBENCH_SUBNET_DEFAULT)"
    python3 -c "
import ipaddress,sys
n=ipaddress.ip_network('$sn'); need=2*int('${gw:-0}' or 0)+14
sys.exit(0 if n.num_addresses-2 >= need else 1)
" 2>/dev/null || { log "FATAL: .env.$p PBENCH_SUBNET_DEFAULT=$sn too small for $gw workers"; fail=1; }

    cleanroom_tag="$(pbench_cleanroom_tag "$ROOT/.env.$p")" || { fail=1; continue; }
    ci="${PROGRAMBENCH_DOCKER_ORG:-programbench}/${task/__/_1776_}:$cleanroom_tag"
    sudo docker image inspect "$ci" >/dev/null 2>&1 || { log "FATAL: cleanroom missing: $ci"; fail=1; }

    dd="$(pv "$p" DATA_ROOT)"; dd="${dd:-$ROOT/.claude-team-data}"
    # A relative data root is relative to core/docker, Compose's project directory.
    case "$dd" in /*) ;; *) dd="$ROOT/core/docker/$dd" ;; esac
    dd="$dd/$p"
    if [ -d "$dd" ] && [ -n "$(sudo ls -A "$dd" 2>/dev/null)" ]; then
        log "FATAL: $dd is not empty — once its trajectory is exported, run make -C tasks/programbench/scripts clean PROFILE=$p"; fail=1
    fi
    left="$(unfinished_runs "$ROOT/out/$p" | tr '\n' ' ')"
    [ -z "$left" ] || { log "FATAL: out/$p holds unfinished run(s): $left— evaluate (PHASE=eval pbench_chain.sh) or move them away first"; fail=1; }
    [ ! -e "$TRAJ_ROOT/$task.$SUFFIX" ] || { log "FATAL: $TRAJ_ROOT/$task.$SUFFIX exists — run $SUFFIX already has a trajectory of $task; launch with another RUN_ID"; fail=1; }
done

stale_img() {
    # stale_img IMAGE LABEL DIR ENTRY...: the image is current when it was built from DIR's sources as they are
    # now, which its Dockerfile records (pbench_image_current). A rebuild from Docker's cache keeps the image's
    # old creation time, and a fresh checkout dates every file to the checkout, so time says nothing. An image
    # built before images recorded their sources is judged by time.
    local img="$1" label="$2" dir="$3"; shift 3
    sudo docker image inspect "$img" >/dev/null 2>&1 || { log "FATAL: image missing: $img"; return 1; }
    local changed status=0
    changed="$(pbench_image_current "$img" "$dir" "$@")" || status=$?
    case "$status" in
        0) log "image OK: $img was built from $label as it is now"; return 0 ;;
        1) log "FATAL: $img was built from other sources than $label has now ($(echo $changed)) — rebuild it"
           return 1 ;;
    esac
    local built newest
    built=$(sudo docker image inspect "$img" --format '{{.Created}}')
    built=$(date -d "$built" +%s 2>/dev/null) || return 0
    # shellcheck disable=SC2068  # the entries are patterns, matched in DIR
    newest=$(cd "$dir" && find $@ \( -name node_modules -o -name __pycache__ \) -prune -o -type f -printf '%T@\n' 2>/dev/null \
             | cut -d. -f1 | sort -rn | head -1)
    [ -n "$newest" ] || return 0
    if [ "$newest" -gt "$built" ]; then
        log "FATAL: $img built $(date -d @"$built" -u +%m-%d\ %H:%M) but $label changed $(date -d @"$newest" -u +%m-%d\ %H:%M) — rebuild it"
        return 1
    fi
    log "image OK: $img is newer than $label"
}
BS="$ROOT/core/board-service"; MR="$ROOT/core/mini-router"
for task in $TASKS; do
    p="$(task_profile "$task")"
    board_img="$(pv "$p" BOARD_IMAGE)"
    router_img="$(pv "$p" MINI_ROUTER_IMAGE)"
    # The sources each Dockerfile records (and copies): keep the two lists alike.
    stale_img "${board_img:-agensh-board:local}" core/board-service/ "$BS" Dockerfile requirements.txt '*.py' || fail=1
    stale_img "${router_img:-agensh-mini-router:local}" core/mini-router/ "$MR" \
        Dockerfile package.json package-lock.json tsconfig.json src || fail=1
done

sm="$(systemctl show pbench.slice -p MemoryMax --value 2>/dev/null)"
case "$sm" in
    ''|infinity)
        if [ "${PBENCH_SKIP_HOST_GUARDS:-0}" = "1" ]; then
            log "WARN: pbench.slice has no MemoryMax — skipped by PBENCH_SKIP_HOST_GUARDS=1"
        else
            log "FATAL: pbench.slice has no MemoryMax"; fail=1
        fi ;;
    *) log "pbench.slice MemoryMax=$sm ($(( sm / 1073741824 )) GiB)" ;;
esac

min_tasks_max="$(awk -F= '/^TasksMax=/{print $2; exit}' "$ROOT/tasks/programbench/docker/pbench.slice" 2>/dev/null || true)"
min_tasks_max="${min_tasks_max:-120000}"
st="$(systemctl show pbench.slice -p TasksMax --value 2>/dev/null)"
if [ "$st" = "infinity" ]; then
    log "pbench.slice TasksMax=infinity"
elif [ -n "$st" ] && [ "$st" -ge "$min_tasks_max" ] 2>/dev/null; then
    log "pbench.slice TasksMax=$st (>= $min_tasks_max)"
else
    if [ "${PBENCH_SKIP_HOST_GUARDS:-0}" = "1" ]; then
        log "WARN: pbench.slice TasksMax=${st:-unset} (< $min_tasks_max) — skipped by PBENCH_SKIP_HOST_GUARDS=1"
    else
        log "FATAL: pbench.slice TasksMax=${st:-unset} (< $min_tasks_max; reinstall tasks/programbench/docker/pbench.slice)"; fail=1
    fi
fi

guard_script="$(systemctl show -p ExecStart --value pbench-reboot-guard.service 2>/dev/null | grep -oE 'path=[^ ;]+' | head -1 | cut -d= -f2)"
if [ "$(systemctl is-enabled pbench-reboot-guard.service 2>/dev/null)" = "enabled" ] && [ -x "$guard_script" ]; then
    if grep -q 'agensh' "$guard_script" 2>/dev/null; then
        log "reboot guard enabled — a maintenance reboot will stop stacks cleanly"
    else
        # A guard installed from a revision before the agensh names looks for omcgitea-* stacks only.
        log "WARN: the reboot guard ($guard_script) predates the agensh names and will not stop this stack after a reboot; install it from this checkout (REPRODUCE.md, section 2)"
    fi
elif [ "$(systemctl is-enabled pbench-reboot-guard.service 2>/dev/null)" = "enabled" ]; then
    # Catch a stale systemd unit whose ExecStart script no longer exists.
    if [ "${PBENCH_SKIP_HOST_GUARDS:-0}" = "1" ]; then
        log "WARN: pbench-reboot-guard.service runs a missing script (${guard_script:-unknown}) — skipped by PBENCH_SKIP_HOST_GUARDS=1 (a maintenance reboot will kill stacks mid-run)"
    else
        log "FATAL: pbench-reboot-guard.service runs a missing script (${guard_script:-unknown}); reinstall it from tasks/programbench/docker/pbench_reboot_guard.service"; fail=1
    fi
else
    if [ "${PBENCH_SKIP_HOST_GUARDS:-0}" = "1" ]; then
        log "WARN: pbench-reboot-guard.service not enabled — skipped by PBENCH_SKIP_HOST_GUARDS=1 (a maintenance reboot will kill stacks mid-run)"
    else
        log "FATAL: pbench-reboot-guard.service not enabled (see tasks/programbench/docker/pbench_reboot_guard.service)"; fail=1
    fi
fi

# Every container on a stack's bridge is an entry of the host's neighbour table: past about 250 workers the
# default table (gc_thresh3 1024) overflows, and connections time out at random (REPRODUCE.md, "Concurrent runs &
# large teams").
most=0
for task in $TASKS; do
    [ "${EXPECTED_WORKERS[$task]:-0}" -le "$most" ] 2>/dev/null || most="${EXPECTED_WORKERS[$task]}"
done
neighbours="$(cat /proc/sys/net/ipv4/neigh/default/gc_thresh3 2>/dev/null || echo 0)"
if [ "$most" -ge 250 ] && [ "$neighbours" -lt 8192 ] 2>/dev/null; then
    log "WARN: $most workers in one stack, and the host's neighbour table holds $neighbours entries (net.ipv4.neigh.default.gc_thresh3); raise it first (REPRODUCE.md, Concurrent runs & large teams)"
fi

# Send the gateway the request each profile's harness will send through the egress proxy: the same
# path, API family, model name, reasoning effort and credential header, with tool declarations.
probed=""
# shellcheck disable=SC2154
for task in $TASKS; do
    p="$(task_profile "$task")"
    U="$(pv "$p" PBENCH_LLM_UPSTREAM)"
    K="$(pv "$p" UPSTREAM_AUTH_TOKEN)"
    request="$(python3 "$SCRIPTS/pbench_profile.py" probe --profile "$ROOT/.env.$p")" \
        || { log "FATAL: cannot derive the model request of .env.$p"; fail=1; continue; }
    eval "$request"
    url="${U%/}$probe_path"
    case "$probed" in *"|$url $probe_model $probe_effort|"*) continue;; esac
    probed="$probed|$url $probe_model $probe_effort|"
    probe_headers=(-H 'content-type: application/json')
    [ "$probe_wire" != messages ] || probe_headers+=(-H 'anthropic-version: 2023-06-01')
    code=$(upstream_auth_header "$(pv "$p" UPSTREAM_AUTH_STYLE)" "$K" \
        | curl -sS -o /dev/null -w '%{http_code}' --max-time 90 \
        -H @- "${probe_headers[@]}" \
        -X POST "$url" \
        -d "$probe_body" 2>/dev/null)
    [ "$code" = "200" ] && log "upstream OK [$p] ${url#*://} $probe_model effort=$probe_effort -> HTTP 200" \
                        || { log "FATAL: upstream [$p] ${url#*://} $probe_model effort=$probe_effort -> HTTP $code"; fail=1; }
done

first_p="$(task_profile "${TASKS%% *}")"
# The benchmark brief is a file the stack mounts into every worker.
PSRC="$ROOT/tasks/programbench/prompts/benchmark_brief.txt"
want=$(wc -c < "$PSRC" 2>/dev/null)
img="$(pv "$first_p" AGENT_IMAGE 2>/dev/null)"
got=$(sudo docker run --rm --network none -v "$PSRC:/opt/agensh/prompts/benchmark_brief.md:ro" \
      --entrypoint sh "$img" -c \
      "wc -c < /opt/agensh/prompts/benchmark_brief.md" 2>/dev/null | tr -d ' ')
if [ -n "$want" ] && [ "$got" = "$want" ]; then
    log "prompt OK: tasks/programbench/prompts/benchmark_brief.txt = $want bytes (host file reaches the container)"
else
    log "FATAL: tasks/programbench/prompts/benchmark_brief.txt reads '$got' bytes in-container, host has $want -- the mount is not effective"
    fail=1
fi

for task in $TASKS; do
    p="$(task_profile "$task")"; ef="$ROOT/.env.$p"
    # Render the stack as Make will for the run, then verify what it holds for each worker.
    render_err="$(mktemp)"
    if ! rendered=$(pmake compose-config PROFILE="$p" 2>"$render_err"); then
        log "FATAL: $p compose config FAILED to render -- tasks would exit in 60s scoring 0.00%"
        [ -s "$render_err" ] && sed 's/^/  /' "$render_err" >&2
        rm -f "$render_err"
        fail=1; continue
    fi
    rm -f "$render_err"
    na=$(grep -cE '^  agent-worker[0-9]+:' <<<"$rendered")
    nl=$(grep -oE 'AGENTS: .*' <<<"$rendered" | head -1 | tr ',' '\n' | grep -cE -- '-worker[0-9]+')
    # Workers run this checkout's entrypoint and read what the skills share (their role among it),
    # whatever their image baked; so does the identity service, which wakes a replacement with the kickoff.
    ne=$(grep -cE 'target: /opt/agensh/entrypoint.sh$' <<<"$rendered")
    ns=$(grep -cE 'target: /opt/skills$' <<<"$rendered")
    expected_workers="${EXPECTED_WORKERS[$task]}"
    if [ "$na" = "$expected_workers" ] && [ "$nl" = "$expected_workers" ] && [ "$ne" = "$expected_workers" ] \
            && [ "$ns" = "$((expected_workers + 1))" ]; then
        log "compose OK: $p renders $na workers and a $nl-name worker list, each with this checkout's entrypoint and /opt/skills"
    else
        log "FATAL: $p renders $na agent services / $nl AGENTS names / $ne entrypoint and $ns /opt/skills mounts, expected $expected_workers each (and the identity service's /opt/skills)"
        fail=1
    fi
    # Compose reads the profile only (core/scripts/compose.py), so a variable exported for the launch
    # does not reach the stack.
    while IFS= read -r name; do
        [ -z "$name" ] || log "WARN: $name is set in the environment, but the stack takes it from .env.$p, which has another value or none"
    done < <(python3 "$SCRIPTS/pbench_profile.py" shadowed --profile "$ef" --stack "$(pmake compose-file PROFILE="$p")" 2>/dev/null)
done

[ "$fail" = "0" ] || { log "preflight FAILED — nothing launched"; exit 1; }
log "preflight OK: $n_tasks profiles, $REQUESTED_AGENT_HARNESS, host guards and configured model API probe"
if [ "${PREFLIGHT_ONLY:-0}" = "1" ]; then
    log "PREFLIGHT_ONLY=1 -- not launching"
    exit 0
fi

eta_s=0
for task in $TASKS; do
    eta_s=$(( eta_s + $(pbench_run_seconds "$(task_hours "$task")") ))
done
eta_h="$(python3 -c 'import sys; print(f"{int(sys.argv[1]) / 3600:.3g}")' "$eta_s")"
if caller_set HOURS; then
    log "=== launching $n_tasks tasks x ${HOURS}h from the environment (~${eta_h}h), run $SUFFIX ==="
else
    log "=== launching $n_tasks tasks for their profiles' hours (~${eta_h}h), run $SUFFIX ==="
fi
if run_chain; then
    log "=== single-node launch $SUFFIX complete ==="
else
    log "=== single-node launch $SUFFIX finished with errors ==="
    exit 1
fi
