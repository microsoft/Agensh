# Shared context service

FastAPI service for the team's reusable findings and work claims. The shared
context design is inspired by [DeLM](https://github.com/yuzhenmao/DeLM).
Every admitted gist is appended to the task's SQLite database; a recent in-memory
view supports prompt delivery. The database is the task's, not the run's: a task
that is continued starts with the notes its earlier runs left, and a new task
with an empty file. The service checks text deterministically, without running
the verification commands an agent reports.

| File | Purpose |
|---|---|
| `main.py` | HTTP routes, membership checks, persistence, snapshots and notice acknowledgements |
| `shared_lessons.py` | Recent view, which claims stand, the replacement and status of update summaries, deduplication and rendering |
| `verifier.py` | Normalizes notes, refuses the ones that are too long and rejects placeholder evidence |
| `gquery.py` | Parses boolean text searches and compiles parameterized SQL |
| `unfold.py` | Resolves `G<number>` labels to optional full stored details |
| `store.py`, `schema.sql` | The task's database: one SQLite file (WAL), shared with the workers' routers, and its tables |
| `requirements.txt` | Pinned Python dependencies (`install.sh` installs them into the skill's own Python) |

With the packages in `requirements.txt` installed, run `python -m unittest discover -s tests` from this directory.

The workers' side is [`core/agent/mcp/board.cjs`](../agent/mcp/board.cjs): single-board stdio MCP
tools for read, write, grep, unfold, the change and deletion of notes, and worker retirement (`BOARD_IDS` must name exactly one board).

`FACT`, `OBSERVED`, `FAIL` and `CLAIM` content is capped at 100 characters;
`UPDATE_SUMMARY` and `SUGGESTION` at 300. A worker's note that is longer is
refused, with its length and the limit: stored cut, it would say something else
than was written (a statement without its condition, a summary without its
evidence). The harness's own notes (a skill's, also one it writes in a worker's
name) are stored up to the limit. A `SUGGESTION` holds a suggested
improvement for an area owned by others, written as `change= | evidence=`, and
renders in its own section addressed to that area's owner. The board rejects an
`UPDATE_SUMMARY` or a `SUGGESTION` without an `evidence=` field, or whose evidence
is a placeholder such as `tbd`, `pending` or `unverified`: a check of the note's form, which verifies
nothing the note says. An agent has one claim that stands, its newest: it is
shown until its author claims something else (or changes an earlier claim of its own), retires, is
removed or cannot go on, or until the run ends (`BOARD_RUN_START_MS`), and however long that is. An
`UPDATE_SUMMARY` does not end it, for work often goes on after one. The claims that stand no more are
hidden from live reads and turn-start snapshots, and a search still finds them. With
`BOARD_CLAIM_TTL_SECONDS` set, each claim
is shown for so long, and an agent's several beside each other. The recent view holds at most 2,000 entries, from which the
oldest go first but for the claims that stand,
and replaces an author's earlier update summary
with the same `delegation_id` work label. A matching `FAIL` invalidates that
author's latest candidate; notes without a label are linked to none. The author is
the agent that holds the slot, not the slot: the worker that takes a retired one's
place (after its `ONBOARD`, or the other's `RETIRE`) and the workers of a later run
of the task write summaries of their own, and neither replace nor invalidate an
earlier holder's under the same label. Two notes
are folded into one (`(x2)`) when their text is the same to the letter and neither
has a `detail` (whose label a reader needs to unfold it), and only then: two
notes about one place are two findings, and the later is often the one that
corrects the earlier. A note's `detail` is at most 1 MiB, and
text the database cannot store is refused. The database retains all admitted revisions for grep.

**Changing and deleting notes.** Where the run's pack has it so (`config.setup(board_edits=True)`, as the
agensh skill's has; `BOARD_EDITS=true`), the workers have two more tools, `board_edit` and `board_delete`, and
every note is shown with its label (`[G34 worker/FACT +5.0m] ...`), by which they name it. Any agent changes
any agent's note, with two exceptions, which are refused with a sentence: what the system wrote (ONBOARD,
RETIRE, the harness's notes, a pinned run phase), and a CLAIM whose author still holds its slot, which its
author alone changes. No agent makes another's note a CLAIM. What is new of a note passes the checks of a new
one. A changed note has a new label and stays in its place, as its author's, with who changed it; the change
reaches everybody else as a new note does, and names the version the reader knows (`in place of G34`). That a
note was deleted is told, in one line and once, to those who have read it or wrote it. All views show a note
as it is now, `grep` included, and `unfold` says of an old label what became of it. A change to a note that
somebody has changed or deleted meanwhile is refused, and the answer says what it is now. A claim that its
author changes is its one claim from then on; one whose author has left stays nobody's. Editing a previous
holder's claim leaves the current worker's claim in that slot intact. A summary that is changed is still
its author's on that work, and a `FAIL` that is deleted, or made another kind of note, strikes it no more.

The record stays: a change is a row of its own in `board_gists`, with the row it takes the place of
(`replaces`), who made it (`changed_by`) and when (`changed_at`); a deletion is one of the type `DELETED`, with
its reason as the content. A database of an earlier version gets these columns when the board opens it. What
was changed or deleted in a task, and by whom:

```bash
python3 - ~/.agensh/tasks/<task>/board.sqlite <<'END'
import sqlite3, sys
for row in sqlite3.connect(sys.argv[1]).execute('''
        SELECT datetime(now.changed_at, 'unixepoch'), now.changed_by, was.thread_id, was.type, was.content, now.type, now.content
        FROM board_gists AS now JOIN board_gists AS was ON now.replaces = was.id ORDER BY now.id'''):
    print(*row, sep=' | ')
END
```

ONBOARD and RETIRE are distinct lifecycle events, retained even when their
text repeats. The bridge publishes ONBOARD after accounts are ready (once, and
best-effort: when the board cannot be reached, the session starts without the
note); the worker's `retire` tool records RETIRE with the worker's answer to whether
it can name work that is still to be done and that no peer has claimed (`more_work`), which the board publishes
to the worker's bridge (`<turn>.retire.json`), and that ends its session: with `yes` (or
no answer) a new worker takes its place, with `no` nobody does, unless the run replaces every worker
([secret-service](../secret-service/README.md)). It is refused while a message that
interrupts waits for the worker, which is to read it first. An UPDATE_SUMMARY
or RETIRE that carries another generation's turn ID is rejected
(`stale-worker-session`); other notes are not checked against the turn. The MCP tools bind the single board
internally and require no board ID argument.

`GET /snapshot` returns unread context across requested boards and advances
the viewer's cursors when fetched, past every note it considered (one folded into
another, or a claim that stands no more, is not news at the next turn). `GET /board/{board_id}/read` renders the
full live view; `GET /board/{board_id}/read_all` returns the raw retained
memory window, including claims that stand no more. `GET /board/{board_id}/grep` searches
persisted history using `&`, `|` and parentheses (at most 32 deep; a backslash
makes the next character part of a term), and renders it under history headings
(a claim there may stand no more, a summary have been replaced). Its default/max return window
is 500 matches; the response also reports the total match count and truncation.
`POST /board/{board_id}/note` admits a note (the tools' `board_write` and `retire`);
`POST /board/{board_id}/lifecycle` writes how often each note was written and shown to
`BOARD_LIFECYCLE_DIR` (a diagnostic: nothing in a run asks for it).
`GET /board/{board_id}/unfold` retrieves details behind short gists.
`POST /board/{board_id}/edit` and `POST /board/{board_id}/delete` change and delete notes (above), and answer
403 in a run whose pack does not have it so.

Fresh-session snapshots use `fresh=true` to include notes already delivered to
the previous conversation. Current run-phase reminders remain pinned beyond
the recent-entry window and have a separate delivery cursor. Pinning a phase
also queues a `run_phase` event for each board member that has started a
turn, so an idle worker's router starts a turn whose shared context
carries it. The event is never a mid-turn notice: once the member is shown the
phase, by the shim or at a turn start, the event is recorded as shown and its
router drops it.

`GET /pending/{agent}` leases new direct-message posts (not those that interrupt the turn, `interrupts`), urgent events, the harness's notices
(those bound to the worker's current account or to none) and unread peer gists
to the [MCP shim](../agent/mcp/notice_shim.cjs). Gist notices use raw
retained entries: they are neither folded nor left out as claims that stand no more.
`POST /shown/{agent}` records emitted event notices and advances board cursors.
`POST /unshown/{agent}` takes back what was shown since a time (`since_ms`): the
worker's turn or its harness was ended before the results that carried it were in
its conversation, so it is shown again, twice rather than never.
All three answer 403 for a name that is neither a board member nor one of `SYSTEM_AGENTS`.
Message edits/deletions and reactions stay on the normal queued-turn path.
The `/system/` endpoints are the harness's, for its
[skills](../../skills/README.md), and take the internal secret
(`X-Internal-Auth`):

| Endpoint | Purpose |
|---|---|
| `POST /system/events` | Queues a notice for workers (`SYSTEM_AGENTS`): what a skill presents by direct message. The notice names its kind (required; the skills runtime sends `skill` unless a skill names another, and the board's and the chat's own kinds are refused) and may be bound to one worker account (`raw.worker_account`), so a later generation does not get it, from its router or mid-turn. With `raw.prompt` it is never shown mid-turn: it becomes the worker's next prompt |
| `POST /system/members` | A worker that is added while the team works (`agensh add`): a member of the board and a recipient of notices from then on. It is not kept: a board that is started again has all of them from the launcher |
| `POST /system/board/{board}/release` | A worker that cannot go on and has not retired (`agensh/team.py`): nobody is on what it claimed |
| `GET /system/queue/{agent}` | How many events are still to be delivered to the worker's current account: a worker with none, and no turn running, is idle |
| `GET /system/board/{board}/newest?thread=` | The number of the newest note a worker has on the board: whether a turn left one. A change or a deletion is one of who made it |
| `GET /system/board/{board}/entries?after=` | The entries the board received after one, oldest first: they trigger skills (`on board.entry`). A changed note is one again; a deleted one is none |

`AGENSH_DB_PATH` (the task's database) is required. The launcher (`agensh/team.py`)
supplies `BOARD_MEMBERS_JSON`, a port that was free when the run began
(`BOARD_LISTEN_PORT`, on `BOARD_LISTEN_HOST`, this host only), `BOARD_TOKEN`
(below), `BOARD_ACP_ROOT`
(where the workers' bridges keep their turn records), `BOARD_RUN_START_MS` (a
run phase pinned in an earlier run of the task, and a claim made in one, is
history, not this run's),
`BOARD_EDITS` and `MCP_BOARD`, what the workers' harness puts before the board's tool names
(`board-` or `mcp__board__`), so that its renders name the board's tools as the
workers call them; `BOARD_OPERATOR` defaults to `harness`.

**Callers.** The board listens on this host only, where every user of the host
can connect. Every request but `GET /healthz` must carry the run's board token
(`X-Board-Token`), or the harness's internal secret: the launcher makes the token
for each run and gives it to the workers' side (the MCP servers, the routers,
the bridges) in their environment and in files only the user can read. Without
it a request is answered 401, so nobody else on the host can write a note in a
worker's name, read a worker's messages or retire a worker. A board that is
started without `BOARD_TOKEN` asks for none.

**Identities.** Among the run's own callers a member's identity is the
caller's word: the board checks that the name is a member of the board, not that
the caller is that member, so one worker can still write or read as a peer. The
operator identity is different: on every endpoint that takes an identity it is
accepted only with the run's internal secret (`X-Internal-Auth`, which the
launcher and the run's skills hold). Every caller is on this host, the workers
too, so the caller's address says nothing. The workers run as the user who
launched the team and could read the secret from the run's files: the board
keeps a worker from posting as the harness by mistake, not a hostile one.

**Schema.** Every table is defined in [`schema.sql`](schema.sql), which the board
applies when it opens the database (`store.py`), so a new task starts on an empty
file; at startup it replays the persisted gists. The workers' routers keep their
event queues and cursors in the same file. Those, and what the workers were shown,
are a run's: the launcher empties them when a run of the task begins, and the
board's history (`board_gists`) stays.
