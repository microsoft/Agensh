#!/bin/sh
# Compare a program with what the reference program did, case by case.
#   SUITE_ROOT   this suite: the directory that holds tests/ and .pbench/
#   CANDIDATE    the program to check, as an absolute path
#   JOBS         cases run at the same time (at most 8)
# Prints PASS or FAIL for every case, what differs on stderr, and "ran=N failed=M" last.
set -eu
exec python3 "$SUITE_ROOT/.pbench/runner.py" compare \
    --reference "${REFERENCE_DATA:-$SUITE_ROOT/.pbench/reference.json}" "$@"
