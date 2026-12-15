# Build context: core/ (docker build -f core/secret-service/Dockerfile core), so the image can take
# the shared run clock from core/common/. Dockerfile.dockerignore keeps the context to these inputs.
# First stage: the supported Mattermost hook that rejects messages to retired accounts.
FROM golang:1.24-alpine AS retired-accounts
WORKDIR /build
COPY secret-service/retired-accounts-plugin/go.mod secret-service/retired-accounts-plugin/go.sum ./
RUN go mod download
COPY secret-service/retired-accounts-plugin/main.go ./
# For both server architectures Mattermost runs on, whichever this image is built on.
RUN for arch in amd64 arm64; do \
        CGO_ENABLED=0 GOOS=linux GOARCH=$arch go build -mod=readonly -trimpath -o /package/server/plugin-linux-$arch . \
        || exit 1; \
    done
COPY secret-service/retired-accounts-plugin/plugin.json /package/plugin.json
RUN tar -czf /retired-accounts.tar.gz -C /package .

FROM python:3.13-slim
WORKDIR /app
COPY secret-service/main.py secret-service/identities.py common/run_control.py /app/
COPY --from=retired-accounts /retired-accounts.tar.gz /app/retired-accounts.tar.gz
EXPOSE 8650
CMD ["python", "/app/main.py"]
