# syntax=docker/dockerfile:1
# The team image of a task: the task's environment image with the agensh skill and one harness.
#
# A run's whole team works in one container of this image, as processes of one user, the way a team works on a user's
# system. The task's working directory stays as it is, root's: every worker's checkout starts as a copy of what
# make_workspace.sh makes of it. As an agent of Harbor's has root, the team's user has passwordless sudo.
#
#   tasks/tbscience/runner.py image --task <name> --harness <harness>      builds it, on the image it builds of the
#                                                                         task's environment/Dockerfile
#
# The first stage is the same for every task, and for every benchmark (tasks/deepswe/docker/Dockerfile has it word
# for word): Docker builds it once and reuses it.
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
ARG WORKSPACE
# `<path>|<its place in the repository>` of the graded outputs outside the workspace, one to a word.
ARG OUTSIDE=""
# The places of the graded outputs in it, and the user the task's image has its agent be: when that is not root, the
# task keeps something from its agent, and the team has no more rights than it.
ARG GRADED=""
ARG AGENT_USER=root
ENV DEBIAN_FRONTEND=noninteractive
RUN if command -v apt-get > /dev/null; then \
        apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git procps sudo && rm -rf /var/lib/apt/lists/*; \
    else dnf install -y ca-certificates curl git procps-ng sudo && dnf clean all; fi
# agensh needs Git 2.32: an image of an older system gets a newer one, with the libraries it needs, from conda-forge.
RUN if ! printf '2.32\n%s\n' "$(git version | cut -d' ' -f3)" | sort -VC; then \
        curl -fsSL --retry 3 -o /tmp/micromamba "https://github.com/mamba-org/micromamba-releases/releases/download/2.3.0-1/micromamba-linux-$(uname -m | sed 's/x86_64/64/')" \
        && chmod +x /tmp/micromamba \
        && /tmp/micromamba create --yes --quiet --root-prefix /tmp/mamba --prefix /opt/git --override-channels --channel conda-forge git=2.49 \
        && ln -s /opt/git/bin/git /usr/local/bin/git && rm -rf /tmp/micromamba /tmp/mamba; \
    fi
COPY tasks/tbscience/docker/make_workspace.sh /tmp/make_workspace.sh
# The task's toolchains and data are in root's home: the team reads them there, and its own home has the toolchain
# directories as links (elan looks for them by HOME). Files there that root alone may read are opened to it (those that
# are, one by one: a layer holds a copy of every file whose mode is set). A Lean project's packages are the team's, for a
# build writes into them, and so are the toolchains' directories, where Cargo keeps what it fetches.
RUN useradd --create-home --uid 10000 --shell /bin/bash team \
    && if [ "$AGENT_USER" = root ]; then \
        printf 'team ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/team && chmod 0440 /etc/sudoers.d/team \
        && find /root "$WORKSPACE" \( -type f -o -type d \) \( ! -perm -o+r -o -perm -u+x ! -perm -o+x \) -exec chmod a+rX {} +; fi \
    && if [ -d "$WORKSPACE/.lake/packages" ]; then chown -R team:team "$WORKSPACE/.lake/packages"; fi \
    && for name in .elan .cargo .rustup; do if [ -d "/root/$name" ]; then ln -s "/root/$name" "/home/team/$name" \
        && find "/root/$name" -type d -exec chown team:team {} +; fi; done \
    && if [ -d /root/.cache/node ]; then mkdir -p /home/team/.cache && cp -a /root/.cache/node /home/team/.cache/ \
        && chown -R team:team /home/team/.cache; fi \
    && GRADED="$GRADED" AGENT_USER="$AGENT_USER" sh /tmp/make_workspace.sh "$WORKSPACE" /opt/tbscience/workspace $OUTSIDE && rm /tmp/make_workspace.sh \
    && chown -hR team:team /opt/tbscience && mkdir -p /out && chown team:team /out
COPY --from=runtime /opt/agensh /opt/agensh
RUN chown team:team /opt/agensh && chmod 0700 /opt/agensh
# What the task's image installed from the workspace in development mode follows a session's own checkout.
RUN /opt/agensh/opt/venv/bin/python /opt/agensh/app/tasks/deepswe/docker/workspace_python.py apply --template "$WORKSPACE"
ARG AGENT_HARNESS
ENV AGENSH_HOME=/opt/agensh AGENT_HARNESS=${AGENT_HARNESS} HOME=/home/team \
    PATH=/opt/agensh/harness/bin:/opt/agensh/bin:$PATH
USER team
WORKDIR /home/team
ENTRYPOINT ["/opt/agensh/opt/venv/bin/python", "/opt/agensh/app/tasks/tbscience/team_entry.py"]
