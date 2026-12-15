# HARNESS_IMAGE is core/agent/Dockerfile built on this task's pinned /app image. Build context: the repository root.
ARG HARNESS_IMAGE
FROM ${HARNESS_IMAGE}
USER 0:0

# The task's cached toolchains must remain usable by the release's non-root worker.
RUN if ! getent passwd 10000 >/dev/null; then useradd -u 10000 -U -M -d /opt/data/home ccagent; fi \
    && chmod 0711 /root \
    && for path in /app /root/.cache /root/.cargo /root/.rustup /root/.npm /root/.local /root/go /root/.bun /root/.pnpm-store; do \
         if [ -e "$path" ]; then chown -R 10000:10000 "$path"; fi; \
       done

COPY tasks/deepswe/docker/deepswe_entrypoint.sh /opt/agensh/deepswe_entrypoint.sh
RUN chmod 0755 /opt/agensh/deepswe_entrypoint.sh
# Workers are offline. Cargo's automatic cache cleanup would delete every crate the
# task image fetched but has not used for months, on the agent's first plain build.
ENV AGENT_WORKSPACE=/app CARGO_CACHE_AUTO_CLEAN_FREQUENCY=never
WORKDIR /app
ENTRYPOINT ["/opt/agensh/deepswe_entrypoint.sh"]
