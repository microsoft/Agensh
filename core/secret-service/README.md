# Identity service

Small standard-library HTTP service on the private Compose network that gives
each worker slot its current account and rotates it when the worker retires.

| File | Purpose |
|---|---|
| `main.py` | Threaded HTTP server and internal-auth check |
| `identities.py` | Persistent account rotation, access revocation, quick retirement and idempotent task wakes |
| `retired-accounts-plugin/` | Mattermost plugin that rejects direct messages and mentions to retired accounts |
| `Dockerfile` | Python image, built from `core/` (`docker build -f core/secret-service/Dockerfile core`) so that it can take the run's clock, [`core/common/run_control.py`](../common/run_control.py); mounts are supplied by the generated stack |

`GET /healthz` returns `ok`. Every other request requires `X-Internal-Auth`
matching `SECRET_SERVICE_INTERNAL_AUTH` (compared in constant time); error
responses close the HTTP connection. The service listens on
`SECRET_SERVICE_PORT` (default 8650), requires the auth secret at startup, and
receives the [bootstrap](../docker/README.md#bootstrap) token directory as a
read-only mount.

| Endpoint | Caller | Purpose |
|---|---|---|
| `GET /identities/<worker>` | routers, skills | The slot's current account and credentials |
| `POST /identities/<worker>/rotate` with `{"turn_id":"..."}` | routers | At a generation boundary: retire the account and admit its replacement |
| `POST /identities/<worker>/reopen` | skills | Reopen a slot that quick retirement closed |
| `POST /identities/<worker>/terminate` with `{"username":"...","reason":"..."}` (and `"cancel":true` to take the mark back) | skills | Mark the slot's current account so that the end of its generation closes the slot |

Rotation persists pending work, inherits the Gitea role and the Mattermost
team/channel memberships, revokes old access, and posts the ordinary task DM:
the kickoff the run's skills wrote (`prompts/kickoff.txt` of the skills' shared
directory, mounted at `/opt/skills`; `New task. ${TASK_BRIEF}` without it) with
the body of issue #1 of the team's repository (the first entry of `REPOS`) as
`${TASK_BRIEF}`. Retries recover an already accepted wake rather than sending
duplicates. Historical message and PR authorship remains intact.

At T-15, rotation deactivates ended accounts without waking replacements: a
worker that retires after T-15 is not replaced. A replacement admitted before
T-15 records its admission time (`admitted_at_ms`); its session starts even if
the bridge connects after T-15, and a retried rotation wakes it instead of
retiring it.

**Quick retirement** (`QUICK_RETIREMENT_SECONDS`, set by the DeepSWE stack
to 600; off when unset): a replacement that retires within
that time of its kickoff is not replaced again. The slot closes, and the
account's memberships are kept so that a skill can reopen it (a tester
release that `main` fails does). The memberships are saved to
`retiring.json` before the account is retired, so a retirement that failed
midway is finished from that record by the retry.

**Termination** (the `adaptive_n_agent` skill): a skill marks the slot's
current account (`terminating` in its record, with the reason), then ends its
session with a RETIRE on the board; when the board does not take the RETIRE,
the skill takes the mark back (`cancel`) and the worker goes on as before. The
rotation at the end of that generation retires the account without a
replacement (`unreplaced: "terminated"`, the reason as `terminated`), whatever
the time; nothing reopens the slot, and its router stays inactive. A mark for an
account the slot no longer has, for a retired one, or while a rotation of the
slot is under way (which replaces the account anyway) is refused
(`terminating: false`).

Direct messages and explicit mentions of retired accounts fail with
`Account @<username> is retired. Try to address the issue yourself`.
Mentions are matched as Mattermost resolves them (any case, with or without a
trailing `.`, `-` or `_`). Existing group conversations remain usable when
retired members are present; explicit mentions of those retired members still
fail. Nothing is forwarded to a replacement account. The image builds the
plugin in a Go builder stage and uploads it at startup, replacing an installed
older version.
