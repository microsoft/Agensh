#!/bin/sh
# Install one harness's command for a benchmark's team image (tasks/<benchmark>/docker/Dockerfile):
#     install_harness.sh <claude|codex|copilot|pi> <version>
#
# The harness comes from its npm package, at an exact release, with the skill's own Node; its command is put
# in $AGENSH_HOME/harness/bin, which the image has on PATH. On a user's system the harness is the user's own:
# this is for an image only, which has none.
set -eu
[ $# -eq 2 ] || { echo "usage: install_harness.sh <claude|codex|copilot|pi> <version>" >&2; exit 2; }
harness="$1"
version="$2"
home="${AGENSH_HOME:-/opt/agensh}"
node="$home/opt/node/bin"
dest="$home/harness"
[ -x "$node/node" ] || { echo "install_harness.sh: $node/node is missing: install the skill first (install.sh)" >&2; exit 1; }
mkdir -p "$dest/bin"
PATH="$node:$PATH"
export PATH
cd "$dest"
[ -f package.json ] || npm init -y >/dev/null
flags="--omit=dev --no-audit --no-fund --save-exact"
case "$harness" in
    claude)
        # The package's install script only links its native build: the build itself is the command.
        npm install --ignore-scripts $flags "@anthropic-ai/claude-code@$version"
        native="$dest/node_modules/@anthropic-ai/claude-code-linux-$(node -p process.arch)/claude"
        [ -x "$native" ] || { echo "install_harness.sh: no native Claude Code in @anthropic-ai/claude-code@$version" >&2; exit 1; }
        ln -sf "$native" "$dest/bin/claude"
        ;;
    codex)
        npm install --ignore-scripts $flags "@openai/codex@$version"
        native="$(find "$dest/node_modules/@openai" -path '*/vendor/*/bin/codex' -type f -print -quit)"
        [ -n "$native" ] || { echo "install_harness.sh: no native Codex in @openai/codex@$version" >&2; exit 1; }
        ln -sf "$native" "$dest/bin/codex"
        ;;
    copilot)
        npm install $flags "@github/copilot@$version"
        entry="$(node -e "const p=require('$dest/node_modules/@github/copilot/package.json');const b=p.bin;console.log(typeof b==='string'?b:Object.values(b)[0])")"
        printf '%s\n' '#!/bin/sh' "exec \"$node/node\" \"$dest/node_modules/@github/copilot/$entry\" \"\$@\"" > "$dest/bin/copilot"
        chmod +x "$dest/bin/copilot"
        ;;
    pi)
        npm install --ignore-scripts $flags "@earendil-works/pi-coding-agent@$version"
        entry="$(node -p "require('$dest/node_modules/@earendil-works/pi-coding-agent/package.json').bin.pi")"
        printf '%s\n' '#!/bin/sh' "exec \"$node/node\" \"$dest/node_modules/@earendil-works/pi-coding-agent/$entry\" \"\$@\"" > "$dest/bin/pi"
        chmod +x "$dest/bin/pi"
        ;;
    *)
        echo "install_harness.sh: unknown harness $harness (claude, codex, copilot or pi)" >&2
        exit 2
        ;;
esac
printf '%s %s\n' "$harness" "$version" > "$dest/release"
HOME="$(mktemp -d)" COPILOT_AUTO_UPDATE=false DISABLE_AUTOUPDATER=1 PI_OFFLINE=1 "$dest/bin/$harness" --version
