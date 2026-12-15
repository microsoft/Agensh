#!/bin/bash
# Shared Copilot provider and permissions setup for team and standalone workers.

sqlite_lockable() {
    # Probe the mounted session store before Copilot creates its SQLite database.
    local d="$1" p
    p="$d/.sqlite-probe.$$"
    mkdir -p "$d" 2>/dev/null || return 1
    python3 -I - "$p" <<'PY' >/dev/null 2>&1
import os, sqlite3, sys
p = sys.argv[1]
def clear():
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            os.remove(p + suffix)
        except OSError:
            pass
# The store is the worker's: a link left under the probe's name is removed, not opened.
clear()
try:
    c = sqlite3.connect(p, timeout=2)
    c.execute("create table t(x)")
    c.execute("insert into t values(1)")
    c.commit()
    c.close()
finally:
    clear()
PY
}

configure_copilot() {
    local mode="$1" deny_tool model_tool count=0
    export COPILOT_HOME="$HOME/.copilot"
    # A restarted worker may have left a link here; root does not follow it.
    [ ! -L "$COPILOT_HOME" ] || { echo "[entrypoint] FATAL: $COPILOT_HOME is a symbolic link" >&2; exit 1; }
    mkdir -p "$COPILOT_HOME"
    if [ "$(id -u)" = 0 ]; then
        chown -h 10000:10000 "$HOME" "$COPILOT_HOME" 2>/dev/null || true
    fi
    if [ "$mode" = team ] && ! sqlite_lockable "$COPILOT_HOME"; then
        echo "[entrypoint] FATAL: $COPILOT_HOME does not support Copilot SQLite locking" >&2
        exit 1
    fi
    export COPILOT_PROVIDER_TYPE="${COPILOT_PROVIDER_TYPE:-openai}"
    export COPILOT_OFFLINE=true COPILOT_AUTO_UPDATE=false COPILOT_ENABLE_ALT_PROVIDERS=true
    export COPILOT_PROVIDER_BASE_URL="$ANTHROPIC_BASE_URL" COPILOT_PROVIDER_API_KEY="$ANTHROPIC_API_KEY"
    case "$COPILOT_PROVIDER_TYPE" in
        openai)
            export OPENAI_API_KEY="$ANTHROPIC_API_KEY" COPILOT_PROVIDER_WIRE_API=responses
            unset ANTHROPIC_API_KEY
            ;;
        anthropic)
            # The Messages API; the egress proxy serves both.
            unset OPENAI_API_KEY COPILOT_PROVIDER_WIRE_API
            ;;
        *) echo '[entrypoint] FATAL: COPILOT_PROVIDER_TYPE must be openai or anthropic' >&2; exit 1 ;;
    esac
    # The model's name at the provider, when it differs from the name Copilot is given.
    if [ -n "${COPILOT_PROVIDER_WIRE_MODEL:-}" ]; then
        export COPILOT_PROVIDER_WIRE_MODEL
    else
        unset COPILOT_PROVIDER_WIRE_MODEL
    fi
    export COPILOT_MODEL="$LLM_MODEL"
    export COPILOT_AGENT_REASONING_EFFORT="$REASONING_EFFORT"
    export COPILOT_PROVIDER_MAX_PROMPT_TOKENS="$PROMPT_TOKENS"
    export COPILOT_LARGE_OUTPUT_THRESHOLD_BYTES="$TOOL_OUTPUT_BYTES"
    if [ -n "$COMPACT_FRACTION" ]; then
        export COPILOT_BACKGROUND_COMPACTION_THRESHOLD="$COMPACT_FRACTION"
    else
        unset COPILOT_BACKGROUND_COMPACTION_THRESHOLD
    fi
    unset COPILOT_GITHUB_TOKEN GH_TOKEN GITHUB_TOKEN GITHUB_COPILOT_API_TOKEN
    # Releases name the effort flag differently, and older ones lack --no-remote.
    effort_flag="${COPILOT_EFFORT_FLAG:---effort}"
    case "$effort_flag" in
        --effort|--reasoning-effort) ;;
        *) echo '[entrypoint] FATAL: COPILOT_EFFORT_FLAG must be --effort or --reasoning-effort' >&2; exit 1 ;;
    esac
    COPILOT_ARGS=(
        --excluded-tools=task --excluded-tools=list_agents --excluded-tools=read_agent
        --excluded-tools=session_store_sql --acp --stdio --no-auto-login
        --no-auto-update --disable-builtin-mcps --no-ask-user
        "$effort_flag" "$REASONING_EFFORT"
    )
    [ "${COPILOT_NO_REMOTE_FLAG_ENABLED:-true}" != true ] || COPILOT_ARGS+=(--no-remote)
    [ "${AGENT_DISABLE_WEB_SEARCH:-false}" != true ] || COPILOT_ARGS+=(--deny-tool=web_fetch --deny-tool=web_search)
    [ "${AGENT_EXPLICIT_MODEL:-false}" != true ] || COPILOT_ARGS+=(--model "$COPILOT_MODEL")
    if [ "$mode" = team ]; then
        # A session that starts outside /work, such as in a task repository, reads the
        # role prompt from here; the bridge installs it for each worker account.
        if [ "${AGENT_WORKSPACE:-/work}" != /work ]; then
            export COPILOT_CUSTOM_INSTRUCTIONS_DIRS="${COPILOT_CUSTOM_INSTRUCTIONS_DIRS:-/opt/agensh-instructions}"
        fi
        COPILOT_ARGS+=(--additional-mcp-config=@/work/.mcp.json)
        while IFS= read -r deny_tool; do
            COPILOT_ARGS+=("--deny-tool=$deny_tool")
            model_tool="${deny_tool/(/-}"
            COPILOT_ARGS+=("--excluded-tools=${model_tool%)}")
            count=$((count + 1))
        done < <(jq -r '.[]' "$CONFIG_DIR/mcp_deny_tools.json")
        [ "$count" -gt 0 ] || { echo '[entrypoint] FATAL: no Copilot MCP exclusions configured' >&2; exit 1; }
    fi
}
