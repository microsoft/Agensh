#!/bin/bash
# Prepare team or standalone workers, then let the root bridge own supervision.
set -euo pipefail

worker_mode="${1:-team}"
case "$worker_mode" in
    team|standalone) ;;
    *) echo '[entrypoint] usage: entrypoint.sh [team|standalone]' >&2; exit 2 ;;
esac

TMPL_DIR=/opt/agensh
CONFIG_DIR="$TMPL_DIR/config"
# Root's own commands come from the system's directories. A task image's PATH may put first directories its
# worker can write (DeepSWE gives /root/.local, /root/.cargo and the like to the worker; a repository's
# node_modules/.bin is the worker's): a command put there would run as root. The harness gets the image's
# PATH back from the bridge (ACP_CHILD_PATH).
export ACP_CHILD_PATH="${ACP_CHILD_PATH:-$PATH}"
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# This script runs as root in the worker's directory and, later, with the worker's HOME: Python gets
# -s (no user site-packages) for scripts and -I (no current directory either) for inline code, so that
# nothing the worker can write is ever imported by root.
harness_env=$(python3 -s "$TMPL_DIR/harness_config.py" shell) || exit $?
eval "$harness_env"
export ANTHROPIC_MODEL="$LLM_MODEL"
: "${ANTHROPIC_BASE_URL:?ANTHROPIC_BASE_URL required}"
: "${ANTHROPIC_API_KEY:=local-proxy-no-auth}"

python3 -s "$TMPL_DIR/check_harness.py" "$AGENT_HARNESS" >/dev/null
config_args=()
if [ "$worker_mode" = team ]; then
    : "${AGENT_NAME:?AGENT_NAME required}"
    : "${GITEA_HOST:=http://gitea:3000}"
    : "${GITEA_TOKEN_FILE:=/run/agensh/agent.token}"
    [ -r "$GITEA_TOKEN_FILE" ] || {
        echo "[entrypoint] FATAL: GITEA_TOKEN_FILE=$GITEA_TOKEN_FILE not readable" >&2
        exit 1
    }
    GITEA_TOKEN=$(cat "$GITEA_TOKEN_FILE")
    export GITEA_TOKEN GITEA_HOST AGENT_NAME
    export AGENT_NODE="${AGENT_NODE:-/usr/local/bin/node}"
    export ACP_CHILD_UID=10000 ACP_CHILD_GID=10000
    MATTERMOST_TOKEN=""
    if [ -n "${MATTERMOST_HOST:-}" ]; then
        MATTERMOST_TOKEN_FILE="${MATTERMOST_TOKEN_FILE:-/run/agensh/tokens/agent-${AGENT_NAME}-mm.token}"
        if [ -r "$MATTERMOST_TOKEN_FILE" ]; then
            MATTERMOST_TOKEN=$(cat "$MATTERMOST_TOKEN_FILE")
        else
            echo "[entrypoint] WARN: MATTERMOST_TOKEN_FILE=$MATTERMOST_TOKEN_FILE not readable; mm mcp will be unauthenticated" >&2
        fi
    fi
    export MATTERMOST_TOKEN MATTERMOST_HOST ANTHROPIC_BASE_URL ANTHROPIC_API_KEY

    AGENT_HOME="${AGENT_HOME:-/opt/data}"
    export AGENT_HOME
    # After a restart these directories hold what the worker left there. Root neither writes
    # nor changes ownership through a link among it.
    for directory in "$AGENT_HOME/home" "$AGENT_HOME/home/group-messages" /work /var/run/acp; do
        [ ! -L "$directory" ] || { echo "[entrypoint] FATAL: $directory is a symbolic link" >&2; exit 1; }
        mkdir -p "$directory"
    done
    GITEA_HOST_NOPROTO=${GITEA_HOST#http://}
    GITEA_HOST_NOPROTO=${GITEA_HOST_NOPROTO#https://}
    cred="$AGENT_HOME/home/.git-credentials"
    git_cfg="$AGENT_HOME/home/.gitconfig"
    rm -rf -- "$cred" "$git_cfg" /work/AGENTS.md /work/CLAUDE.md /work/.mcp.json /work/.mcp.json.tmp
    # The scheme of GITEA_HOST, as a refreshed generation's (worker_session.py) has.
    gitea_scheme=http
    case "$GITEA_HOST" in https://*) gitea_scheme=https ;; esac
    echo "${gitea_scheme}://${AGENT_NAME}:${GITEA_TOKEN}@${GITEA_HOST_NOPROTO}" > "$cred"
    cat > "$git_cfg" <<EOF
[credential]
    helper = store
[user]
    name = ${AGENT_NAME}
    email = ${AGENT_NAME}@agensh.local
[init]
    defaultBranch = main
[safe]
    directory = *
EOF
    chmod 600 "$cred" "$git_cfg"

    # The worker's role is the worker skill's (skills/library/worker.py): the run's skills write it, with
    # the task's own parts in it, where the skills share their files before the workers start. The
    # stack mounts the benchmark brief here (core/tools/gen_compose_prod.py); a skills config may
    # export an override of it.
    role_prompt="${ROLE_PROMPT_FILE:-/opt/skills/prompts/agents.md}"
    brief_file="${BENCHMARK_BRIEF_FILE:-$TMPL_DIR/prompts/benchmark_brief.md}"
    [ ! -f /opt/skills/prompts/benchmark_brief.txt ] || brief_file=/opt/skills/prompts/benchmark_brief.txt
    for prompt_file in "$role_prompt" "$brief_file"; do
        [ -r "$prompt_file" ] || { echo "[entrypoint] FATAL: prompt $prompt_file is missing" >&2; exit 1; }
    done
    # A part of the task's (or one named the old way, ${ROLE_<NAME>}) left in it: the run's skills check for
    # that, so this is a role written some other way.
    missing="$(grep -oE '\$\{(WORKER|ROLE)_[A-Z0-9_]*\}' "$role_prompt" | sort -u | tr '\n' ' ' || true)"
    [ -z "$missing" ] || { echo "[entrypoint] FATAL: the role still has $missing: the run's skills left the task's part out" >&2; exit 1; }
    BENCHMARK_BRIEF="$(cat "$brief_file")"
    export BENCHMARK_BRIEF TEAM_WORKERS="${TEAM_WORKERS:-}"
    # What the run's harness skills tell the workers about themselves (skills/README.md): the
    # runner writes their briefs, before the workers start, where the skills share their files.
    # Without any, the role says nothing.
    SKILL_BRIEFS=''
    skill_briefs="${SKILL_BRIEFS_FILE:-/opt/skills/briefs.md}"
    [ ! -f "$skill_briefs" ] || SKILL_BRIEFS="$(cat "$skill_briefs")"
    export SKILL_BRIEFS
    # ${SKILL_BRIEFS} goes in first (so briefs may reference standard variables), then the
    # worker/team variables, the MCP tool prefixes and the benchmark brief in one pass: the brief goes
    # in last, so task text is never read as a template.
    envsubst '${SKILL_BRIEFS}' < "$role_prompt" \
        | envsubst '${AGENT_NAME} ${TEAM_WORKERS} ${GITEA_ORG} ${TASK_CHANNEL_NAME} ${MCP_BOARD} ${MCP_GITEA} ${MCP_MATTERMOST} ${BENCHMARK_BRIEF}' \
        > /work/AGENTS.md
    # Claude Code reads CLAUDE.md; the others read AGENTS.md. Copilot would read both, and be given the role twice.
    [ "$AGENT_HARNESS" != claude ] || cp /work/AGENTS.md /work/CLAUDE.md
    export MCP_TOOL_TIMEOUT_MS=180000
    envsubst < "$CONFIG_DIR/mcp.json.tmpl" > /work/.mcp.json
    filter='.mcpServers |= with_entries(.value.timeout |= tonumber)'
    [ -z "${BOARD_SERVICE_URL:-}" ] && filter="$filter | del(.mcpServers.board)"
    jq "$filter" /work/.mcp.json > /work/.mcp.json.tmp
    mv /work/.mcp.json.tmp /work/.mcp.json
    chmod 644 /work/AGENTS.md /work/.mcp.json
    [ ! -f /work/CLAUDE.md ] || chmod 644 /work/CLAUDE.md
    if [ "$(id -u)" = 0 ]; then
        chown -hR 10000:10000 "$AGENT_HOME" /var/run/acp
        chown -hR 10000:10000 /work || true
    fi
    export HOME="$AGENT_HOME/home"
    ACP_SOCK=/var/run/acp/agent.sock
    config_args=(--mcp-config /work/.mcp.json)
    cd /work
else
    ACP_SOCK=/opt/data/acp.sock
    # A skill's own agent gets the worker's identity from the skill host; one started by hand gets the same.
    export ACP_CHILD_UID="${ACP_CHILD_UID:-10000}" ACP_CHILD_GID="${ACP_CHILD_GID:-10000}"
fi

case "$AGENT_HARNESS" in
    copilot)
        source "$TMPL_DIR/copilot/config.sh"
        configure_copilot "$worker_mode"
        harness_command=("${COPILOT_BIN:-/usr/local/bin/copilot-wrapped}" "${COPILOT_ARGS[@]}")
        ;;
    pi|codex|claude)
        if [ "$AGENT_HARNESS" = codex ]; then
            export CODEX_HOME="$HOME/.codex" CODEX_PROVIDER_API_KEY="$ANTHROPIC_API_KEY"
        fi
        [ "$AGENT_HARNESS" != pi ] || export PI_PROVIDER_API_KEY="${PI_PROVIDER_API_KEY:-$ANTHROPIC_API_KEY}"
        if [ "$worker_mode" = team ] && [ "$AGENT_HARNESS" != claude ]; then
            config_args+=(--deny-tools "$CONFIG_DIR/mcp_deny_tools.json")
        fi
        harness_setup=(python3 -s "$TMPL_DIR/$AGENT_HARNESS/config.py" "${config_args[@]}")
        "${harness_setup[@]}"
        # Session refresh clears HOME, so the bridge reruns this after installing each identity.
        ACP_HARNESS_SETUP=$(python3 -I -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "${harness_setup[@]}")
        export ACP_HARNESS_SETUP
        [ "$AGENT_HARNESS" = claude ] || unset ANTHROPIC_API_KEY
        harness_command=(python3 "$TMPL_DIR/$AGENT_HARNESS/acp.py")
        ;;
esac
unset COPILOT_GITHUB_TOKEN GH_TOKEN GITHUB_TOKEN GITHUB_COPILOT_API_TOKEN CLAUDE_CODE_OAUTH_TOKEN
# The bridge handles SIGTERM, native cancellation and the final HOME/work archive.
exec python3 -s "$TMPL_DIR/acp_bridge.py" "$ACP_SOCK" "${ACP_CHILD_UID:?}" "${ACP_CHILD_GID:?}" -- "${harness_command[@]}"
