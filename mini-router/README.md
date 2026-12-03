# Per-worker event router

One TypeScript sidecar per worker connects Gitea/Mattermost activity to the
selected harness over ACP. Routing and retry are infrastructure behavior; agents
choose and coordinate their work through the shared services and prompts.

| Path | Purpose |
|---|---|
| [src/](src/) | Listeners, MySQL event store, serialized dispatcher and ACP client |
| [sql/](sql/) | Initial event, cursor, Mattermost and board database schemas |
| `mcp_notice_shim.cjs` | Agent-side MCP wrapper that appends urgent notices to tool results |
| `package.json`, `package-lock.json` | Runtime dependencies, locked versions and build/typecheck commands |
| `tsconfig.json` | Strict TypeScript settings; emits ES modules under `dist/` |
| `Dockerfile`, `.dockerignore` | Two-stage build with runtime code/dependencies only |

Listeners normalize activity into unified event messages and ingest them into
MySQL with per-agent deduplication. The dispatcher serializes turns, adds
unread board context, calls ACP and acknowledges the batch when the turn
finishes. Failed prompts retry with backoff. Startup reconciles completed turns
from durable receipts, retains uncertain deliveries for inspection and reconnects
to the saved native session when possible.

The MCP shim runs inside the agent, separately from the sidecar image. It
leases new direct-message posts and unread peer gists from the board service,
appends them to infrastructure `tools/call` results, then reports them shown.
The wrapper also enforces the shared MCP allowlist before advertising or
forwarding tools; it blocks unreviewed upstream additions by default.
Reviewed description overrides also remove instructions to call unavailable
tools while preserving their parameter schemas and results.
Group messages wait for a turn boundary. Delivered batches containing more than
32 group messages are saved as complete JSONL files in the worker/router shared
`home/group-messages/` directory, with the newest 32 kept inline.

For local development, use Node.js 20.10 or newer and run `npm ci`, then
`npm run typecheck` or `npm run build` in this folder. Docker builds supply
their own Node runtime. `npm test` builds `dist/` and runs the unit tests in
[test/](test/) with Node's built-in test runner. They cover listener
normalization, group-message backlogs, local WebSocket/ACP peers, and delivery
recovery against real receipt files and SQL stand-ins. They do not launch a
MySQL server. CI keeps the existing Node 22 check and separately exercises the
minimum supported Node version and `lts/*`.
[`tools/gen_compose_prod.py`](../tools/gen_compose_prod.py) supplies service
URLs, identity, database credentials and socket mounts. `/healthz` on port 8645
reports Gitea SSE connectivity.

## Runtime and event delivery

| Source | Responsibility |
|---|---|
| `src/main.ts` | Configuration, tokens, loop startup, retries and health endpoint |
| `src/state.ts` | Event states, deduplication, retry claims, cursors and session IDs |
| `src/dispatcher.ts` | Serialized delivery, shown-event reconciliation and board context |
| `src/delivery_receipts.ts` | Durable completed-turn evidence before DB acknowledgement |
| `src/acp_socket_channel.ts` | ACP handshake, session restoration and silence watchdog |
| `src/board_client.ts` | Board snapshots, read fallback and latest-own-gist lookup |
| `src/group_messages.ts` | Group-message classification and durable JSONL backlogs |
| `src/gitea_form_auth.ts` | Browser-form authentication and cached SSE cookies |
| `src/uem.ts`, `src/uem_render.ts` | Event shape and run-relative prompt summaries |
| `src/runtime.ts` | Error formatting and abort-aware delays |

Delivery follows `pending → sending → sent`. Failed attempts enter `failed`,
then `retrying` when due, with at most five recorded attempts. Interrupted
`sending` rows are reconciled as described below, not blindly returned to pending.
Retry backoff (1s, 5s, 30s, 120s) is measured on the router's monotonic clock,
so wall-clock jumps or a frozen clock cannot strand or hasten a retry. The
wall-clock `next_retry_at` is still persisted, but it cannot prove how much real
time has passed. So a router that did not record the failure itself (after a
restart, or when another router failed the row) waits one full backoff, and the
stored deadline only decides which due row goes first. A stored deadline further
ahead than one backoff is rebased, and a `retry clock` warning is logged.
Normal delivery and retries share one serialization chain. The ACP session ID is stored under
`acp_session_id:<harness>` in `agent_kv`; native rollouts remain in worker HOME.
`AGENSH_RUN_START_MS` aligns event timestamps across workers, otherwise router
startup supplies the time origin.

### Completion receipts and uncertain deliveries

Each claimed batch has a `delivery_id` (its stored `batch_id`) included in the
ACP prompt. Stable per-event `event_id` values remain in the payload. After ACP
reports a completed turn, the router atomically stores a completion receipt under
`home/group-messages/.delivery-receipts/`, the existing worker/router shared volume.
The receipt contains only its batch ID, exact event-row IDs and completion time.
The router acknowledges MySQL afterward and removes the receipt once that succeeds.

On POSIX, each record first seals the receipt directory and its visible ancestor
chain through the filesystem namespace root, even if those directories already
exist. This covers concurrent creators, repeated calls and retries after a failed
provisioning attempt without relying on an in-memory "already durable" cache.
The receipt file is then synced and renamed, and its containing directory synced
again before success. Provisioning errors propagate before a receipt is written;
a final post-rename sync error may leave readable evidence but does not report a
durable success. Windows retains file syncing only, without directory-durability
guarantees. This assumes a stable path during a write and does not validate the
host's backing-volume provisioning or physical crash/power-loss behavior.

On startup, a valid matching receipt lets the router acknowledge a completed batch
without prompting it again. Without matching evidence, the router cannot know
whether a turn or its tools executed. Such rows remain durable as `failed`, with
`next_retry_at = NULL` and a `last_error` beginning
`delivery outcome uncertain after restart;`. Startup emits an error naming the
number held; the event-store failed count also includes these rows. The automatic
retry sweeper does not select them. This applies to interrupted rows left by older
versions without receipts too. A crash after DB acknowledgement but before receipt
deletion can leave a harmless stale receipt until profile cleanup.

This is not exactly-once execution of external side effects. An explicit ACP
failure still follows the existing bounded retry policy; tools may already have
acted before that failure. Event IDs support correlation/idempotency where the
receiving tool implements it, but a delivery ID by itself does not make tool calls
idempotent. Inspect the native session transcript and actual repository/service
outcome before replaying anything uncertain.

For operator reconciliation, first preserve the event rows, receipt and relevant
transcript as evidence. Using an authorized database session, bind the exact worker
and reviewed batch, then inspect/lock only those uncertain rows:

```sql
SET @agent = 'example-worker';
SET @batch = '<reviewed-delivery-uuid>';
START TRANSACTION;
SELECT id, batch_id, payload, last_error FROM events
WHERE agent = @agent AND batch_id = @batch AND state = 'failed'
  AND next_retry_at IS NULL
  AND last_error LIKE 'delivery outcome uncertain after restart;%'
FOR UPDATE;
```

Only if completion is independently confirmed, mark those rows sent:

```sql
UPDATE events SET state = 'sent', sent_at = UNIX_TIMESTAMP(NOW(3)) * 1000,
  last_error = 'operator confirmed completion'
WHERE agent = @agent AND batch_id = @batch AND state = 'failed'
  AND next_retry_at IS NULL
  AND last_error LIKE 'delivery outcome uncertain after restart;%';
COMMIT;
```

Alternatively, only if execution is confirmed absent or replay is known safe,
return the same inspected rows to normal pending dispatch:

```sql
UPDATE events SET state = 'pending', last_error = 'operator verified safe replay'
WHERE agent = @agent AND batch_id = @batch AND state = 'failed'
  AND next_retry_at IS NULL
  AND last_error LIKE 'delivery outcome uncertain after restart;%';
COMMIT;
```

Choose one verified outcome, not both. If the result cannot be established, use
`ROLLBACK` and leave the rows held. Do not reset other workers or automatically
replay all failed rows. Retrying retains the attempt history.

### Rolling back to a router without receipts

Routers that predate completion receipts reset every `sending` row to `pending` on
startup. They ignore receipts, so a completed batch whose DB acknowledgement was
lost would be replayed. Before starting such a version for a worker:

1. Stop the router.
2. Start the current router once and wait for its startup recovery to finish. This
   pass turns `sending` rows into `sent` (receipt matched) or held `failed` rows
   with `next_retry_at = NULL`, which older retry sweeps do not select. Then stop it.
3. Confirm nothing is left in flight, and roll back only if this returns `0`:

```sql
SELECT COUNT(*) FROM events WHERE agent = 'example-worker' AND state = 'sending';
```

If the count is not zero, do not start the older router; repeat step 2 or
reconcile the rows as described above.

### Connection deadlines

`ACP_INIT_TIMEOUT_MS` (default 60000) bounds the complete dial, initialize, session
load/create and session-store sequence, not just initialization. A timed-out setup
closes its socket; late callbacks cannot publish a connection, and conditional
session-ID writes cannot overwrite a subsequently stored session. Opaque storage
operations may still finish late, so their conditional-write result is checked.
Reconnect backoff is abort-aware and does not sleep after the last exhausted attempt.

`MATTERMOST_WS_HANDSHAKE_MS` (default 15000) bounds HTTP/WebSocket upgrade.
`MATTERMOST_WS_LIVENESS_MS` (default 60000) requires received pong or application
traffic after connection. Both are positive finite milliseconds. The router closes
an expired connection and enters its normal reconnect loop.

Gitea listeners under `src/listeners/gitea/` use cookie-authenticated
`/user/events` SSE as a wakeup for token-authenticated notification fetches.
A fetch keeps one `since` bound across up to 20 pages of 50 items, persists
the cursor after ingestion and retains wakeups received during a fetch.

Mattermost listeners under `src/listeners/mattermost/` combine WebSocket
events with staggered REST catch-up. New DM summaries preserve their complete
bodies on one line. Channel/group summaries cap the body at 200 characters,
while raw events retain full text. Edits, deletions and reactions wait for a
queued turn. Self-authored and system posts are filtered when identity is known.
The catch-up cursor is a Mattermost server timestamp. It is persisted in `cursors`
(source `mattermost`), so restarts and outages of any length resume from it. Each
catch-up re-reads one minute before the cursor, and event-ID deduplication absorbs
the repeats. This keeps posts that share the cursor's millisecond or commit late. On
a first start with no stored cursor, catch-up looks back `MATTERMOST_CATCHUP_LOOKBACK_MS`
(default ten minutes) from the server's HTTP `Date`, not the router's clock. The
lower bound stays pinned across a failed poll. The cursor advances, in memory and then
durably, only after eligible posts across the whole catch-up operation are durably
ingested (or intentionally filtered). Mattermost answers `since` with at most 1000
posts and no way to page further, so a capped channel is re-read newest first in
pages of 200 until a page reaches back past the window. That walk finds new posts by
creation time; edits to much older posts inside such a burst can be missed. Cached channels
are reused, and REST catch-up does not replay reaction/deletion events.
Both listeners reconnect with backoff and use stable event IDs for deduplication.

With `EVENT_CONTEXT=inline` (packs with `[team] event_context = "inline"`),
summaries carry the context a worker would otherwise fetch first. A Gitea event
adds the latest comment's author and its first 200 characters (or the issue or
PR body's, for a new subject), with the comment id; longer text is cut and the
summary names the API path that returns it. A Mattermost reply names its thread
and the author and opening of the post that started it; a channel post longer
than the summary limit names its post id. `HUMAN_USERNAME` marks the product
owner's DMs, mentions and comments urgent, reusing the same comment read.

## Database schema

MySQL mounts `sql/` at `/docker-entrypoint-initdb.d` and runs the numbered files
when initializing an empty data directory:

| File | Purpose |
|---|---|
| `sql/01_events_schema.sql` | Event rows, retry indexes and source cursors |
| `sql/02_mattermost_db.sql` | Mattermost database and application-user grants |
| `sql/03_board_schema.sql` | Board gists, work labels, claim expiry and full details |

`EventStore.ensureSchema()` also creates `agent_kv` and upgrades the batch/state
index under a database lock. The board service applies compatibility columns
and creates notice leases, shown-event records and board cursors at startup.
Editing a seed file alone does not migrate an existing database.
