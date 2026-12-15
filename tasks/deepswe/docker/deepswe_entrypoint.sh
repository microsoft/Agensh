#!/usr/bin/env bash
set -euo pipefail
: "${DEEPSWE_MODE:?}"
: "${DEEPSWE_BASE_COMMIT:?}"
: "${AGENT_HOME:=/opt/data}"
case "$DEEPSWE_MODE" in
    team|standalone) ;;
    *) echo 'Expected DEEPSWE_MODE=team|standalone' >&2; exit 1 ;;
esac
# Root's commands come from the system's directories, not from the toolchain directories the worker owns
# (below) that the task image puts first on PATH; the harness gets the image's PATH back (core entrypoint).
ROOT_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export ACP_CHILD_PATH="${ACP_CHILD_PATH:-$PATH}" PATH="$ROOT_PATH"

# After a restart these directories hold what the worker left there: root neither writes nor
# changes ownership through a link among them.
for directory in "$AGENT_HOME/home" "$AGENT_HOME/home/group-messages" "$AGENT_HOME/home/.copilot" \
        "$AGENT_HOME/home/.copilot/session-state"; do
    [ ! -L "$directory" ] || { echo "DeepSWE: $directory is a symbolic link" >&2; exit 1; }
done
mkdir -p "$AGENT_HOME/home/group-messages"
export HOME="$AGENT_HOME/home" COPILOT_HOME="$AGENT_HOME/home/.copilot"
mkdir -p "$COPILOT_HOME/session-state"
for name in .cache .cargo .rustup .npm .local go .bun .pnpm-store; do
    if [ -d "/root/$name" ] && [ ! -e "$HOME/$name" ] && [ ! -L "$HOME/$name" ]; then
        ln -s "/root/$name" "$HOME/$name"
    fi
done
chown -hR 10000:10000 "$AGENT_HOME/home"

# Root's Git reads root's configuration, not the worker's (HOME is the worker's by now).
g() { HOME=/root XDG_CONFIG_HOME=/root/.config git -c safe.directory=/app -C /app "$@"; }

# Git setup runs as root. Return its writes to the worker so agents can fetch,
# commit and work in /app instead of cloning elsewhere without untracked files.
own_git_writes() {
    g diff --name-only -z "$1" HEAD |
        while IFS= read -r -d '' path; do
            while [ "$path" != . ]; do
                if [ -e "/app/$path" ] || [ -L "/app/$path" ]; then chown -h 10000:10000 "/app/$path"; fi
                path="$(dirname -- "$path")"
            done
        done
    chown -R 10000:10000 /app/.git
}

if [ "$DEEPSWE_MODE" = team ]; then
    export GIT_ASKPASS=/opt/agensh/askpass.sh GIT_TERMINAL_PROMPT=0
fi

# The image's /app is checked against the locked base commit and prepared once. A container that
# restarts keeps the worker's checkout: by then its HEAD is the team's work, not the base. A preparation
# that stopped part-way is taken up again without the check, which its first steps have made untrue.
prepared=/var/lib/agensh/deepswe-prepared
if [ ! -e "$prepared" ]; then
    g config --local core.hooksPath /dev/null
    base="$(g rev-parse "$DEEPSWE_BASE_COMMIT^{commit}")"
    if [ ! -e "$prepared.started" ]; then
        actual="$(g rev-parse HEAD)"
        [ "$actual" = "$base" ] || { echo 'DeepSWE image HEAD differs from the locked base commit' >&2; exit 1; }
        mkdir -p "${prepared%/*}"
        : > "$prepared.started"
    fi
    if [ "$DEEPSWE_MODE" = team ]; then
        g -c credential.helper= fetch "$DEEPSWE_REPO_URL" main
        g checkout -B main FETCH_HEAD
        if g remote get-url origin >/dev/null 2>&1; then
            g remote remove origin
        fi
        g remote add origin "$DEEPSWE_REPO_URL"
    else
        # A harness skill's agent works on /app at the base commit and does not see the team's main.
        g config user.name skill-agent
        g config user.email skill-agent@deepswe.local
    fi
    own_git_writes "$base"
    mkdir -p "${prepared%/*}"
    : > "$prepared"
fi

if [ "$DEEPSWE_MODE" = team ]; then
    exec /opt/agensh/entrypoint.sh
fi
exec /opt/agensh/entrypoint.sh standalone
