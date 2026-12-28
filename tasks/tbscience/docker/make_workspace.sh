#!/bin/sh
# In a team image's build, as root: make what the team's repository, and every worker's checkout, starts from.
#
#     make_workspace.sh <the task's working directory> <directory to make> [<path outside it>|<its place in it> ...]
#
# The new directory is a Git repository whose one commit holds the workspace's files. What does not belong in a
# repository is not in the commit: files over 10 MiB, which the new directory has as links to the task's own, and the
# workspace's hidden entries. Of those a Lean project's .lake is there: its packages (gigabytes that nobody changes) as
# a link, what is built of the project itself as a copy. So a checkout is small, and a team of eight shares the rest.
# What the task grades ($GRADED, places in the workspace) is in the commit whatever its size, and installed packages
# (node_modules) are copied and not in it.
#
# What the user that the task has its agent be ($AGENT_USER) may not read, the task keeps from its agent: wherever that
# is, a link to the original is in its place, which the team can follow no further than the agent could. Where the task
# grades a place, nothing is: what the team makes there is to reach the commit.
#
# A workspace that is a Git repository of its own is copied as it is, with its history and what it keeps out of it;
# files it has beside those are one more commit.
set -eu
commit() {
    GIT_AUTHOR_DATE=2000-01-01T00:00:00Z GIT_COMMITTER_DATE=2000-01-01T00:00:00Z git -c user.name=agensh -c user.email=agensh@agensh.local \
        -c commit.gpgsign=false commit --quiet --allow-empty -m 'The task workspace'
}
# `find` as the task's agent, which also sees nothing below a directory that it may not enter.
case "${AGENT_USER:=root}" in *[!0-9]*) ;; *) AGENT_USER="#$AGENT_USER" ;; esac
look() { if [ "$AGENT_USER" = root ]; then find "$@"; else sudo -n -u "$AGENT_USER" find "$@" 2> /dev/null || :; fi; }
locked() { look "$@" \( -type f ! -readable -o -type d ! \( -readable -executable \) -prune \) -print; }
# A place of the repository that its commits leave out.
leave_out() { printf '/%s\n' "$1" | sed 's/[][*?\\]/\\&/g' >> "$out"; }
graded() {
    for each in _outside ${GRADED:-}; do case "$1" in "$each" | "$each/"*) return 0 ;; esac; done
    return 1
}
# Of the paths that are read, each below <1>, whose copy is at the place <2> of the repository: out of the copy with them.
withhold() {
    while IFS= read -r path; do
        inside=$2${path#"$1"}; inside=${inside#/}
        rm -rf "${to:?}/${inside:?}"
        graded "$inside" || { ln -s "$path" "$to/$inside"; leave_out "$inside"; }
    done
}
from=$1 to=$2 out=${2%/*}/not-in-the-repository; shift 2
mkdir -p "$to" "${to%/*}"
# For every Git in the image: the task's own directories are root's, and what the commit leaves out stays out.
git config --system safe.directory '*'
git config --system core.excludesFile "$out"
cd "$from"
repository=$(look .git -maxdepth 0 -type d -readable -executable -print 2> /dev/null || :)
if [ -n "$repository" ]; then
    cat .git/info/exclude > "$out" 2> /dev/null || :
    cp -a . "$to/"
    locked "$from" -mindepth 1 | withhold "$from" ''
else
    printf '%s\n' '/.lake/' 'node_modules/' '__pycache__/' > "$out"
    look . -mindepth 1 -path './.*' -prune -o -type d -readable -executable -print | while IFS= read -r path; do mkdir -p "$to/$path"; done
    look . -mindepth 1 -path './.*' -prune -o \( -type f -size -10485761c -readable -o -type l \) -print | while IFS= read -r path; do cp -a "$path" "$to/$path"; done
    look . -mindepth 1 -path './.*' -prune -o -type f -size +10485760c -readable -print | while IFS= read -r path; do
        path=${path#./}
        if graded "$path"; then cp -a "$path" "$to/$path"; else ln -s "$from/$path" "$to/$path"; leave_out "$path"; fi
    done
    locked "$from" -mindepth 1 -path "$from/.*" -prune -o | withhold "$from" ''
    if [ -d .lake ] && [ -n "$(look .lake/ -maxdepth 0 -readable -executable -print)" ]; then
        mkdir "$to/.lake"
        for entry in .lake/*; do
            if [ "$entry" = .lake/packages ]; then ln -s "$from/.lake/packages" "$to/.lake/packages"; elif [ -e "$entry" ]; then cp -a "$entry" "$to/.lake/"; fi
        done
        locked "$from/.lake" -mindepth 1 -path "$from/.lake/packages" -prune -o | withhold "$from" ''
    fi
fi
for outside in "$@"; do
    path=${outside%%|*} place=${outside#*|}
    mkdir -p "$to/$(dirname "$place")"
    # (What is in a directory that the task's agent may not enter is not there for it.)
    if [ -e "$path" ] && [ -n "$(look "$path" -maxdepth 0 -print)" ]; then cp -a "$path" "$to/$place"; locked "$path" | withhold "$path" "$place"; fi
done
cd "$to"
if [ -n "$repository" ]; then
    git checkout --quiet -B main
    git add --all
    git diff --cached --quiet || commit
    exit
fi
# (An older Git than 2.28 has no --initial-branch.)
git init --quiet
git symbolic-ref HEAD refs/heads/main
git add --all
commit
