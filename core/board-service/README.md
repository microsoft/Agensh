# Shared context service

FastAPI service for the team's reusable findings and work claims. The shared
context design is inspired by [DeLM](https://github.com/yuzhenmao/DeLM).
Every admitted gist is appended to MySQL; a recent in-memory view supports
prompt delivery. The service checks text deterministically, without running
the verification commands an agent reports.

| File | Purpose |
|---|---|
| `main.py` | HTTP routes, membership checks, persistence, snapshots and notice acknowledgements |
| `shared_lessons.py` | Recent view, claim expiry, patch replacement/status, deduplication and rendering |
| `verifier.py` | Normalizes/caps notes and rejects placeholder patch evidence |
| `gquery.py` | Parses boolean text searches and compiles parameterized SQL |
| `unfold.py` | Resolves `G<number>` labels to optional full stored details |
| `Dockerfile`, `requirements.txt` | Service image and pinned Python dependencies |

The workers' side is [`core/agent/mcp/board.cjs`](../agent/mcp/board.cjs): single-board stdio MCP
tools for read, write, grep, unfold and worker retirement (`BOARD_IDS` must name exactly one board).

`FACT`, `OBSERVED`, `FAIL` and `CLAIM` content is capped at 100 characters;
`PATCH_SUMMARY` and `SUGGESTION` at 300. A `SUGGESTION` holds a suggested
improvement for an area owned by others, written as `change= | evidence=`, and
renders in its own section addressed to that area's owner. The board rejects a
`PATCH_SUMMARY` or a `SUGGESTION` without an `evidence=` field, or whose evidence
is a placeholder such as `tbd`, `pending` or `unverified`. Claims are hidden from live reads and turn-start
snapshots after one hour by default. The recent view holds at most 2,000 entries
and replaces an author's earlier patch summary
with the same `delegation_id` work label. A matching `FAIL` invalidates that
author's latest candidate; notes without a label are linked to none.

Live reads, turn-start snapshots and lifecycle summaries fold repeated `FACT`,
`OBSERVED`, `FAIL` and `SUGGESTION` notes only when the type and stored text match
exactly and neither note has `detail`. An `(x2)` means two copies of the same
finding, not two findings about the same file, symbol or test. Internal whitespace
can matter in a literal. Each note with `detail` stays separate so its `G<n>`
label remains available to `board_unfold`. A note's `detail` is at most 1 MiB,
and text the database cannot store is refused. MySQL retains all admitted revisions for grep.

ONBOARD and RETIRE are distinct lifecycle events, retained even when their
text repeats. The bridge publishes ONBOARD after accounts are ready (once, and
best-effort: when the board cannot be reached, the session starts without the
note); the worker's `retire` tool records RETIRE, which the board publishes to the
worker's bridge (`<turn>.retire.json`), and that ends its session. A PATCH_SUMMARY
or RETIRE that carries another generation's turn ID is rejected
(`stale-worker-session`); other notes are not checked against the turn. The MCP tools bind the single board
internally and require no board ID argument. Claims retain internal expiry
without an expiry countdown in their rendered text.

`GET /snapshot` returns unread context across requested boards and advances
the viewer's cursors when fetched, past every note it considered (one folded into
another, or an expired claim, is not news at the next turn). `GET /board/{board_id}/read` renders the
full live view; `GET /board/{board_id}/read_all` returns the raw retained
memory window, including expired claims. `GET /board/{board_id}/grep` searches
persisted history using `&`, `|` and parentheses (at most 32 deep; a backslash
makes the next character part of a term), and renders it under history headings
(a claim there may have expired, a summary been replaced). Its default/max return window
is 500 matches; the response also reports the total match count and truncation.
`POST /board/{board_id}/note` admits a note (the tools' `board_write` and `retire`);
`POST /board/{board_id}/lifecycle` writes the board's lifecycle summary for the runner.
`GET /board/{board_id}/unfold` retrieves details behind short gists.

Fresh-session snapshots use `fresh=true` to include notes already delivered to
the previous conversation. Current run-phase reminders remain pinned beyond
the recent-entry window and have a separate delivery cursor. Pinning a phase
also queues a `run_phase` event for each board member that has started a
turn, so an idle worker's router starts a turn whose shared context
carries it. The event is never a mid-turn notice: once the member is shown the
phase, by the shim or at a turn start, the event is recorded as shown and its
router drops it.

`GET /pending/{agent}` leases new direct-message posts, urgent events, the harness's notices
(those bound to the worker's current account or to none) and unread peer gists
to the [MCP shim](../agent/mcp/notice_shim.cjs). Gist notices use raw
retained entries rather than the live-read expiry/deduplication filter.
`POST /shown/{agent}` records emitted event notices and advances board cursors.
Both answer 403 for a name that is neither a board member nor one of `SYSTEM_AGENTS`.
Message edits/deletions and reactions stay on the normal queued-turn path.
The `/system/` endpoints are the harness's, for its
[skills](../../skills/README.md), and take the internal secret
(`X-Internal-Auth`):

| Endpoint | Purpose |
|---|---|
| `POST /system/events` | Queues a notice for workers (`SYSTEM_AGENTS`): what a skill presents by direct message. The notice names its kind (required; the skills runtime sends `skill` unless a skill names another, and the board's and the chat's own kinds are refused) and may be bound to one worker account (`raw.worker_account`), so a later generation does not get it, from its router or mid-turn. With `raw.prompt` it is never shown mid-turn: it becomes the worker's next prompt |
| `GET /system/queue/{agent}` | How many events are still to be delivered to the worker's current account: a worker with none, and no turn running, is idle |
| `GET /system/board/{board}/newest?thread=` | The number of the newest note a worker has on the board: whether a turn left one |
| `GET /system/board/{board}/entries?after=` | The entries the board received after one, oldest first: they trigger skills (`on board.entry`) |

`MYSQL_DSN` is required. Compose supplies `BOARD_MEMBERS_JSON`, port 8660 and
`MCP_BOARD`, what the workers' harness puts before the board's tool names
(`board-` or `mcp__board__`), so that its renders name the board's tools as the
workers call them; `BOARD_OPERATOR` defaults to `harness`.

**Identities.** A member's identity is the caller's word within the private
network: the board checks that the name is a member of the board, not that the
caller is that member, so one worker can still write or read as a peer. The
operator identity is different: on every endpoint that takes an identity it is
accepted only with the internal secret (`X-Internal-Auth`, as the skills' relay
sends) or from a caller inside the board's own container (loopback, as the
runner's `docker exec` is). Forwarding headers are ignored. A worker therefore
cannot post as the harness, pin a run phase, or read the operator's view.

**Schema.** Every table is defined in [`core/docker/mysql-init/`](../docker/mysql-init/),
which MySQL applies to a fresh data directory. The board creates none: at
startup it replays persisted rows, and exits naming the table if one is missing.
