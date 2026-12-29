# Per-worker event router

One TypeScript process per worker connects Gitea/Mattermost activity to the
worker's harness over ACP: the launcher starts it beside the worker's bridge
(`agensh/team.py`), with the Node `install.sh` installed. Routing and retry are infrastructure behavior; agents
choose and coordinate their work through the shared services and prompts.

| Path | Purpose |
|---|---|
| [src/](src/) | Listeners, the event store (the task's SQLite database), serialized dispatcher and ACP client |
| `package.json`, `package-lock.json` | Runtime dependencies, locked versions and build/typecheck commands |
| `tsconfig.json` | Strict TypeScript settings; emits ES modules under `dist/` |

Listeners normalize activity into unified event messages and ingest them into
the task's database with per-agent deduplication. The dispatcher serializes turns, adds
unread board context, calls ACP and acknowledges the batch when the turn
finishes. Failed prompts retry with backoff, except a prompt the agent had
already started on: its batch is acknowledged and the reloaded session is told
to continue, so a reset never replays events. Startup reconciles completed turns
from durable receipts and delivers uncertain ones again with a notice (below). A
router restart continues the open
worker generation. A session's first prompt is its kickoff (below). Team generation changes clear both
ordinary and fast-notice queues, retaining terminal audit rows. Nothing is
replayed: what a fresh worker should be told again is for a
[skill](../../skills/README.md) to decide (`@config.on('session.begin')`). When the
slot's account changes, the router exits and the launcher starts it again with the
new account's credentials; when the slot is closed (its worker retired with nothing
left to do, or was terminated), it exits and is not started again. ACP opens a fresh conversation and fetches the complete
recent board after ONBOARD; it does not restore an ended worker's conversation.

A turn lasts as long as the agent works: the router sets no limit on a quiet
one. Ending a turn that has gone silent is a skill's job
(the `silence_watchdog` skill, [`skills/library/silence_watchdog.py`](../../skills/library/silence_watchdog.py)), done through the worker's bridge. What a
skill tells a worker (`ctx.dm(...)`) is a `system` event in the worker's queue,
put there by the board service: the dispatcher delivers it at a turn boundary,
or as the worker's next prompt when the skill asks for one, and the shim shows
it during a turn.

The MCP shim ([`core/agent/mcp/notice_shim.cjs`](../agent/mcp/notice_shim.cjs))
runs inside the worker's harness session, around each of its MCP servers. It
leases new direct-message posts, the harness's notices and unread peer gists
from the board service,
adds them to infrastructure `tools/call` results as a text block of their own, then reports them shown.
The wrapper also enforces the shared MCP allowlist before advertising or
forwarding tools; it blocks unreviewed upstream additions by default.
Reviewed description overrides also remove instructions to call unavailable
tools while preserving their parameter schemas. Results reach the harness as
text only, with no output schema declared, so that the notices added to them
are what every harness shows the model; only what was put there is reported
shown.
Group messages wait for a turn boundary. Delivered batches containing more than
32 group messages are saved as complete JSONL files in the worker's
`state/group-messages/` directory (`GROUP_MESSAGE_DIR`), with the newest 32 kept inline.

`install.sh` builds the router (`npm ci`, `npm run build`) with the Node it installs.
For local development, use Node.js 22.13 or newer (the event store is `node:sqlite`)
and run `npm ci`, then `npm run build` (or `npm run typecheck`) in this folder; CI
builds on Node 22 and `lts/*`. The launcher supplies the services' addresses, the
worker's socket and the task's database. `/healthz`, when the router is given a port
(`MINI_ROUTER_PORT`; the launcher gives it none), says whether Gitea's event feed is open.
SIGTERM stops the router at once, also while it is starting, with exit status 0; it
also exits with status 0 when its slot's account changed or the slot is closed; a
loop that ends on its own is fatal (exit status 1).

### The kickoff comes first

A session that has had no prompt yet gets its kickoff first and alone: the
direct message with the user's request that the launcher sends each worker (for a
replacement account, the wake post the identity service recorded). Everything
else that arrives before it is held: channel posts, Gitea events and the
harness's notices follow as the next prompt, in arrival order. `KICKOFF_SENDER`
(the launcher sets the Mattermost administrator, who posts every kickoff) names the
account whose direct message is the kickoff; without it any direct message is.
The wait is bounded by `KICKOFF_WAIT_MS` (default 300000, counted from the
account's queue reset, so restarts do not extend it; `0` turns the rule off):
when it runs out the router logs `no kickoff arrived within 300s; delivering
queued events without it` and delivers what is queued. A kickoff whose delivery
failed is still the first prompt: the queue stays held while it waits for its
retry, whatever the wait, also when the router was started again after the wait
was over. It is never given up as other events are after their
attempts: without it the session has no task, so it is tried again every two
minutes for as long as it takes. The retry sweep keeps to the same order: an
event it tries again waits while the kickoff is still to come, so that no retried
event becomes the session's first prompt. Events are claimed for a prompt only once the worker's
socket answers, so a worker that cannot be reached yet does not use up their
attempts.

### Messages that interrupt

A message from the user to the whole team interrupts every worker (`agensh tell`), and
with `DIRECT_MESSAGES=interrupt`, which the agensh skill's pack and the benchmarks' set, a new direct
message from another worker or the user interrupts its reader, and a new post in a channel each
worker that it mentions. The first is a post by
the Mattermost administrator (`KICKOFF_SENDER`) with the prop `agensh_tell`; anybody
else's with that prop is a chat message like any other. A worker is mentioned by the
account that holds its slot, by the slot's name, or with `@all`, `@channel` or `@here`,
as the chat finds mentions (not in code or in a link, nor where a longer name begins),
but not in a quoted block. The message may be a worker's or the user's own, who writes as the
administrator; what the run posts as the administrator, the kickoffs and a skill's posts, has the
prop `agensh_run` and interrupts nobody. Nor do other posts, edits and
reactions. A message that interrupts:

- **ends the turn** that is running with `session/cancel`, whose `_meta`
  (`agensh.promptFollows`) says that a prompt comes at once: the adapters can so end the
  turn alone, and not what the agent has in the background. When the turn has not ended
  after `ACP_INTERRUPT_GRACE_SECONDS` (60, the bridge's own limit), the router closes the
  connection and loads the session again. `session/cancel` also goes before the message's
  prompt, for a turn that the harness began by itself; the adapters say when there is one
  (`_agensh/agents`);
- **begins the next one,** in the same session, as it was written and before what else is
  queued. The board never shows it in a tool result. All that wait share the prompt. A
  worker that is in no turn gets a peer's message as any event, the first of its batch.
  A post that is a reply says which thread it is in, and how that began;
- **brings what was said before it.** What was posted in its channel before a mention, and
  still waits, comes in the same prompt, as events before it. When that is more than 32
  posts, a file has them, as with any batch (above); a mention itself is always shown;
- **comes in its place.** The user's and the peers' are one sequence, in the order they were
  posted in (`posted_at`), whatever the order they arrived in: a message waits a quarter of a
  second for an older one that is still on its way, and for the chat's catch-up after a
  connection, which then does not wait for its turn (a minute at most). The kickoff alone
  goes before them, in the same prompt. The prop `agensh_tell` holds the line under which
  later kickoffs carry the user's message: a worker whose kickoff has it is not sent it again;
- **is not lost,** and rather comes twice. It counts as delivered (`sent_at`) when the
  harness has the prompt in the session's conversation: with the prompt's first update, or
  with that of the next prompt when it was cancelled before and the adapter answers that
  the harness keeps it (`_meta`, `agensh.kept`); without that answer it is given again, before
  the newer one. When the prompt fails, it is tried again, however often, and all else
  waits behind it. A router that is started again gives what had not been delivered, and
  resumes a turn that a message had begun instead of repeating the message.

A `retire` is refused while a message waits (the board, `POST /board/{board}/note`). What
comes after it goes to the slot's next account, with what the last one's router had not
heard of (`late_messages` of the identity service). When the slot is closed, the router
gives the senders of what nobody read a notice (`message_not_read`), also when it is
started for a slot that was closed without it; the user has a reply in the chat, which the
identity service posts.

The other events of a turn that was ended count as delivered in the same way.

## Runtime and event delivery

| Source | Responsibility |
|---|---|
| `src/main.ts` | Configuration, tokens, loop startup, retries and health endpoint |
| `src/state.ts` | Event states, deduplication, retry claims, cursors and generation queue resets |
| `src/dispatcher.ts` | Serialized delivery, shown-event reconciliation and board context |
| `src/delivery_receipts.ts` | Durable completed-turn evidence before DB acknowledgement |
| `src/acp_socket_channel.ts` | Fresh ACP sessions and lifecycle/recovery detection |
| `src/board_client.ts` | Board snapshots and read fallback, each given 30 seconds: a board that does not answer delays a prompt by a minute at most, and the prompt then says so |
| `src/group_messages.ts` | Group-message classification and durable JSONL backlogs |
| `src/gitea_form_auth.ts` | Browser-form authentication and the cached session cookie of Gitea's event feed |
| `src/uem.ts`, `src/uem_render.ts` | Event shape and run-relative prompt summaries |
| `src/runtime.ts` | Error formatting, abort-aware delays and the retry schedule for failed reads |

Delivery follows `pending → sending → sent`. Failed attempts enter `failed`,
then `retrying` when due, with at most five recorded attempts (a session's
kickoff apart, above). A turn that was interrupted after the agent had begun on
it is resumed with a notice instead; when the resumption fails as well, it is
tried again after 5 seconds, then after twice as long each time, up to 5
minutes, and at once when a new event arrives (the wait is not spent holding the
session: retries of other events and a generation's end are handled meanwhile): a harness that fails every
prompt (a usage limit, a login that ran out) is not prompted every few seconds
for ever, and the launcher ends a team that only fails
(`agensh start --stall-minutes`). The notice a prompt began with, and the turn
that was to be resumed, stay for the next prompt when the prompt never reached
the agent. Interrupted
`sending` rows are reconciled as described below, not blindly returned to
`pending`. Retry backoff (1s, 5s, 30s, 120s) is measured on the router's
monotonic clock, so wall-clock jumps or a frozen clock cannot strand or hasten
a retry. The wall-clock `next_retry_at` is still persisted, but it cannot prove
how much real time has passed. So a router that did not record the failure
itself (after a restart, or when another router failed the row) waits one full
backoff, and the stored deadline only decides which due row goes first. A
stored deadline further ahead than one backoff is rebased, and a `retry clock`
warning is logged. Normal delivery and retries share one serialization chain. Each
worker generation's ACP session ID is stored under `acp_session:<turn_id>` in
`agent_kv`, so a reconnect reloads that conversation; if the harness cannot
reload it, a new session starts with a notice to re-read the task. That is told
from what the harness says (`isMissingSessionError`: a session it does not know,
or whose record was cut short as the session began), in answer to the load or,
for Claude Code, to the first prompt after it; after any other failure the same
session is tried again. Ended
generations are never reloaded: generation markers bind retirement to the
originating session, and a copy of the harness's own session record is archived
with each generation.
`AGENSH_RUN_START_MS` aligns event timestamps across workers, otherwise router
startup supplies the time origin.

### Completion receipts and uncertain deliveries

Each claimed batch has a `delivery_id` (its stored `batch_id`) included in the
ACP prompt. Stable per-event `event_id` values remain in the payload. After ACP
reports a completed turn, the router atomically stores a completion receipt under
`<GROUP_MESSAGE_DIR>/.delivery-receipts/`. The receipt contains only its batch ID,
exact event-row IDs and completion time. The router acknowledges the batch in the
database afterward and removes the receipt once that succeeds.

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

On startup, a valid matching receipt lets the router acknowledge a completed
batch without prompting it again. Without matching evidence, the router cannot
know whether a turn or its tools executed. Such rows are delivered again at
once, before anything newer (their `last_error` begins `delivery outcome uncertain
after restart;`), and the prompt that carries them begins with a notice that they
may already have been handled. Everything else the router does starts beside that
delivery, which lasts as long as the worker's turn: what arrives meanwhile is
taken in as in any other turn. An attempt that was cut off so is not a row's last: a row that had
used its attempts up is delivered once more. A kickoff among them is still the
session's first prompt: a session counts as started only once a prompt was
delivered.

### Connection deadlines

`ACP_INIT_TIMEOUT_MS` (default 60000) bounds the complete dial, initialize,
session load/create and session-store sequence, not just initialization. A
timed-out setup closes its socket; late callbacks cannot publish a connection,
and conditional session-ID writes cannot overwrite a subsequently stored
session. Opaque storage operations may still finish late, so their
conditional-write result is checked. Reconnect backoff is abort-aware and does
not sleep after the last exhausted attempt.

`MATTERMOST_WS_HANDSHAKE_MS` (default 15000) bounds HTTP/WebSocket upgrade.
`MATTERMOST_WS_LIVENESS_MS` (default 60000) requires received pong or
application traffic after connection. Both are positive finite milliseconds. The
router closes an expired connection and enters its normal reconnect loop.

Gitea listeners under `src/listeners/gitea/` use Gitea's cookie-authenticated
event feed as a wakeup for token-authenticated notification fetches: the
WebSocket `/-/ws` of Gitea 28 and later, the SSE stream `/user/events` of those
before it. A fetch also runs on every (re)connection of the feed, every minute whatever
the feed does (a Gitea whose feed the router cannot open, because it has no
password sign-in, say, still gives the worker its events), and one that fails is
repeated after 1, 2, 5, 15 and then every 30 seconds without waiting for another
wakeup. The sign-in sends Gitea's CSRF token when Gitea gives one in a cookie
(1.25 and before) and none otherwise (1.26 and later). A fetch keeps one `since` bound across up to 20 pages of 50 items, persists
the cursor after ingestion and retains wakeups received during a fetch.

Mattermost listeners under `src/listeners/mattermost/` combine WebSocket
events with staggered REST catch-up (a catch-up waits a random moment, up to
`MATTERMOST_CATCHUP_STAGGER_MS`, so that a large team's routers do not all read at
once; the launcher sets a quarter of a second for each worker, up to the default 30
seconds). DM and channel/group summaries preserve their
complete bodies on one line, so long notices arrive whole (a kickoff is as it was written where messages
interrupt); raw events retain the
original text, and a message that interrupts is shown as it was written. Edits, deletions and reactions wait for a
queued turn; live ones name their author and channel as far as the last
catch-up learned them. Live events are stored in the order they came, and one
that cannot be stored brings a catch-up. Self-authored (by name or by user ID)
and system posts are filtered; a catch-up that cannot
learn the router's own user ID fails and is repeated. A catch-up passes over
deleted posts and older posts whose only change is their thread's (a reply, a
reaction), and reports a post written before its window and edited in it as an
edit. A catch-up that fails, or
that could not store a post, is repeated on the same schedule as a Gitea fetch
until it completes. It collects the posts of all channels first and queues them
oldest first, with senders as `@username`, as live events have them.
The catch-up cursor is a Mattermost server timestamp. It is persisted in
`cursors` (source `mattermost`), so restarts and outages of any length resume
from it. Each catch-up re-reads one minute before the cursor, and event-ID
deduplication absorbs the repeats. This keeps posts that share the cursor's
millisecond or commit late. On a first start with no stored cursor, catch-up
looks back `MATTERMOST_CATCHUP_LOOKBACK_MS` (default ten minutes; the launcher gives
the time since the run's start, whose chat is new) from the server's HTTP `Date`, not the router's clock. The lower bound stays pinned
across a failed poll. The cursor advances, in memory and then durably, only
after eligible posts across the whole catch-up operation are durably ingested
(or intentionally filtered). Mattermost answers `since` with at most 1000 posts
and no way to page further, so a capped channel is re-read newest first in pages
of 200 until a page reaches back past the window. That walk finds new posts by
creation time; edits to much older posts inside such a burst can be missed.
The channel list is read on every catch-up, so a direct-message channel opened
later is recovered too. REST catch-up does not replay reaction/deletion events.
Both listeners reconnect with backoff, which starts over after a connection that lasted 30 seconds, and use
stable event IDs for deduplication.

## Configuration

The launcher (`agensh/team.py`) sets these; the defaults are the router's.

| Variable | Meaning |
|---|---|
| `AGENT_NAME` | The worker slot the router serves (required) |
| `GITEA_HOST`, `MATTERMOST_HOST` | The services' URLs (`GITEA_HOST` required; without `MATTERMOST_HOST` there is no chat listener and no kickoff wait) |
| `AGENSH_DB_PATH` | The event store: the task's SQLite database, which the board shares (required) |
| `SECRET_SERVICE_URL`, `SECRET_SERVICE_INTERNAL_AUTH` | The identity service and its internal credential (required) |
| `BOARD_SERVICE_URL`, `BOARD_IDS`, `BOARD_TOKEN` | The shared board, the boards the worker reads, and the run's token, with which the board is asked |
| `ACP_SOCKET_PATH` | The worker's ACP socket (required) |
| `AGENT_WORKSPACE` | The worker's checkout, as the ACP session's `cwd` (required) |
| `GROUP_MESSAGE_DIR` | Where long group-message batches and delivery receipts are kept (required) |
| `TASK_BRIEF_FILE` | Where the kickoff's request is recorded: a session that could not be reloaded is told to read it again |
| `TASK_ISSUE` | The number of the task's issue, in a run that has the task as one (`task_issue` in its pack's setup): such a session is told to read that |
| `MINI_ROUTER_HOST`, `MINI_ROUTER_PORT` | The health endpoint's address (default `127.0.0.1`) and port (default 0, a free one; `off`: none) |
| `RETRY_SWEEP_MS` | How often failed deliveries are looked at (default 30000, at least 100) |
| `KICKOFF_WAIT_MS`, `KICKOFF_SENDER` | How long a fresh session waits for its kickoff, and who sends kickoffs (above) |
| `DIRECT_MESSAGES` | `interrupt`: a peer's direct message, or a post that mentions the worker, ends its turn (above); otherwise the first is shown in a tool result, and the second waits for the turn's end |
| `ACP_INTERRUPT_GRACE_SECONDS` | How long a turn that is ended for a message may take to end (default 60) |
| `HUMAN_USERNAME` | The product owner: their direct messages, their posts that mention the worker (by its slot, its current account, `@all`, `@channel` or `@here`), and their Gitea comments that a notification is about are urgent |
| `EVENT_CONTEXT` | `inline`: Gitea events carry the latest comment's author and opening text, and replies their thread's start |
| `AGENSH_RUN_START_MS` | The run's start, for event times relative to it |
| `ACP_INIT_TIMEOUT_MS`, `MATTERMOST_WS_HANDSHAKE_MS`, `MATTERMOST_WS_LIVENESS_MS`, `MATTERMOST_CATCHUP_LOOKBACK_MS`, `MATTERMOST_CATCHUP_STAGGER_MS` | Connection deadlines, the first catch-up's window and the catch-up stagger (above) |
| `ACP_LOG_CHUNKS` | `1`: log the size of every chunk the worker's socket sends (never its content) |

A tick that fails (the database, or a rotation the identity service refuses, whose
answer is logged) is tried again after 1 second, doubling up to a minute. What the
router prints is the worker's `<run>/logs/<worker>.router.log`.

## Database schema

The tables are defined in [`core/board-service/schema.sql`](../board-service/schema.sql):
the router's (event rows with their retry indexes, source cursors and the per-agent
key/value table) and the board's (gists, notice leases, shown-event records and
board cursors), in the task's one SQLite file, which the routers open with
`node:sqlite` in WAL mode. The board service, which starts before any router,
applies the whole file; `EventStore.ensureSchema()` repeats the router's three
tables with `IF NOT EXISTS`. A write that finds the database busy waits for it (up
to 30 seconds). The router's rows are a run's: the launcher empties them when a run
of the task begins.
