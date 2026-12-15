#!/usr/bin/env bash
# Resolve the reference cleanroom tag from environment/profile and require v6.
# Reference extraction, worker builds and evaluation must use the same tag family.
pbench_cleanroom_tag() {
    local configured tag
    configured=$(awk -F= '$1=="PBENCH_CLEANROOM_TAG" {sub(/\r$/, ""); print substr($0, index($0, "=")+1); exit}' "$1") || return 1
    tag="${PBENCH_CLEANROOM_TAG:-${configured:-task_cleanroom_v6}}"
    if [ "$tag" != task_cleanroom_v6 ]; then
        echo "FATAL: PBENCH_CLEANROOM_TAG=$tag conflicts with worker/grader task_cleanroom_v6" >&2
        return 1
    fi
    printf '%s\n' "$tag"
}

# The sources a shared image was built from, as its Dockerfile records them: one "sha256  path" line per file,
# paths relative to the build context, in byte order. core/board-service/Dockerfile and
# core/mini-router/Dockerfile write the list with the same commands as pbench_source_manifest.
PBENCH_SOURCE_MANIFEST=/opt/agensh-source.sha256

# pbench_source_manifest DIR ENTRY...: that list for the files under each ENTRY of DIR (a file, a directory or a
# pattern such as *.py, matched in DIR). Logs are left out, as the router's .dockerignore keeps them out of a build.
pbench_source_manifest() {
    local dir="$1"; shift
    (
        cd "$dir" || exit 1
        # shellcheck disable=SC2068  # the entries are patterns, matched here
        find $@ -type f ! -name '*.log' | LC_ALL=C sort | while IFS= read -r f; do sha256sum "$f"; done
    )
}

# pbench_image_current IMAGE DIR ENTRY...: 0 when IMAGE was built from DIR's sources as they are now; 1 when not,
# with the files that differ on standard output; 2 when the image records no sources (built before images did).
pbench_image_current() {
    local img="$1" dir="$2" recorded current
    shift 2
    recorded="$(sudo docker run --rm --network none --entrypoint cat "$img" "$PBENCH_SOURCE_MANIFEST" 2>/dev/null)" \
        || recorded=""
    [ -n "$recorded" ] || return 2
    current="$(pbench_source_manifest "$dir" "$@")"
    [ "$recorded" != "$current" ] || return 0
    diff <(printf '%s\n' "$recorded") <(printf '%s\n' "$current") | awk '/^[<>] / {print $3}' | LC_ALL=C sort -u
    return 1
}
