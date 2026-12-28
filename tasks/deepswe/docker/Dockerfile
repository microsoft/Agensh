# syntax=docker/dockerfile:1
# The team image of a DeepSWE task: the task's own image with the agensh skill and one harness in it.
#
# A run's whole team works in one container of this image, as processes of one unprivileged user, the way a
# team works on a user's system. The task's repository is at /app, at the task's base commit, with what the
# task's image installed and built in it: every worker's checkout starts as a copy of it (team_entry.py).
#
#   docker build -f tasks/deepswe/docker/Dockerfile \
#       --build-arg TASK_IMAGE=<the task's docker_image> \
#       --build-arg AGENT_HARNESS=claude --build-arg HARNESS_VERSION=<exact release> \
#       -t agensh-deepswe:<task>-claude .          (tasks/deepswe/runner.py image does this)
#
# The first stage is the same for every task, and for every benchmark (tasks/programbench/docker/Dockerfile
# has it word for word): Docker builds it once and reuses it.
# Required: the default has nothing in it, and a build without the argument fails at its first step.
ARG TASK_IMAGE=scratch
ARG RUNTIME_BASE=debian:bookworm-slim

FROM ${RUNTIME_BASE} AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git xz-utils \
    && rm -rf /var/lib/apt/lists/*
ENV AGENSH_HOME=/opt/agensh
# What is downloaded (Gitea, Mattermost, PostgreSQL, Node, the MCP servers, Python): from the installer and
# its pins alone, so that a change elsewhere in the tree does not fetch it again.
COPY install.sh /src/install.sh
COPY agensh/__init__.py agensh/install.py agensh/paths.py agensh/util.py /src/agensh/
COPY core/board-service/requirements.txt /src/core/board-service/requirements.txt
RUN cd /src && ./install.sh --home /opt/agensh --components-only
# One harness, at an exact release.
ARG AGENT_HARNESS
ARG HARNESS_VERSION
COPY tasks/common/docker/install_harness.sh /src/tasks/common/docker/install_harness.sh
RUN test -n "$AGENT_HARNESS" && test -n "$HARNESS_VERSION" \
    || { echo 'AGENT_HARNESS and HARNESS_VERSION build arguments are required' >&2; exit 1; }; \
    /src/tasks/common/docker/install_harness.sh "$AGENT_HARNESS" "$HARNESS_VERSION"
# This tree: the launcher, the team's services and the task's pack.
COPY . /src
# (tasks/ has the installer's lock, which is root's: the team makes its own.)
# What a clone made under a narrow umask lets nobody else read, the team's user has to read.
RUN cd /src && ./install.sh --home /opt/agensh --harness none && chmod -R go+rX /opt/agensh/app \
    && rm -rf /root/.cache /root/.npm /opt/agensh/opt/cache /opt/agensh/tasks

FROM ${TASK_IMAGE}
USER root
# The team's user. The task's image works as root, in root's home: its toolchains and their caches are there
# (/root/.cargo, /root/go, /root/.cache, ...) and its PATH names them. The home becomes the team's user's,
# with all that is in it, so that the team builds and tests with what the image installed, as the image's
# root would. /app stays root's: it is what every worker's checkout is copied from, and nobody's to change.
RUN test -d /app/.git || { echo 'the task image has no repository at /app' >&2; exit 1; }; \
    if ! getent passwd 10000 >/dev/null; then \
        getent group 10000 >/dev/null || groupadd --gid 10000 team; \
        useradd --no-create-home --home-dir /root --uid 10000 --gid 10000 --shell /bin/bash team; \
    fi \
    && chown -R 10000:10000 /root \
    && chmod go-w /app \
    && mkdir -p /out && chown 10000:10000 /out
COPY --from=runtime /opt/agensh /opt/agensh
RUN chown 10000:10000 /opt/agensh && chmod 0700 /opt/agensh
# What the task's image installed from /app in development mode follows a session's own checkout.
RUN /opt/agensh/opt/venv/bin/python /opt/agensh/app/tasks/deepswe/docker/workspace_python.py apply
ARG AGENT_HARNESS
# The team is offline: Cargo's automatic cache cleanup would delete, on the first plain build, every crate
# the task's image fetched and has not used for months.
ENV AGENSH_HOME=/opt/agensh AGENT_HARNESS=${AGENT_HARNESS} \
    PATH=/opt/agensh/harness/bin:/opt/agensh/bin:$PATH \
    HOME=/root CARGO_CACHE_AUTO_CLEAN_FREQUENCY=never
USER 10000:10000
WORKDIR /root
ENTRYPOINT ["/opt/agensh/opt/venv/bin/python", "/opt/agensh/app/tasks/deepswe/team_entry.py"]
