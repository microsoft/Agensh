# Identity service

Small standard-library HTTP service, on this host only, that gives each worker slot of a run its current
account and decides, when the worker retires, whether the slot gets a new one. The launcher starts one for
each run (`agensh/team.py`), on a port that was free when the run began.

| File | Purpose |
|---|---|
| `main.py` | Threaded HTTP server and internal-auth check |
| `identities.py` | Persistent account rotation, access revocation, closing a slot, and idempotent task wakes |

`GET /healthz` returns `ok`. Every other request requires `X-Internal-Auth` matching
`SECRET_SERVICE_INTERNAL_AUTH` (compared in constant time); error responses close the HTTP connection.
The service listens on `SECRET_SERVICE_HOST` (default `127.0.0.1`) and `SECRET_SERVICE_PORT`, requires the
auth secret at startup, and reads the run's accounts from the token directory the launcher provisioned
(`agensh/bootstrap.py`: `<run>/tokens/`); what it knows of each slot is in `<run>/identities/<worker>/`.

| Endpoint | Caller | Purpose |
|---|---|---|
| `GET /identities/<worker>` | routers, skills, the launcher | The slot's current account and credentials |
| `POST /identities/<worker>/admit` with `{}` | the launcher | A worker that is added to the team while it works (`agensh add`), whose accounts the launcher has made: the slot's first account is recorded, as those of the other slots were at the start. Asked again, it changes nothing |
| `POST /identities/<worker>/rotate` with `{"turn_id":"...","replace":true\|false}` | routers | At the end of a generation: retire the account, and admit its replacement or close the slot |
| `POST /identities/<worker>/terminate` with `{"username":"...","reason":"..."}` (and `"cancel":true` to take the mark back) | skills | Mark the slot's current account so that the end of its generation closes the slot |
| `POST /identities/<worker>/close` with `{"reason":"..."}` | the launcher | At the run's end, for a slot whose bridge can serve no further session, or for a worker that the user removed (`agensh remove`): retire the slot's account, whatever its worker was doing, and with it an account that was still being made to replace one. Asked again for a slot that is closed (the launcher tries again when a close fails), it retires what is left of such an account |
| `POST /identities/<worker>/unread` with `{"posts":["..."]}` | routers | The user's posts that mention a worker whose slot was closed before it read them: each gets a reply in the chat that says so |

**Retirement.** A worker that retires says, in the same call, whether it can name work that is still to
be done and that no peer has claimed (the `retire` tool's `more_work`). The board hands the answer to the worker's bridge, the
bridge records it with the generation's end, and the router passes it on here as `replace`:

- **yes** (or no answer): the account is retired and a replacement is provisioned, with the Gitea role and
  the Mattermost team and channel memberships of the old one, and woken with the ordinary task message:
  the kickoff the run's skills wrote (`KICKOFF_FILE`: `prompts/kickoff.txt` of the skills' shared
  directory; `New task. ${TASK_BRIEF}` without it) with the user's request as the launcher recorded it for
  the first workers (`KICKOFF_BRIEF_FILE`) as `${TASK_BRIEF}`. Retries recover an already accepted wake
  rather than sending duplicates.
- **no**: the account is retired and the slot is closed (`unreplaced: "no_more_work"` in its record).
  Nobody takes its place, its router and bridge are stopped, and the run ends when every slot is closed.
  In a run with the `adaptive_n_agent` skill (`REPLACE_RETIRED=adaptive`) the worker is replaced all the same,
  unless its slot is the last one open or it was a replacement that retired within ten minutes of its
  kickoff.

A run whose pack sets `replace_retired='always'` (`REPLACE_RETIRED=always`; the rule of 1.5) does not ask: every
worker that retires is replaced until the end of the run, but for a replacement that retires within
`quick_retirement_seconds` of its kickoff (`QUICK_RETIREMENT_SECONDS`; 0, the default, replaces that one
too): its slot is closed (`unreplaced: "quick_retirement"`).

Retiring an account revokes its tokens, deactivates it in Gitea and in Mattermost and removes it from the
task's organization. Historical message and PR authorship remains intact. Where direct messages interrupt
(`DIRECT_MESSAGES=interrupt`), the slot's record then has what peers wrote to the account in its last ten
minutes, and what was posted with an `@` in the channels the administrator is in (`late_messages`), for the
slot's router, which takes from it what is for the worker: the last of it may have come when the account's own
connection to the chat was closed.

**The end of a run with a time limit.** In its last 15 minutes no session is refreshed
([`core/common/run_control.py`](../common/run_control.py)): a worker that retires then is not replaced
(`unreplaced: "refresh_cutoff"`), whatever it answered. A replacement admitted before that records its
admission time (`admitted_at_ms`); its session starts even if the bridge connects after it, and a retried
rotation wakes it instead of retiring it. A run without a time limit has no such cutoff.

**Termination** (the `adaptive_n_agent` skill): a skill marks the slot's current account (`terminating` in
its record, with the reason), then ends its session with a RETIRE on the board; when the board does not
take the RETIRE, the skill takes the mark back (`cancel`) and the worker goes on as before. The rotation
at the end of that generation retires the account without a replacement (`unreplaced: "terminated"`),
whatever the worker would have answered; nothing reopens the slot. A mark for an account the slot no
longer has, for a retired one, or while a rotation of the slot is under way (which replaces the account
anyway) is refused (`terminating: false`).

Direct messages to a retired account, and messages that mention one (but for a worker ID whose slot
another account holds, where a mention interrupts), are refused where the worker sends them: the notice
wrapper around its Mattermost tools ([`core/agent/mcp/notice_shim.cjs`](../agent/mcp/notice_shim.cjs))
answers `Account @<username> is retired. Try to address the issue yourself`. Nothing else is forwarded to
a replacement account than the last messages above.
