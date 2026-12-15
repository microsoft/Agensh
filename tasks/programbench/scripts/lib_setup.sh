# shellcheck shell=bash disable=SC2034
# Shared by every ProgramBench entry point; source after ROOT is set.
#   - the task table and the defaults of a launch, in one place
#   - pmake: the profile-scoped lifecycle commands (tasks/programbench/scripts/Makefile)
#   - pbench_setup: command-line, skill-config and harness settings resolution
: "${ROOT:?}"

# The tasks of this release, in a fixed order: a task's position gives its profile's ports and subnets.
PBENCH_TASK_TABLE=(
    ffmpeg__ffmpeg.360a402 universal-ctags__ctags.243595e typst__typst.88356d0
    php__php-src.c891263 gromacs__gromacs.665ea4c jgm__pandoc.5caad90
    bellard__quickjs.d7ae12a danmar__cppcheck.0a5b103 alecthomas__chroma.8d04def
    ast-grep__ast-grep.dde0fe0 duckdb__duckdb.bdb65ec johnkerl__miller.8d85b46
    nukesor__pueue.8b9d6fe osgeo__gdal.0847f12 osgeo__proj.75d455c
    samtools__samtools.aa823b5 stathissideris__ditaa.f2286c4 tinycc__tinycc.9b8765d
    tstack__lnav.ee34494 doxygen__doxygen.966d98e
)
# What image builds, profile generation and a launch do when TASKS, HOURS or WORKERS is not given.
PBENCH_DEFAULT_TASKS="jgm__pandoc.5caad90 gromacs__gromacs.665ea4c universal-ctags__ctags.243595e php__php-src.c891263 ffmpeg__ffmpeg.360a402"
PBENCH_DEFAULT_HOURS=6
PBENCH_DEFAULT_WORKERS=8
# ProgramBench's skill pack, relative to the checkout: the skill config of a run that names no other (SKILL_CONFIG).
PBENCH_SKILL_PACK=tasks/programbench/skill_pack.py

pbench_task_index() {
    local i
    for i in "${!PBENCH_TASK_TABLE[@]}"; do
        [ "${PBENCH_TASK_TABLE[$i]}" = "$1" ] && { echo "$i"; return 0; }
    done
    return 1
}

pbench_require_tasks() {
    local task
    for task in "$@"; do
        pbench_task_index "$task" >/dev/null \
            || { echo "FATAL: unknown task $task (not in PBENCH_TASK_TABLE, tasks/programbench/scripts/lib_setup.sh)" >&2; return 2; }
    done
}

pmake() { make -s --no-print-directory -C "$ROOT/tasks/programbench/scripts" "$@"; }

# pbench_run_seconds HOURS: a run's length in whole seconds. HOURS is hours (6, 1.5), or a duration as
# setup(hours=...) takes it (90m, 1h, 3600s; the units of skills/infra/config.py). What is neither, or no
# time at all, fails with the reason.
pbench_run_seconds() {
    python3 - "${1-}" <<'PY'
import re, sys
match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?\s*',
                     sys.argv[1], re.I)
unit = (match[2] or 'h').lower() if match else ''
seconds = round(float(match[1]) * (3600 if unit.startswith('h') else 60 if unit.startswith('m') else 1)) if match else 0
if seconds < 1:
    sys.exit(f"HOURS={sys.argv[1]!r} is not a positive number of hours or a duration such as 90m")
print(seconds)
PY
}

# Whether the caller's environment, as pbench_setup found it, set a variable.
caller_set() { [ -n "${PBENCH_CALLER_SET[$1]+x}" ]; }

# pbench_setup "$@" takes --skill-config FILE from the arguments; the rest are harness flags
# (HARNESS_ARGS, for core/agent/harness_config.py). It records which variables the caller exported
# (CALLER_ENV_KEYS, and caller_set NAME), then exports the skill config's run-wide setup for the
# variables the caller left unset (CONFIG_ENV_KEYS names them) and the resolved harness settings.
# Precedence, lowest first: harness.json defaults, the skill config, the caller's environment, flags.
# A harness release nobody named is the latest one, looked up here; a caller that takes the release
# from a profile sets PBENCH_KEEP_LATEST=1 first, and no lookup is made.
pbench_setup() {
    HARNESS_ARGS=()
    CONFIG_ENV_KEYS=()
    declare -gA PBENCH_CALLER_SET=()
    local skill_config="" name settings
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --skill-config)
                [ "$#" -ge 2 ] || { echo "FATAL: --skill-config requires a file path" >&2; return 2; }
                skill_config="$2"; shift 2 ;;
            --skill-config=*)
                skill_config="${1#*=}"; shift ;;
            *)
                HARNESS_ARGS+=("$1"); shift ;;
        esac
    done
    [ -z "$skill_config" ] || export SKILL_CONFIG="$skill_config"
    while IFS= read -r name; do PBENCH_CALLER_SET[$name]=1; done < <(compgen -e)
    CALLER_ENV_KEYS="$(python3 -c 'import os, json; print(json.dumps(sorted(os.environ)))')"
    export CALLER_ENV_KEYS
    # The run-wide setup() of the skill config: the file named, or else the default pack, whose
    # setup() keys apply when edited in place too.
    # From the checkout's root, which a relative SKILL_CONFIG is relative to in any case: `python3 -m`
    # looks in the current directory first, and a script run by its path from another checkout would
    # otherwise take that checkout's skills package.
    # A file the caller named is passed on and recorded in the profile; ProgramBench's pack, when none
    # is named, is only what the skills read here.
    settings=$(cd "$ROOT" && env PYTHONPATH="$ROOT" SKILL_CONFIG="${SKILL_CONFIG:-$PBENCH_SKILL_PACK}" python3 -m skills setup-env \
                   ${SKILL_CONFIG:+--skill-config "$SKILL_CONFIG"} --format shell --only-unset) \
        || { echo "FATAL: SKILLS: failed loading ${SKILL_CONFIG:-$PBENCH_SKILL_PACK}" >&2; return 1; }
    eval "$settings"
    mapfile -t CONFIG_ENV_KEYS < <(sed -n 's/^export \([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' <<<"$settings")
    local release=()
    [ -z "${PBENCH_KEEP_LATEST:-}" ] || release=(--keep-latest)
    settings=$(python3 "$ROOT/core/agent/harness_config.py" shell "${release[@]}" "${HARNESS_ARGS[@]}") || return $?
    eval "$settings"
}
