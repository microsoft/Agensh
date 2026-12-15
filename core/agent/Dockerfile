# Extend a task cleanroom with exactly one harness, selected by AGENT_HARNESS.
# npm stays in build stages; final images include only the selected runtime.
# The selected harness's release has no default here: pass --build-arg <HARNESS>_CLI_VERSION=<exact
# release>, as the build scripts do from core/agent/harness_config.py. Only that harness's stages build.
ARG TASK_IMAGE
# The image core/agent/Dockerfile.base builds, which holds gitea-mcp.
ARG AGENT_BASE_IMAGE
ARG AGENT_HARNESS=copilot
ARG PI_NODE_IMAGE=node:22.19.0-bookworm-slim
ARG COPILOT_NODE_IMAGE=node:22.14.0-bookworm-slim

FROM ${AGENT_BASE_IMAGE} AS mcp_src

FROM ${PI_NODE_IMAGE} AS pi_install
ARG PI_CLI_VERSION
WORKDIR /opt/pi-cli
RUN test -n "$PI_CLI_VERSION" || { echo 'PI_CLI_VERSION build argument required' >&2; exit 1; }; \
    npm init -y >/dev/null \
    && npm install --ignore-scripts --omit=dev --no-audit --no-fund --save-exact \
        @earendil-works/pi-coding-agent@${PI_CLI_VERSION}

FROM ${COPILOT_NODE_IMAGE} AS copilot_install
ARG COPILOT_CLI_VERSION
WORKDIR /opt/copilot-cli
RUN test -n "$COPILOT_CLI_VERSION" || { echo 'COPILOT_CLI_VERSION build argument required' >&2; exit 1; }; \
    npm init -y >/dev/null \
    && npm install --omit=dev --no-audit --no-fund --save-exact \
        @github/copilot@${COPILOT_CLI_VERSION}

FROM ${PI_NODE_IMAGE} AS codex_install
ARG CODEX_CLI_VERSION
WORKDIR /opt/codex-install
RUN test -n "$CODEX_CLI_VERSION" || { echo 'CODEX_CLI_VERSION build argument required' >&2; exit 1; }; \
    npm init -y >/dev/null \
    && npm install --ignore-scripts --omit=dev --no-audit --no-fund --save-exact \
        @openai/codex@${CODEX_CLI_VERSION} \
    && native="$(find node_modules/@openai -path '*/vendor/*/bin/codex' -type f -print -quit)" \
    && test -n "$native" \
    && vendor="$(dirname "$(dirname "$native")")" \
    && mkdir -p /opt/codex-native/bin /opt/codex-native/codex-path \
    && cp "$native" /opt/codex-native/bin/codex \
    && cp "$vendor/bin/codex-code-mode-host" /opt/codex-native/bin/codex-code-mode-host \
    && cp "$vendor/codex-path/rg" /opt/codex-native/codex-path/rg

FROM ${PI_NODE_IMAGE} AS claude_install
ARG CLAUDE_CLI_VERSION
WORKDIR /opt/claude-install
RUN test -n "$CLAUDE_CLI_VERSION" || { echo 'CLAUDE_CLI_VERSION build argument required' >&2; exit 1; }; \
    npm init -y >/dev/null \
    && npm install --ignore-scripts --omit=dev --no-audit --no-fund --save-exact \
        @anthropic-ai/claude-code@${CLAUDE_CLI_VERSION} \
    && native="node_modules/@anthropic-ai/claude-code-linux-$(node -p process.arch)/claude" \
    && test -n "$native" \
    && mkdir -p /opt/claude-native \
    && cp "$native" /opt/claude-native/claude \
    && cp node_modules/@anthropic-ai/claude-code/package.json /opt/claude-native/release.json

FROM ${TASK_IMAGE} AS common
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git jq gettext-base openssh-client sudo procps \
    && rm -rf /var/lib/apt/lists/*

COPY --from=mcp_src /usr/local/bin/gitea-mcp /usr/local/bin/gitea-mcp
RUN chmod +x /usr/local/bin/gitea-mcp
ARG MATTERMOST_MCP_VERSION=0.5.1
# What the server is built on decides what its results look like (core/agent/mcp/notice_shim.cjs): pinned as
# well, to the releases the shim was checked against.
ARG FASTMCP_VERSION=3.4.13
ARG MCP_VERSION=1.30.0
ARG UV_VERSION=0.12.0
RUN curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" | sh \
    && /root/.local/bin/uv tool install --no-cache "mcp-server-mattermost==${MATTERMOST_MCP_VERSION}" \
        --with "fastmcp==${FASTMCP_VERSION}" --with "mcp==${MCP_VERSION}" \
    && cp /root/.local/bin/mcp-server-mattermost /usr/local/bin/mcp-server-mattermost \
    && chmod 0711 /root

# The worker's role and the benchmark brief are not part of the image: the run's skills write the
# role to /opt/skills/prompts/agents.md, and the team stack mounts the brief at /opt/agensh/prompts/
# (core/tools/gen_compose_prod.py).
COPY core/agent/mcp/            /opt/agensh/mcp/
COPY core/agent/config/         /opt/agensh/config/
COPY core/agent/entrypoint.sh core/agent/askpass.sh /opt/agensh/
COPY core/agent/acp_bridge.py core/agent/acp_watchdog.py core/agent/acp_events.py core/agent/acp_stdio.py \
     core/agent/acp_adapter.py core/agent/archive.py core/agent/worker_session.py core/agent/harness_config.py \
     core/agent/check_harness.py core/common/run_control.py /opt/agensh/
RUN chmod +x /opt/agensh/entrypoint.sh /opt/agensh/askpass.sh /opt/agensh/acp_bridge.py

ENV AGENT_HOME=/opt/data AGENT_NODE=/opt/agentrt/bin/node
ENTRYPOINT ["/opt/agensh/entrypoint.sh"]

FROM common AS copilot
COPY --from=copilot_install /usr/local/bin/node /opt/agentrt/bin/node
COPY --from=copilot_install /opt/copilot-cli /opt/copilot-cli
COPY --from=copilot_install /opt/copilot-cli/node_modules/@github/copilot/package.json /opt/agensh/copilot/release.json
COPY core/agent/copilot/ /opt/agensh/copilot/
# Keep the selected Copilot dependency and private Node; never use the task's Node.
RUN pkgdir=/opt/copilot-cli/node_modules/@github/copilot; \
    bin="$(/opt/agentrt/bin/node -e "const p=require('${pkgdir}/package.json');const b=p.bin;console.log(typeof b==='string'?b:Object.values(b)[0])")"; \
    printf '%s\n' '#!/bin/sh' "exec /opt/agentrt/bin/node ${pkgdir}/${bin} \"\$@\"" > /usr/local/bin/copilot-wrapped; \
    chmod +x /usr/local/bin/copilot-wrapped; \
    HOME=/tmp/cv COPILOT_HOME=/tmp/cv/.copilot /usr/local/bin/copilot-wrapped --no-auto-update --version
ARG COPILOT_CLI_VERSION
ENV AGENT_HARNESS=copilot COPILOT_CLI_VERSION=${COPILOT_CLI_VERSION} \
    COPILOT_BIN=/usr/local/bin/copilot-wrapped COPILOT_AUTO_UPDATE=false

FROM common AS pi
COPY --from=pi_install /usr/local/bin/node /opt/agentrt/bin/node
COPY --from=pi_install /opt/pi-cli /opt/pi-cli
COPY --from=pi_install /opt/pi-cli/node_modules/@earendil-works/pi-coding-agent/package.json /opt/agensh/pi/release.json
COPY core/agent/pi/ /opt/agensh/pi/
RUN printf '%s\n' '#!/bin/sh' \
        'exec /opt/agentrt/bin/node /opt/pi-cli/node_modules/@earendil-works/pi-coding-agent/dist/rpc-entry.js "$@"' \
        > /usr/local/bin/pi-wrapped \
    && chmod +x /usr/local/bin/pi-wrapped \
    && HOME=/tmp/pv PI_OFFLINE=1 /usr/local/bin/pi-wrapped --version
ARG PI_CLI_VERSION
ENV AGENT_HARNESS=pi PI_CLI_VERSION=${PI_CLI_VERSION} PI_BIN=/usr/local/bin/pi-wrapped PI_OFFLINE=1

FROM common AS codex
# Codex is native. This Node binary is only for the existing team MCP helpers.
COPY --from=codex_install /usr/local/bin/node /opt/agentrt/bin/node
COPY --from=codex_install /opt/codex-native /opt/codex-cli
COPY --from=codex_install /opt/codex-install/node_modules/@openai/codex/package.json /opt/agensh/codex/release.json
COPY core/agent/codex/ /opt/agensh/codex/
RUN printf '%s\n' '#!/bin/sh' 'export PATH="/opt/codex-cli/codex-path:$PATH"' \
        'exec /opt/codex-cli/bin/codex "$@"' > /usr/local/bin/codex-wrapped \
    && chmod +x /usr/local/bin/codex-wrapped \
    && CODEX_HOME=/opt/codex-build-check /usr/local/bin/codex-wrapped --version \
    && rm -rf /opt/codex-build-check
RUN /usr/local/bin/codex-wrapped debug models --bundled > /opt/agensh/codex/models.json
ARG CODEX_CLI_VERSION
ENV AGENT_HARNESS=codex CODEX_CLI_VERSION=${CODEX_CLI_VERSION} CODEX_BIN=/usr/local/bin/codex-wrapped

FROM common AS claude
# Claude Code is native; Node remains only for the shared MCP helpers.
COPY --from=claude_install /usr/local/bin/node /opt/agentrt/bin/node
COPY --from=claude_install /opt/claude-native /opt/claude-cli
COPY --from=claude_install /opt/claude-native/release.json /opt/agensh/claude/release.json
COPY core/agent/claude/ /opt/agensh/claude/
RUN printf '%s\n' '#!/bin/sh' 'exec /opt/claude-cli/claude "$@"' > /usr/local/bin/claude-wrapped \
    && chmod +x /usr/local/bin/claude-wrapped \
    && /usr/local/bin/claude-wrapped --version
ARG CLAUDE_CLI_VERSION
ENV AGENT_HARNESS=claude CLAUDE_CLI_VERSION=${CLAUDE_CLI_VERSION} CLAUDE_BIN=/usr/local/bin/claude-wrapped

FROM ${AGENT_HARNESS} AS worker
