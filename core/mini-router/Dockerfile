# Compile the TypeScript sidecar, then copy only runtime code and dependencies.

# The sources this image is built from, recorded for the launcher's check that it is current
# (pbench_source_manifest in tasks/programbench/scripts/lib_pbench_images.sh lists a checkout the same way).
FROM node:22.23.5-alpine3.24 AS sources
WORKDIR /sources
COPY Dockerfile package.json package-lock.json tsconfig.json ./
COPY src ./src
RUN find . -type f | sed 's|^\./||' | LC_ALL=C sort | while IFS= read -r f; do sha256sum "$f"; done > /source.sha256

FROM node:22.23.5-alpine3.24 AS build
WORKDIR /build
COPY package.json package-lock.json tsconfig.json ./
RUN npm ci --no-audit --no-fund
COPY src ./src
RUN npx tsc && npm prune --omit=dev --ignore-scripts --no-audit --no-fund

FROM node:22.23.5-alpine3.24 AS runtime
WORKDIR /app
# package.json marks dist/ as ES modules ("type": "module").
COPY --from=build /build/package.json ./package.json
COPY --from=build /build/dist ./dist
COPY --from=build /build/node_modules ./node_modules
COPY --from=sources /source.sha256 /opt/agensh-source.sha256
ENV NODE_ENV=production
EXPOSE 8645
CMD ["node", "dist/main.js"]
