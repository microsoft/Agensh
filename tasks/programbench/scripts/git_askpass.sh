#!/bin/sh
# Answer Git's credential prompts from the environment (GIT_ASKPASS), so a password is never part of a
# URL, a clone's configuration or a command line.
case "$1" in
  *Username*) printf '%s\n' "$AGENSH_GIT_USER" ;;
  *) printf '%s\n' "$AGENSH_GIT_PASSWORD" ;;
esac
