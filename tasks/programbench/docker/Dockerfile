# syntax=docker/dockerfile:1
# The team image of a ProgramBench task: the task's cleanroom with the agensh skill and one harness in it.
#
# A run's whole team works in one container of this image, as processes of one unprivileged user, the way a
# team works on a user's system. The reference program is at /opt/pbench/executable, which the team can run
# and cannot read.
#
#   docker build -f tasks/programbench/docker/Dockerfile \
#       --build-arg TASK_IMAGE=programbench/<task>:task_cleanroom_v6 \
#       --build-arg AGENT_HARNESS=claude --build-arg HARNESS_VERSION=<exact release> \
#       -t agensh-pbench:<task>-claude .          (tasks/programbench/runner.py image does this)
#
# The first stage is the same for every task, and for every benchmark (tasks/deepswe/docker/Dockerfile has it
# word for word): Docker builds it once and reuses it.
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
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git procps \
    && rm -rf /var/lib/apt/lists/*
# The team's user: one of its own. The cleanroom's `agent` user may run package managers as root (its sudo
# rules), which is a way to root and so to the reference program's bytes; the team's user is in no sudo rule,
# and the runner starts its container so that nothing in it can gain privileges. The reference program
# leaves the workspace for a place where the team can run it and cannot read it; what is left of the
# workspace (the documentation, the compile.sh template) is what the team's repository starts from.
RUN useradd --create-home --uid 10000 --shell /bin/bash team \
    && mkdir -p /opt/pbench /out \
    && if [ -f /workspace/executable ]; then mv /workspace/executable /opt/pbench/executable; fi \
    && test -f /opt/pbench/executable \
    && chown 0:0 /opt/pbench/executable && chmod 0111 /opt/pbench/executable \
    && chown team:team /out
COPY --from=runtime /opt/agensh /opt/agensh
RUN chown team:team /opt/agensh && chmod 0700 /opt/agensh
ARG AGENT_HARNESS
ENV AGENSH_HOME=/opt/agensh AGENT_HARNESS=${AGENT_HARNESS} \
    PATH=/opt/agensh/harness/bin:/opt/agensh/bin:$PATH \
    HOME=/home/team
USER team
WORKDIR /home/team
ENTRYPOINT ["/opt/agensh/opt/venv/bin/python", "/opt/agensh/app/tasks/programbench/team_entry.py"]
