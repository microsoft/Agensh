#!/bin/sh
# Copilot's status line (settings.json: statusLine): the agents of the teams that were started from the session,
# under its prompt, as `agensh bar --status-line` draws them. Copilot runs this every few seconds in every
# session of the user's, so it looks first whether any run is going: a run's supervisor says every five
# seconds that it is there.
runs=${RUNS}
[ -n "$(find "$runs" -mindepth 2 -maxdepth 2 -name supervisor.beat -mmin -1 2>/dev/null | head -n 1)" ] || exit 0
exec ${AGENSH} bar --status-line
