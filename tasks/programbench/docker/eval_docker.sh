#!/bin/sh
# The docker command of ProgramBench's evaluator (PROGRAMBENCH_DOCKER_EXECUTABLE, which runner.py sets): every
# container it starts gets PBENCH_EVAL_MEMORY as its memory limit and no swap. The tests run a program that a
# team wrote, and one that leaks would otherwise fill the host. PBENCH_EVAL_LABEL is what the runner finds them and
# the images made of them by. PBENCH_EVAL_PYTEST_ADDOPTS is added to what the
# evaluator gives pytest, and PBENCH_EVAL_DOCKER is the docker command itself.
if [ "$1" = run ]; then
    shift
    for argument in "$@"; do
        shift
        case "$argument" in PYTEST_ADDOPTS=*) argument="$argument $PBENCH_EVAL_PYTEST_ADDOPTS" ;; esac
        set -- "$@" "$argument"
    done
    set -- run --label="$PBENCH_EVAL_LABEL" --memory="$PBENCH_EVAL_MEMORY" --memory-swap="$PBENCH_EVAL_MEMORY" "$@"
fi
exec $PBENCH_EVAL_DOCKER "$@"
