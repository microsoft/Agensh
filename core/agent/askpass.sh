#!/bin/sh
# Read credentials from the environment/files, never from a clone URL or argv.
case "$1" in
  *Username*) printf '%s\n' "$AGENT_NAME" ;;
  *) cat "$GITEA_TOKEN_FILE" ;;
esac
