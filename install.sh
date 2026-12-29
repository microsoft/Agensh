#!/usr/bin/env bash
# Install the agensh skill on this system.
#
#   ./install.sh [--home DIR] [--harness claude,codex,copilot | all | none] [--no-band] [--link] [--force]
#                [--keep-downloads]
#   ./install.sh --uninstall [--home DIR]
#
# Under $AGENSH_HOME (default ~/.agensh) this installs what a team needs besides the harness itself: Gitea,
# Mattermost with a PostgreSQL of its own, a Node for the routers and the MCP servers, the Gitea and Mattermost
# MCP servers, and a Python of its own with the board's dependencies (opt/), a copy of this tree (versions/<n>, to which app leads) and the
# `agensh` command (bin/agensh). It then installs the skill for the harnesses named, by default all three, also for
# one that is installed later: Claude Code (~/.claude/skills/agensh), Codex (~/.codex/skills/agensh) and Copilot
# (~/.copilot/skills/agensh). So that Codex and Copilot show a running team's agents, it adds an MCP server and a
# status line to ~/.codex/config.toml, and a status line to ~/.copilot/settings.json (for one that is not here yet,
# the first `agensh` command that is run from it does); the rest of these files, and a status line of your own, stay
# as they are. Nothing is installed system-wide, nothing is started that was not running (a
# Gitea of the skill's is started anew for a new release of it), and nothing needs root.
#
#   --home DIR         install under DIR instead of ~/.agensh (the same as AGENSH_HOME=DIR)
#   --harness LIST     the harnesses to install the skill for (default: all); `none` installs the command only
#   --no-band          leave out the agents' band of the Claude Code skill: a plugin in the skill's folder that
#                      shows a running team's agents above the prompt of the session that started it; and
#                      the status lines of Codex and Copilot, which show the same (what is there is removed)
#   --uninstall        take the skill out of the harnesses, and its entries out of those settings; <home> itself, which
#                      holds every task's repository, stays until you remove it
#   --link             use this tree in place instead of copying it to <home>/app (for working on agensh itself)
#   --force            install again what is already installed
#   --keep-downloads   keep the downloaded archives (<home>/opt/cache)
#   --components-only  install only what is downloaded, not this tree: for an image build
#
# AGENSH_DOWNLOAD_DIR names a directory of archives fetched beforehand (by the names in agensh/install.py):
# one that is there is not downloaded. Every archive is checked against its pinned SHA-256 either way.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UV_VERSION=0.14.0
UV_SHA256_x86_64=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
UV_SHA256_aarch64=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef
PYTHON_VERSION=3.12

die() { echo "install.sh: $*" >&2; exit 1; }
say() { echo "[agensh install] $*" >&2; }

# Where to install: read here, once, and given on as AGENSH_HOME, so that this script and the Python it then
# runs (from another directory) install into one place. The other options are the Python's.
arguments=()
uninstall=
while [ $# -gt 0 ]; do
    case "$1" in
        --home) [ $# -ge 2 ] || die "--home needs a directory"; AGENSH_HOME="$2"; shift 2 ;;
        --home=*) AGENSH_HOME="${1#--home=}"; shift ;;
        --uninstall) uninstall=1; arguments+=("$1"); shift ;;
        -h|--help) sed -n '2,32p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) arguments+=("$1"); shift ;;
    esac
done
AGENSH_HOME="${AGENSH_HOME:-$HOME/.agensh}"
# A shell does not put the home directory in for the ~ of `--home=~/dir` (it does for `--home ~/dir`).
case "$AGENSH_HOME" in "~") AGENSH_HOME="$HOME" ;; "~/"*) AGENSH_HOME="$HOME/${AGENSH_HOME#"~/"}" ;; esac
case "$AGENSH_HOME" in /*) ;; *) AGENSH_HOME="$PWD/$AGENSH_HOME" ;; esac
export AGENSH_HOME
OPT="$AGENSH_HOME/opt"

# Nothing is fetched to uninstall: the installation's Python does it or, where that is gone, the system's.
if [ -n "$uninstall" ]; then
    for python in "$OPT/venv/bin/python" python3; do
        if "$python" -E -c 'import tomllib' 2>/dev/null; then
            cd "$ROOT"
            exec "$python" -E -m agensh.install "${arguments[@]}"
        fi
    done
    die "there is no installation under $AGENSH_HOME, and no Python 3.11 or later here to uninstall with"
fi

[ "$(uname -s)" = Linux ] || die "agensh runs its team on Linux; this is $(uname -s)"
case "$(uname -m)" in
    x86_64|amd64) ARCH=x86_64; UV_SHA256="$UV_SHA256_x86_64" ;;
    aarch64|arm64) ARCH=aarch64; UV_SHA256="$UV_SHA256_aarch64" ;;
    *) die "no pinned downloads for $(uname -m): x86_64 and aarch64 only" ;;
esac
for tool in tar git; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is needed and not installed"
done
if command -v sha256sum >/dev/null 2>&1; then sha256() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then sha256() { shasum -a 256 "$1" | cut -d' ' -f1; }
else die "sha256sum is needed to check the downloads and is not installed"; fi

fetch() {   # fetch URL FILE
    if command -v curl >/dev/null 2>&1; then set -- "$1" curl -fsSL --retry 3 --connect-timeout 20 -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then set -- "$1" wget -q -O "$2" "$1"
    else die "curl or wget is needed to download uv and is not installed"; fi
    "${@:2}" || die "$1 could not be downloaded. Fetch it yourself into a directory and name the directory in AGENSH_DOWNLOAD_DIR."
}

# The home is the skill's own: a directory that holds something else is not taken for it (installing puts
# <home>/app and <home>/bin in place of what is there, and closes the directory to other users).
if [ -e "$AGENSH_HOME" ] && [ ! -d "$AGENSH_HOME" ]; then die "$AGENSH_HOME is not a directory"; fi
if [ -d "$AGENSH_HOME" ] && [ ! -e "$AGENSH_HOME/.agensh-home" ] && [ ! -e "$OPT/installed.json" ] \
        && [ -n "$(ls -A "$AGENSH_HOME" 2>/dev/null)" ]; then
    die "$AGENSH_HOME holds other things and is no agensh home: name a new directory (--home)"
fi
git_version="$(git --version 2>/dev/null | sed -n 's/^[^0-9]*\([0-9][0-9]*\)\.\([0-9][0-9]*\).*/\1 \2/p')"
set -- $git_version
if [ $# -eq 2 ] && { [ "$1" -lt 2 ] || { [ "$1" -eq 2 ] && [ "$2" -lt 32 ]; }; }; then
    die "Git 2.32 or later is needed, and this system has $1.$2"
fi

mkdir -p "$AGENSH_HOME"
: > "$AGENSH_HOME/.agensh-home"
# (Under root PostgreSQL is another user's process, which has to pass through it: agensh/install.py.)
if [ "$(id -u)" -eq 0 ]; then chmod 711 "$AGENSH_HOME"; else chmod 700 "$AGENSH_HOME"; fi
mkdir -p "$OPT/cache"

# uv: it installs the Python the team's own processes run on, and the Python packages.
UV="$OPT/uv/uv"
if [ ! -x "$UV" ] || [ "$("$UV" --version 2>/dev/null | cut -d' ' -f2)" != "$UV_VERSION" ]; then
    archive="uv-$ARCH-unknown-linux-gnu.tar.gz"
    file="$OPT/cache/$archive"
    if [ -n "${AGENSH_DOWNLOAD_DIR:-}" ] && [ -f "$AGENSH_DOWNLOAD_DIR/$archive" ]; then
        file="$AGENSH_DOWNLOAD_DIR/$archive"
    elif [ ! -f "$file" ] || [ "$(sha256 "$file")" != "$UV_SHA256" ]; then
        say "downloading uv $UV_VERSION"
        fetch "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$archive" "$file.part"
        mv -f "$file.part" "$file"
    fi
    [ "$(sha256 "$file")" = "$UV_SHA256" ] || die "$file does not have the pinned SHA-256 of uv $UV_VERSION"
    rm -rf "$OPT/uv.new" && mkdir -p "$OPT/uv.new"
    tar -xzf "$file" -C "$OPT/uv.new" --strip-components=1
    rm -rf "$OPT/uv" && mv "$OPT/uv.new" "$OPT/uv"
fi

# A Python of the skill's own: whatever `python3` this system has (a project's environment, an old release)
# is left out of it, and so is what tells the user's own uv to take another Python, other releases or another place.
unset UV_PYTHON UV_PYTHON_PREFERENCE UV_MANAGED_PYTHON UV_NO_MANAGED_PYTHON UV_PYTHON_DOWNLOADS UV_SYSTEM_PYTHON \
    UV_PIP_SYSTEM_PYTHON UV_BREAK_SYSTEM_PACKAGES UV_PROJECT UV_PROJECT_ENVIRONMENT UV_WORKING_DIR UV_WORKING_DIRECTORY \
    UV_CONSTRAINT UV_OVERRIDE UV_EXCLUDE UV_BUILD_CONSTRAINT UV_RESOLUTION UV_PRERELEASE UV_VENV_CLEAR UV_VENV_SEED
export UV_PYTHON_INSTALL_DIR="$OPT/python"
own_python() { "$UV" python find --no-project --system --managed-python "$PYTHON_VERSION" 2>/dev/null; }
if ! python="$(own_python)"; then
    say "installing Python $PYTHON_VERSION"
    "$UV" python install --quiet --no-bin --managed-python "$PYTHON_VERSION" && python="$(own_python)" \
        || die "uv could not install Python $PYTHON_VERSION (it downloads it from GitHub)"
fi

cd "$ROOT"
exec "$python" -E -m agensh.install ${arguments[@]+"${arguments[@]}"}
