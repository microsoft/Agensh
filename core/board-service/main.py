# Serve shared context over HTTP, persisting every admitted gist in the task's SQLite database.
# Turn-start snapshots and MCP notices share delivery cursors; the recent board
# is an in-memory view, while grep searches the complete persisted history.

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import os
import re
import secrets
import stat
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from shared_lessons import DELETED, MAX_CONTENT_CHARS, SharedLessons, VALID_TYPES
from store import Store
from verifier import verify_note
import unfold as unfold_mod
import gquery

# The task's database: its gists are the task's shared context, kept from one run of the task to the next.
DB_PATH = os.environ["AGENSH_DB_PATH"]
LISTEN_HOST = os.environ.get("BOARD_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("BOARD_LISTEN_PORT", "8660"))
_MEMBERS_ENV = os.environ.get("BOARD_MEMBERS_JSON", "").strip()
BOARD_MEMBERS: Dict[str, set] = {}
if _MEMBERS_ENV:
    try:
        BOARD_MEMBERS = {k: set(v) for k, v in json.loads(_MEMBERS_ENV).items()}
    except Exception as e:
        raise SystemExit(f"invalid BOARD_MEMBERS_JSON: {e}")

# Agents the harness may send notices to (POST /system/events): what its skills present to a worker.
SYSTEM_AGENTS = set(filter(None, os.environ.get('SYSTEM_AGENTS', '').split(',')))
# A notice names its own kind, shown to the agent; these are the board's and the chat's own.
SYSTEM_EVENT_KIND = re.compile(r'[a-z][a-z0-9_]{0,31}')
RESERVED_EVENT_KINDS = ('dm', 'post', 'group', 'post_edited', 'post_deleted', 'run_phase', 'group_message_history',
                        'user_message', 'message_not_read')

BOARD_OPERATOR = os.environ.get("BOARD_OPERATOR", "harness")
# What the run's own side shows with every request (the workers' MCP servers, their routers and bridges have
# it from the launcher). The board listens on this host, where every user of the host can connect: without
# it, anybody there could write a note in a worker's name, read a worker's messages or retire it. Not set
# (a board started by hand), nothing is asked for.
BOARD_TOKEN = os.environ.get("BOARD_TOKEN", "")

_GREP_DEFAULT_LIMIT = int(os.environ.get("BOARD_GREP_DEFAULT_LIMIT", "500"))
_GREP_MAX_LIMIT = int(os.environ.get("BOARD_GREP_MAX_LIMIT", "500"))
_GREP_MAX_TERMS = int(os.environ.get("BOARD_GREP_MAX_TERMS", "50"))

# A CLAIM is shown for as long as its author holds its slot and has not claimed something else. With this set, as in the runs
# of Agensh 1.5 (an hour), it is shown for so long, and an author's several beside each other.
CLAIM_TTL_SECONDS = float(os.environ["BOARD_CLAIM_TTL_SECONDS"]) if os.environ.get("BOARD_CLAIM_TTL_SECONDS") else None
# When this run of the task began (the launcher sets it): what the board holds from before is the task's history.
RUN_START_MS = float(os.environ.get("BOARD_RUN_START_MS") or 0)

# Whether the agents may change and delete notes (the run's pack says so: skills/infra/config.py, `board_edits`).
BOARD_EDITS = os.environ.get("BOARD_EDITS") == "true"
# The notes as they are now: not what was changed since, nor what was deleted, which the table keeps.
STANDING = ("type <> 'DELETED' AND NOT EXISTS "
            "(SELECT 1 FROM board_gists AS later WHERE later.replaces = board_gists.id)")

PENDING_LEASE_SECONDS = 30.0
UNSHOWN_WAIT_SECONDS = 5.0
SHOWN_KEPT = 500


class State:
    # Recent render state and long details are rebuilt from the database at startup.
    def __init__(self) -> None:
        self.store: Optional[Store] = None
        self.boards: Dict[str, SharedLessons] = {}
        self.details: Dict[str, Dict[int, str]] = {}
        self.write_locks: Dict[str, asyncio.Lock] = {}
        self.run_phases: Dict[str, Dict[str, Any]] = {}
        # What each agent was shown in tool results lately: when, the events, and its cursors before (/unshown).
        self.shown: Dict[str, Deque[Tuple[float, List[int], Dict[str, int]]]] = {}

    def board(self, board_id: str) -> SharedLessons:
        b = self.boards.get(board_id)
        if b is None:
            b = SharedLessons(
                task_id=board_id,
                editable=BOARD_EDITS,
            )
            self.boards[board_id] = b
        return b

    async def snapshot_many(
        self, board_ids: List[str]
    ) -> Tuple[Dict[str, List[Dict[str, Any]]], float]:
        ordered = sorted(set(board_ids))
        # Acquire board locks in a fixed order to avoid multi-board deadlocks.
        boards = [self.board(bid) for bid in ordered]
        snaps: Dict[str, List[Dict[str, Any]]] = {}
        async with AsyncExitStack() as stack:
            for b in boards:
                await stack.enter_async_context(b._lock)
            at = time.time()
            for bid, b in zip(ordered, boards):
                snaps[bid] = list(b._entries)
                phase = self.run_phases.get(bid)
                if phase and all(_gist_id(e) != _gist_id(phase) for e in snaps[bid]):
                    snaps[bid].append(phase)
        return snaps, at

    async def hydrate(self) -> None:
        # Replay admission rules so that the replacement of summaries and their failure status survive restarts,
        # and a new run of an old task starts with the context its earlier runs left.
        rows = self.store.rows(
            "SELECT id, board_id, thread_id, type, content, "
            "ts_epoch, expires_at, delegation_id, detail, replaces, changed_by, changed_at "
            "FROM board_gists ORDER BY id"
        )
        numbered = {int(r["id"]): r for r in rows}
        earliest: Dict[str, float] = {}
        begun = False
        for r in rows:
            b = self.board(r["board_id"])
            gid = int(r["id"])
            if not begun and float(r["ts_epoch"]) * 1000 >= RUN_START_MS:
                # From here on the notes are this run's (the board was started again within it): none of them
                # is a revision of what a holder of the same slot wrote in an earlier run.
                begun = True
                for earlier in self.boards.values():
                    earlier.new_run()
            _bts = float(r["ts_epoch"])
            _bid = r["board_id"]
            if _bts < earliest.get(_bid, float("inf")):
                earliest[_bid] = _bts
            detail = r["detail"]
            if detail:
                self.details.setdefault(r["board_id"], {})[gid] = detail
            entry = {
                "ts": float(r["ts_epoch"]),
                "thread_id": r["thread_id"],
                "type": r["type"],
                "content": r["content"],
                "delegation_id": r["delegation_id"],
                "_expires_at": (float(r["expires_at"]) if r["expires_at"] is not None else None),
                "_label": f"G{gid}",
                "_has_detail": bool(detail),
            }
            if entry["type"] == "CLAIM" and entry["ts"] * 1000 < RUN_START_MS:
                # A claim of an earlier run of the task: the session that made it is gone, and nobody is on
                # what it names. It is history (a search finds it), not a peer's current target.
                entry["_expires_at"] = min(entry["_expires_at"] or entry["ts"], entry["ts"])
            if r["replaces"] is not None:
                entry.update(_changed_by=r["changed_by"], _changed_ts=r["changed_at"])
                b._change(_version(numbered[int(r["replaces"])]), entry)
            else:
                b._admit(entry)
            # A phase pinned in an earlier run of the task (its deadline reminders) is history, not this run's.
            if _is_run_phase(entry) and entry["ts"] * 1000 >= RUN_START_MS:
                self.run_phases[r["board_id"]] = entry

        if not begun:
            for earlier in self.boards.values():
                earlier.new_run()
        for bid, ts0 in earliest.items():
            b = self.boards.get(bid)
            if b is not None:
                b._start_time = min(b._start_time, ts0)


STATE = State()


class NoteIn(BaseModel):
    thread_id: str = Field(..., description="Agent identity, e.g. 'pbench-worker3'")
    type: str = Field(..., description="A note (FACT/OBSERVED/FAIL/CLAIM/UPDATE_SUMMARY/SUGGESTION) or a worker lifecycle event")
    turn_id: Optional[str] = Field(None, max_length=96)
    content: str
    delegation_id: Optional[str] = Field(None, max_length=128)
    ttl_seconds: Optional[float] = None
    # Kept in memory for the run and relayed to the skills whole: bounded well inside their 16 MiB.
    detail: Optional[str] = Field(None, max_length=1 << 20)
    # With a RETIRE: whether the worker can name work that no peer has claimed. False closes its slot
    # (nobody takes its place); True or nothing leaves that to the identity service, which replaces it.
    more_work: Optional[bool] = None


class EditIn(BaseModel):
    thread_id: str
    label: str
    content: Optional[str] = None
    type: Optional[str] = None
    detail: Optional[str] = Field(None, max_length=1 << 20)


class DeleteIn(BaseModel):
    thread_id: str
    labels: List[str] = Field(..., min_length=1, max_length=unfold_mod.MAX_UNFOLD_LABELS)
    reason: Optional[str] = None


class SystemEventIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=255)
    agents: List[str]
    kind: str
    summary: str
    # raw.prompt: the notice is the agent's next prompt, alone and as written, never shown mid-turn.
    raw: Dict[str, Any] = Field(default_factory=dict)


class MemberIn(BaseModel):
    agent: str = Field(..., pattern=r'^[A-Za-z0-9._-]{1,64}$')


class NoteOut(BaseModel):
    status: str
    reason: Optional[str] = None
    gist_id: Optional[int] = None
    label: Optional[str] = None


def _same_secret(given: str, expected: str) -> bool:
    # As bytes: compare_digest refuses text outside ASCII, which a header may carry.
    return secrets.compare_digest(given.encode(), expected.encode())


def _is_system(x_internal_auth: str) -> bool:
    """Whether the request carries the harness's secret."""
    auth = os.environ.get('SECRET_SERVICE_INTERNAL_AUTH')
    return bool(auth) and _same_secret(x_internal_auth or '', auth)


def _system_auth(x_internal_auth: str) -> None:
    if not _is_system(x_internal_auth):
        raise HTTPException(status_code=401, detail='system authentication required')


def _authorize(agent: str, board_id: str, x_internal_auth: str = '') -> None:
    # Among the run's own callers (who have its token: _run_only) a member's identity is the caller's word:
    # the workers are not kept from one another. The operator's is the harness's alone, which has the secret.
    if agent == BOARD_OPERATOR:
        _system_auth(x_internal_auth)
        return
    if not BOARD_MEMBERS:
        return
    members = BOARD_MEMBERS.get(board_id)
    if members is None:
        raise HTTPException(status_code=404, detail=f"unknown board {board_id}")
    if agent not in members:
        raise HTTPException(
            status_code=403,
            detail=f"agent {agent!r} is not a member of board {board_id!r}",
        )


async def _persist_gist(board_id: str, entry: Dict[str, Any],
                        detail: Optional[str] = None, replaces: Optional[int] = None) -> int:
    # Persist a new row even when the recent view replaces an older update summary.
    cur = STATE.store.execute(
        "INSERT INTO board_gists "
        "(board_id, thread_id, type, content, ts_epoch, expires_at, "
        " delegation_id, detail, replaces, changed_by, changed_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            board_id,
            entry["thread_id"],
            entry["type"],
            entry["content"],
            entry["ts"],
            entry.get("_expires_at"),
            entry.get("delegation_id"),
            detail,
            replaces,
            entry.get("_changed_by"),
            entry.get("_changed_ts"),
        ),
    )
    return int(cur.lastrowid)


def _version(row: Any) -> Dict[str, Any]:
    """A stored note as the recent view is told of it when it is changed (SharedLessons._change)."""
    return dict(number=int(row["id"]), thread_id=row["thread_id"], type=row["type"],
                by=row["changed_by"] or row["thread_id"])


def _became(board_id: str, number: int) -> Optional[str]:
    """What became of a note that was changed or deleted; None for one that stands."""
    last = None
    while (later := STATE.store.one("SELECT id, type, content, changed_by FROM board_gists WHERE board_id = ? AND replaces = ?",
                                    (board_id, number))) is not None:
        last, number = later, int(later["id"])
    if last is None:
        return None
    if last["type"] == DELETED:
        return f"was deleted by {last['changed_by']}" + (f": {last['content']}" if last["content"] else "")
    return f"was changed by {last['changed_by']} and is G{number} now: {last['type']}: {last['content']}"


def _author_left(board_id: str, row: Any) -> bool:
    """Whether the agent that wrote a note no longer holds its slot."""
    return float(row["ts_epoch"]) * 1000 < RUN_START_MS or STATE.store.one(
        "SELECT 1 FROM board_gists WHERE board_id = ? AND thread_id = ? AND type IN ('ONBOARD', 'RETIRE') "
        "AND ts_epoch > ?", (board_id, row["thread_id"], row["ts_epoch"])) is not None


def _changeable(board_id: str, label: str, agent: str) -> Tuple[Optional[Any], str]:
    """The note an agent may change or delete under this label, or None and why there is none."""
    number = unfold_mod.parse_label(label)
    row = STATE.store.one("SELECT * FROM board_gists WHERE board_id = ? AND id = ?", (board_id, number or 0))
    if row is None or row["type"] == DELETED:
        return None, f"there is no note {label}"
    became = _became(board_id, number)
    if became:
        return None, f"G{number} {became}"
    if row["type"] in ("ONBOARD", "RETIRE") or row["thread_id"] == BOARD_OPERATOR:
        return None, f"G{number} is a note of the system's, which no agent changes"
    if row["type"] == "CLAIM" and row["thread_id"] != agent and not _author_left(board_id, row):
        return None, f"G{number} is a CLAIM of {row['thread_id']}, who is at work: only its author changes it"
    return row, ""


def _is_run_phase(entry: Dict[str, Any]) -> bool:
    return (entry.get('thread_id') == BOARD_OPERATOR
            and entry.get('type') == 'FACT'
            and entry.get('delegation_id') == 'run-phase')


def _run_phase_text(board_id: str, entry: Dict[str, Any]) -> str:
    return STATE.details.get(board_id, {}).get(_gist_id(entry)) or entry['content']


def _with_run_phase(board_id: str, rendered: str, phase: Optional[Dict[str, Any]]) -> str:
    if not phase:
        return rendered
    return ('==== RUN PHASE ====\n' + _run_phase_text(board_id, phase)
            + '\n==== END RUN PHASE ====\n\n' + rendered)


def _phase_cursor_key(board_id: str) -> str:
    # Reuse durable cursor storage with a separate namespace. A pinned phase
    # must never advance past ordinary notes omitted by the render window.
    return 'phase-' + hashlib.sha256(board_id.encode()).hexdigest()[:32]


async def _queue_run_phase(board_id: str, entry: Dict[str, Any]) -> None:
    """Queue a newly pinned phase for the board's started members, so an idle worker's router starts a turn.

    A member that has not started a turn, its kickoff still ahead, is not woken by the phase. /pending
    never lists these events: the shim shows the pinned phase itself, and showing it,
    mid-turn or at a turn start, retires them (_retire_run_phase_events).
    """
    members = sorted(BOARD_MEMBERS.get(board_id, ()))
    if not members:
        return
    now = int(time.time() * 1000)
    event_id = f"run-phase:{_gist_id(entry)}"
    summary = (entry["content"] + ". The reminder is pinned under RUN PHASE at the top of "
               f"the shared context and of {unfold_mod.MCP_BOARD}board_read.")
    # Started: a turn is in flight (its kickoff's, perhaps) or one was delivered.
    started = sorted(row[0] for row in STATE.store.rows(
        "SELECT DISTINCT agent FROM events WHERE agent IN ("
        + ", ".join(["?"] * len(members)) + ") AND (state = 'sending' "
        "OR (state = 'sent' AND sent_at IS NOT NULL))", tuple(members)))
    for agent in started:
        payload = dict(event_id=event_id, source='system', target_agent=agent, kind='run_phase',
            summary=summary, observed_at=now, raw=dict(board_id=board_id, gist_id=_gist_id(entry)))
        STATE.store.execute("INSERT OR IGNORE INTO events (dedup_key, source, agent, payload, created_at) "
            "VALUES (?, 'system', ?, ?, ?)", (event_id, agent, json.dumps(payload), now))


async def _retire_run_phase_events(agent: str, board_id: str, gist_id: int) -> None:
    """The agent saw the board's phase: its router must not start a turn just to show it again."""
    STATE.store.execute(
        "INSERT OR IGNORE INTO shown (event_id, agent) SELECT id, agent FROM events "
        " WHERE agent = ? AND state = 'pending' "
        "   AND json_extract(payload, '$.kind') = 'run_phase' "
        "   AND json_extract(payload, '$.raw.board_id') = ? "
        "   AND CAST(json_extract(payload, '$.raw.gist_id') AS INTEGER) <= ?",
        (agent, board_id, gist_id),
    )


MARKER_TRIES = 5


def _publish_marker(marker: Path, value: Dict[str, Any]) -> None:
    """Write a small record into a worker's socket directory. That directory is the worker's, so the
    record is created under an unused name and renamed into place: a link the worker left at either
    name is replaced, never followed."""
    directory = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        temporary = f".{marker.name}.{secrets.token_hex(4)}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                             dir_fd=directory)
        try:
            with os.fdopen(descriptor, "w") as output:
                json.dump(value, output)
            os.replace(temporary, marker.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(directory)


# The turn record is small; the file is the worker's, so more than this is not one.
TURN_FILE_LIMIT = 1 << 16
# Where each worker's bridge keeps its socket and its turn records (<run>/acp/<worker>/).
ACP_ROOT = Path(os.environ.get('BOARD_ACP_ROOT', '/data/acp')).resolve()


def _current_turn(agent: str) -> Optional[Dict[str, Any]]:
    """The worker's current turn, else None. The file is in the worker's own directory and read on the board's
    only event loop: it is opened without following a link and without waiting, and only a small regular
    file holding a turn is one."""
    root = ACP_ROOT
    worker = root / agent
    if worker.parent != root:
        raise HTTPException(status_code=400, detail='invalid worker identity')
    try:
        descriptor = os.open(worker / 'current-turn.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = os.read(descriptor, TURN_FILE_LIMIT + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    try:
        current = json.loads(data) if len(data) <= TURN_FILE_LIMIT else None
    except ValueError:
        return None
    if not isinstance(current, dict) or not isinstance(current.get('turn_id'), str):
        return None
    return current


def _storable(*texts: Optional[str]) -> bool:
    # Text the database cannot store (a lone surrogate, say) would fail every later read of the board.
    try:
        "".join(text or "" for text in texts).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _gist_id(entry: Dict[str, Any]) -> int:
    lab = entry.get("_label")
    if isinstance(lab, str) and lab.startswith("G") and lab[1:].isdigit():
        return int(lab[1:])
    return 0


def _agent_boards(agent: str) -> List[str]:
    if not BOARD_MEMBERS:
        return list(STATE.boards.keys())
    return [bid for bid, members in BOARD_MEMBERS.items() if agent in members]


def _require_queue(agent: str) -> None:
    # Only a board's members and the harness's recipients have notices; no other name has a queue.
    known = SYSTEM_AGENTS.union(*BOARD_MEMBERS.values())
    if known and agent not in known:
        raise HTTPException(status_code=403, detail=f"agent {agent!r} has no notice queue")


async def _get_board_cursor(agent: str, board_id: str) -> int:
    row = STATE.store.one(
        "SELECT gist_id FROM board_cursor WHERE agent=? AND board_id=?",
        (agent, board_id),
    )
    return int(row[0]) if row else 0


async def _advance_board_cursor(agent: str, board_id: str, gist_id: int) -> None:
    if gist_id <= 0:
        return
    # Concurrent snapshot and shim acknowledgements must never move a cursor back.
    STATE.store.execute(
        "INSERT INTO board_cursor (agent, board_id, gist_id) VALUES (?,?,?) "
        "ON CONFLICT(agent, board_id) DO UPDATE SET gist_id = MAX(gist_id, excluded.gist_id), "
        "updated_at = CURRENT_TIMESTAMP",
        (agent, board_id, int(gist_id)),
    )


async def _claim_pending_lease(agent: str) -> Optional[str]:
    # One short lease prevents simultaneous MCP wrappers from draining the same notices.
    token = secrets.token_hex(16)
    now = time.time()
    until = now + PENDING_LEASE_SECONDS
    acquired = STATE.store.execute(
        "UPDATE pending_leases SET lease_token=?, lease_until=? "
        "WHERE agent=? AND lease_until <= ?",
        (token, until, agent, now),
    ).rowcount == 1
    if not acquired:
        acquired = STATE.store.execute(
            "INSERT OR IGNORE INTO pending_leases "
            "(agent, lease_token, lease_until) VALUES (?,?,?)",
            (agent, token, until),
        ).rowcount == 1
    return token if acquired else None


async def _release_pending_lease(agent: str, token: str) -> None:
    # An expired holder cannot release a newer wrapper's lease.
    STATE.store.execute(
        "DELETE FROM pending_leases WHERE agent=? AND lease_token=?",
        (agent, token),
    )


app = FastAPI(title="agensh-board", version="0.1.0")


@app.middleware("http")
async def _run_only(request: Request, call_next):
    """A request is the run's own when it carries the run's token or the harness's secret. Whether the board
    is up is told to anybody."""
    if BOARD_TOKEN and request.url.path != "/healthz":
        if not (_same_secret(request.headers.get("x-board-token", ""), BOARD_TOKEN)
                or _is_system(request.headers.get("x-internal-auth", ""))):
            return JSONResponse(status_code=401, content={"detail": "the run's board token is required"})
    return await call_next(request)


@app.on_event("startup")
async def _startup() -> None:
    # The store creates what tables the database lacks (core/board-service/schema.sql), so a new task
    # starts on an empty file and an old one on the context it left.
    STATE.store = Store(DB_PATH)
    await STATE.hydrate()


@app.on_event("shutdown")
async def _shutdown() -> None:
    if STATE.store is not None:
        STATE.store.close()


@app.post("/system/members")
async def post_system_member(member: MemberIn, x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """A worker that is added while the team works (agensh/team.py): a member of every board from now on."""
    _system_auth(x_internal_auth)
    for members in BOARD_MEMBERS.values():
        members.add(member.agent)
    SYSTEM_AGENTS.add(member.agent)
    return {'agent': member.agent}


@app.post("/system/board/{board_id}/release")
async def post_system_release(board_id: str, member: MemberIn, x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """A worker that cannot go on and has not retired (agensh/team.py): nobody is on what it claimed."""
    _system_auth(x_internal_auth)
    async with STATE.write_locks.setdefault(board_id, asyncio.Lock()):
        _release_claims(board_id, member.agent)
    return {'agent': member.agent}


@app.post("/system/events")
async def post_system_event(event: SystemEventIn, x_internal_auth: str = Header('')) -> Dict[str, Any]:
    # A system notice joins each recipient's durable event queue: its router delivers it between turns, and the
    # notice shim mid-turn through /pending. Only the harness holds the internal secret.
    _system_auth(x_internal_auth)
    if not event.agents or set(event.agents) - SYSTEM_AGENTS:
        raise HTTPException(status_code=400, detail='unknown system event recipient')
    if SYSTEM_EVENT_KIND.fullmatch(event.kind) is None or event.kind in RESERVED_EVENT_KINDS:
        raise HTTPException(status_code=400, detail='unsupported system event kind')
    now = int(time.time() * 1000)
    for agent in sorted(set(event.agents)):
        payload = dict(event_id=event.event_id, source='system', target_agent=agent,
            kind=event.kind, summary=event.summary, observed_at=now, raw=event.raw)
        STATE.store.execute("INSERT OR IGNORE INTO events (dedup_key, source, agent, payload, created_at) "
            "VALUES (?, 'system', ?, ?, ?)",
            (event.event_id, agent, json.dumps(payload), now))
    return {'queued': len(set(event.agents))}



@app.get("/system/queue/{agent}")
async def get_system_queue(agent: str, x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """How many events are still to be delivered to an agent's current account, for the harness."""
    _system_auth(x_internal_auth)
    account = (_current_turn(agent) or {}).get('username')
    row = STATE.store.one(
        "SELECT COUNT(*) FROM events WHERE agent = ? "
        " AND (state IN ('pending','sending','retrying') "
        "      OR (state = 'failed' AND attempts < 5 AND next_retry_at IS NOT NULL)) "
        " AND (? IS NULL OR json_extract(payload, '$.raw.worker_account') IS NULL "
        "      OR json_extract(payload, '$.raw.worker_account') = ?)",
        (agent, account, account))
    return {'agent': agent, 'pending': int(row[0]) if row else 0}


@app.get("/system/board/{board_id}/newest")
async def get_system_newest(board_id: str, thread: str = Query(...), x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """The number of the newest note an agent has on a board (0 without one), for the harness."""
    _system_auth(x_internal_auth)
    row = STATE.store.one("SELECT COALESCE(MAX(id), 0) FROM board_gists WHERE board_id = ? "
                          "AND COALESCE(changed_by, thread_id) = ?", (board_id, thread))
    return {'board_id': board_id, 'thread': thread, 'gist_id': int(row[0]) if row else 0}


@app.get("/system/board/{board_id}/entries")
async def get_system_entries(board_id: str, after: int = 0, limit: int = 200,
                             x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """The entries a board received after one, oldest first, for the harness: they trigger its skills. A note
    that was changed is one, at the time of the change; a CLAIM that was changed after its author had left
    is nobody's, and is none. A change gives a note a new id; who wrote it (`thread`) and when (`written`) stay."""
    _system_auth(x_internal_auth)
    rows = STATE.store.rows(
        "SELECT id, thread_id, type, content, detail, ts_epoch AS written, changed_by, COALESCE(changed_at, ts_epoch) AS ts_epoch FROM board_gists "
        f" WHERE board_id = ? AND id > ? AND {STANDING} "
        "   AND NOT (type = 'CLAIM' AND changed_at IS NOT NULL AND expires_at IS NOT NULL AND expires_at <= changed_at) ORDER BY id LIMIT ?",
        (board_id, int(after), max(1, min(500, int(limit)))))
    return {'board_id': board_id, 'entries': [
        dict(id=int(row['id']), thread=row['thread_id'], type=row['type'], content=row['content'],
             detail=row['detail'], at_ms=int(float(row['ts_epoch']) * 1000), written=float(row['written']),
             changed_by=row['changed_by']) for row in rows]}


@app.get("/pending/{agent}")
async def get_pending(agent: str, limit: int = 50) -> Dict[str, Any]:
    # Only new DM posts, the harness's notices and peer gists use this path; edits/reactions stay queued,
    # and so does a notice that is to be the agent's next prompt (raw.prompt) and a message that interrupts
    # the turn (`interrupts`), whose turn begins with it.
    _require_queue(agent)
    lease_token = await _claim_pending_lease(agent)
    if lease_token is None:
        return {"agent": agent, "notices": []}

    # A JSON true reads as 1 here (SQLite's json_extract), a string as itself.
    rows = STATE.store.rows(
        "SELECT e.id, e.payload FROM events e "
        " LEFT JOIN shown s ON s.event_id = e.id AND s.agent = e.agent "
        " WHERE e.agent = ? AND e.state = 'pending' "
        "   AND ((e.source = 'mattermost' AND json_extract(e.payload, '$.kind') = 'dm') "
        "        OR json_extract(e.payload, '$.urgent') = 1 "
        "        OR (e.source = 'system' "
        "            AND json_extract(e.payload, '$.kind') NOT IN ('run_phase') "
        "            AND COALESCE(json_extract(e.payload, '$.raw.prompt'), 0) <> 1)) "
        "   AND COALESCE(json_extract(e.payload, '$.interrupts'), 0) <> 1 "
        "   AND s.event_id IS NULL "
        " ORDER BY e.id ASC LIMIT ?",
        (agent, max(1, min(200, int(limit)))),
    )

    cursors: Dict[str, int] = {}
    for bid in _agent_boards(agent):
        try:
            cursors[bid] = await _get_board_cursor(agent, bid)
        except Exception:
            continue

    now_ts = time.time()
    notices: List[Dict[str, Any]] = []
    active_turn = _current_turn(agent) or {}
    for r in rows:
        payload = r["payload"]
        if isinstance(payload, (str, bytes)):
            try:
                payload = json.loads(payload)
            except Exception:
                continue
        raw = payload.get('raw') if isinstance(payload, dict) else None
        # A notice bound to one account of this slot is not for the account that follows it; the router
        # applies the same rule to what it delivers, and /system/queue to what it counts.
        account = raw.get('worker_account') if isinstance(raw, dict) else None
        if account and active_turn.get('username') and account != active_turn.get('username'):
            continue
        text = (payload or {}).get("summary")
        if not text:
            continue
        notices.append({"id": f"e{int(r['id'])}", "text": str(text)})

    for bid, cursor in cursors.items():
        try:
            snap = list(STATE.board(bid)._entries)
        except Exception:
            continue
        b = STATE.board(bid)
        fresh = [e for e in b.news(agent, cursor, snap) if not _is_run_phase(e)
                 and (e.get("_changed_by") or e.get("thread_id")) != agent]
        phase = STATE.run_phases.get(bid)
        if phase and _gist_id(phase) > await _get_board_cursor(agent, _phase_cursor_key(bid)):
            fresh.append(phase)
        fresh.sort(key=_gist_id)
        # With the last note the viewer is past every deletion there is: one it is not told of, since it never
        # had the note, is no news once it has read on.
        last = next((e for e in reversed(fresh) if not _is_run_phase(e)), None)
        passed = max((_gist_id(e) for e in snap if e.get("type") == DELETED), default=0)
        rendered: List[Dict[str, Any]] = []
        for e in fresh:
            try:
                line = _run_phase_text(bid, e) if _is_run_phase(e) else b.format_entry_line(e, now_ts)
            except Exception:
                break
            prefix = "p" if _is_run_phase(e) else "g"
            number = max(_gist_id(e), passed) if e is last else _gist_id(e)
            notices.append({"id": f"{prefix}{number}", "text": line})
            rendered.append(e)

        try:
            idx = unfold_mod.render_index(rendered)
        except Exception:
            idx = ""
        if idx:
            notices.append({"id": f"bx-{bid}", "text": idx})

    if not notices:
        await _release_pending_lease(agent, lease_token)
        return {"agent": agent, "notices": []}
    return {"agent": agent, "notices": notices, "lease_token": lease_token}


@app.post("/shown/{agent}")
async def post_shown(agent: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Record which notices the shim rendered into a tool result.

    Fire-and-forget from the shim's side: a lost ack costs one duplicate
    notice, whereas blocking the tool call would cost the agent a step.
    INSERT IGNORE so a retried report is idempotent.
    """
    _require_queue(agent)
    raw = (body or {}).get("ids", [])
    lease_token = (body or {}).get("lease_token")
    if not isinstance(lease_token, str) or re.fullmatch(r"[0-9a-f]{32}", lease_token) is None:
        lease_token = None
    # The id is namespaced so one report can carry both sources:
    #   "e123" -> an events row, retired via the `shown` table (router's tick)
    #   "g456" -> a board gist, retired by advancing this agent's board cursor
    #   "p789" -> a pinned run phase, with its independent delivery cursor
    # Bare digits are accepted as event ids for compatibility with older shims.
    event_ids: List[int] = []
    gist_ids: List[int] = []
    phase_ids: List[int] = []
    for i in raw:
        s = str(i)
        if s.startswith("p") and s[1:].isdigit():
            phase_ids.append(int(s[1:]))
        elif s.startswith("g") and s[1:].isdigit():
            gist_ids.append(int(s[1:]))
        elif s.startswith("e") and s[1:].isdigit():
            event_ids.append(int(s[1:]))
        elif s.lstrip("-").isdigit():
            event_ids.append(int(s))
    if not event_ids and not gist_ids and not phase_ids:
        # Nothing to record, but the caller is done with what it was shown: its lease goes.
        if lease_token is not None:
            await _release_pending_lease(agent, lease_token)
        return {"recorded": 0}
    if event_ids:
        STATE.store.executemany(
            "INSERT OR IGNORE INTO shown (event_id, agent) VALUES (?, ?)",
            [(i, agent) for i in event_ids],
        )
    before: Dict[str, int] = {}
    if gist_ids or phase_ids:
        # Gist ids are global, but cursors are per board. Resolve each ack to its
        # actual board rather than pushing every board to the global maximum;
        # otherwise a temporarily unreadable board can lose lower-numbered gists.
        all_gist_ids = gist_ids + phase_ids
        placeholders = ",".join(["?"] * len(all_gist_ids))
        gist_rows = [dict(row) for row in STATE.store.rows(
            f"SELECT id, board_id, thread_id, type, delegation_id FROM board_gists WHERE id IN ({placeholders})",
            tuple(all_gist_ids),
        )]
        allowed = set(_agent_boards(agent))
        tops: Dict[str, int] = {}
        phases: Dict[str, int] = {}
        for row in gist_rows:
            bid = str(row["board_id"])
            if bid in allowed:
                if _is_run_phase(row):
                    phases[bid] = max(phases.get(bid, 0), int(row["id"]))
                    bid = _phase_cursor_key(bid)
                elif int(row['id']) not in gist_ids:
                    continue
                tops[bid] = max(tops.get(bid, 0), int(row["id"]))
        for bid, top in tops.items():
            before[bid] = await _get_board_cursor(agent, bid)
            await _advance_board_cursor(agent, bid, top)
        for bid, top in phases.items():
            await _retire_run_phase_events(agent, bid, top)
    STATE.shown.setdefault(agent, collections.deque(maxlen=SHOWN_KEPT)).append((time.time(), event_ids, before))
    if lease_token is not None:
        # The mutex was acquired before /pending read anything, so after all
        # retirement writes above commit there is no stale losing reader to race
        # this release. Token matching protects a newer post-expiry owner.
        await _release_pending_lease(agent, lease_token)
    return {"recorded": len(event_ids) + len(gist_ids) + len(phase_ids)}


@app.post("/unshown/{agent}")
async def post_unshown(agent: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """What an agent was shown in tool results since `since_ms` did not surely come into its conversation: its
    turn was ended (core/agent/acp_bridge.py). It is shown again, twice rather than never."""
    _require_queue(agent)
    since = float((body or {}).get("since_ms") or 0) / 1000
    # A wrapper that is showing notices at this moment reports them first; one that was ended never does.
    until = time.time() + UNSHOWN_WAIT_SECONDS
    while (lease_token := await _claim_pending_lease(agent)) is None and time.time() < until:
        await asyncio.sleep(0.05)
    again = [one for one in STATE.shown.get(agent, ()) if one[0] >= since]
    for one in again:
        _, event_ids, before = one
        STATE.shown[agent].remove(one)
        rows = [(i, agent) for i in event_ids]
        STATE.store.executemany("DELETE FROM shown WHERE event_id = ? AND agent = ?", rows)
        # Its router may have retired them already, as shown.
        STATE.store.executemany(
            "UPDATE events SET state = 'pending', sent_at = NULL WHERE id = ? AND agent = ? AND state = 'sent'", rows)
        for bid, gist_id in before.items():
            STATE.store.execute("UPDATE board_cursor SET gist_id = MIN(gist_id, ?) WHERE agent = ? AND board_id = ?",
                                (gist_id, agent, bid))
    if lease_token is not None:
        await _release_pending_lease(agent, lease_token)
    return {"unshown": len(again)}



@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    return {"ok": True, "boards": list(STATE.boards.keys())}


def _unread_messages(agent: str) -> int:
    """How many messages that interrupt (the user's, a peer's to it) wait for an agent, or are on their way to it."""
    row = STATE.store.one("SELECT COUNT(*) FROM events WHERE agent = ? AND state IN ('pending','sending') AND sent_at IS NULL "
                          "AND COALESCE(json_extract(payload, '$.interrupts'), 0) = 1", (agent,))
    return int(row[0]) if row else 0


@app.post("/board/{board_id}/note", response_model=NoteOut)
async def post_note(board_id: str, note: NoteIn, x_internal_auth: str = Header('')) -> NoteOut:
    _authorize(note.thread_id, board_id, x_internal_auth)
    # A worker's note that is too long is refused, so that it is not stored saying something else; the
    # harness's own (a skill's, also one it writes in a worker's name) is stored up to its length.
    clean, status = verify_note({"type": note.type, "content": note.content}, cut=_is_system(x_internal_auth))
    if clean is None:
        return NoteOut(status="rejected", reason=status)
    if not _storable(clean["content"], note.detail, note.delegation_id):
        return NoteOut(status="rejected", reason="invalid-text")
    marker = None
    if clean["type"] in ("UPDATE_SUMMARY", "RETIRE"):
        root = ACP_ROOT
        worker = root / note.thread_id
        if worker.parent != root:
            raise HTTPException(status_code=400, detail="invalid worker identity")
        current = _current_turn(note.thread_id)
        if current:
            turn_id = current["turn_id"]
            if note.turn_id is not None and note.turn_id != turn_id:
                return NoteOut(status="rejected", reason="stale-worker-session")
            if not re.fullmatch(r"[A-Za-z0-9.-]+", turn_id):
                raise HTTPException(status_code=400, detail="invalid worker turn")
            # A RETIRE is published to the worker's bridge, which ends the generation on it.
            if clean["type"] == "RETIRE":
                marker = worker / (turn_id + ".retire.json")
        elif clean["type"] == "RETIRE":
            return NoteOut(status="rejected", reason="no-active-worker-session")
        if marker and not _is_system(x_internal_auth) and _unread_messages(note.thread_id):
            return NoteOut(status="rejected", reason="a message to you is not read yet: your next turn begins with it, "
                                                     "and you can retire after that")
    b = STATE.board(board_id)
    async with STATE.write_locks.setdefault(board_id, asyncio.Lock()):
        # Keep admission, persisted ID assignment and detail caching ordered per board.
        entry = b.prepare(
            thread_id=note.thread_id,
            type=clean["type"],
            content=clean["content"],
            delegation_id=note.delegation_id,
            ttl_seconds=note.ttl_seconds if note.ttl_seconds is not None else CLAIM_TTL_SECONDS,
        )
        if entry is None:
            return NoteOut(status="rejected", reason="admission-filter")
        # Recorded before it is shown: a note the history could not take changes nothing of the view (not the
        # summary it would have replaced there, nor the one it would have marked as failed).
        gid = await _persist_gist(board_id, entry, detail=note.detail)
        entry["_label"] = f"G{gid}"
        entry["_has_detail"] = bool(note.detail)
        await b.admit(entry)
        if note.detail:
            STATE.details.setdefault(board_id, {})[gid] = note.detail
        if _is_run_phase(entry):
            STATE.run_phases[board_id] = entry
        if clean["type"] in ("RETIRE", "ONBOARD"):
            # The agent that held the slot has left: nobody is on what it claimed (the one that takes its place claims anew).
            _release_claims(board_id, note.thread_id)
        elif clean["type"] == "CLAIM" and CLAIM_TTL_SECONDS is None:
            _release_claims(board_id, note.thread_id, but=gid)
    if _is_run_phase(entry):
        try:
            await _queue_run_phase(board_id, entry)
        except Exception as error:
            # The phase is pinned: busy workers still see it, idle ones at their next turn.
            print(f"[board] run phase G{gid} pinned without waking idle workers: {error}", flush=True)
    if marker:
        record = {"gist_id": gid, "board_id": board_id, "admitted_at_ms": int(time.time() * 1000)}
        if note.more_work is not None:
            # The worker's answer goes to its bridge with the retirement: the router hands it to the
            # identity service, which then replaces the worker or closes its slot.
            record["more_work"] = bool(note.more_work)
        # The retirement is on the board: its marker is what ends the worker's session. A write that fails
        # (a disk that is full for a moment) is tried again before the worker is told that it did.
        for attempt in range(MARKER_TRIES):
            try:
                _publish_marker(marker, record)
                break
            except OSError:
                if attempt == MARKER_TRIES - 1:
                    raise
                await asyncio.sleep(1)
    return NoteOut(status="admitted", gist_id=gid, label=f"G{gid}")


def _release_claims(board_id: str, agent: str, but: int = 0) -> None:
    """Nobody is on what the agent's claims name any more, but for the one numbered `but`: no view shows them as a peer's
    current target from now on. They stay in the history."""
    now = time.time()
    if STATE.board(board_id).release_claims(agent, now, but=f"G{but}"):
        STATE.store.execute(
            "UPDATE board_gists SET expires_at = ? WHERE board_id = ? AND thread_id = ? AND type = 'CLAIM' AND id <> ? "
            "AND (expires_at IS NULL OR expires_at > ?)", (now - 0.001, board_id, agent, but, now))


async def _replace(board_id: str, row: Any, entry: Dict[str, Any], detail: Optional[str] = None) -> int:
    """Record a change of a note, or its deletion, and show it."""
    number = await _persist_gist(board_id, entry, detail=detail, replaces=int(row["id"]))
    entry["_label"] = f"G{number}"
    entry["_has_detail"] = bool(detail)
    await STATE.board(board_id).change(_version(row), entry)
    if detail:
        STATE.details.setdefault(board_id, {})[number] = detail
    return number


def _edits_allowed() -> None:
    if not BOARD_EDITS:
        raise HTTPException(status_code=403, detail="the notes of this run's board are not changed")


@app.post("/board/{board_id}/edit", response_model=NoteOut)
async def post_edit(board_id: str, edit: EditIn, x_internal_auth: str = Header('')) -> NoteOut:
    _authorize(edit.thread_id, board_id, x_internal_auth)
    _edits_allowed()
    async with STATE.write_locks.setdefault(board_id, asyncio.Lock()):
        row, why = _changeable(board_id, edit.label, edit.thread_id)
        if row is None:
            return NoteOut(status="rejected", reason=why)
        clean, why = verify_note({"type": edit.type or row["type"],
                                  "content": row["content"] if edit.content is None else edit.content})
        # What is not given stays; an empty detail takes the note's away.
        detail = (row["detail"] if edit.detail is None else edit.detail) or None
        if clean is None:
            return NoteOut(status="rejected", reason=why)
        if clean["type"] in ("ONBOARD", "RETIRE"):
            return NoteOut(status="rejected", reason=f"{clean['type']} is the system's: no note becomes one")
        if not _storable(clean["content"], detail):
            return NoteOut(status="rejected", reason="invalid-text")
        if (clean["type"], clean["content"], detail) == (row["type"], row["content"], row["detail"] or None):
            return NoteOut(status="rejected", reason=f"G{row['id']} says that already")
        now, expires_at = time.time(), None
        if clean["type"] == "CLAIM":
            if row["thread_id"] == edit.thread_id and not _author_left(board_id, row):
                expires_at = None if CLAIM_TTL_SECONDS is None else now + CLAIM_TTL_SECONDS
            elif row["type"] == "CLAIM":
                # Its author has left: it says something else now, and is still nobody's.
                expires_at = min(float(row["expires_at"] or now), now)
            else:
                return NoteOut(status="rejected", reason="a CLAIM says what its author is on: write one of your own")
        if row["type"] == "UPDATE_SUMMARY" and row["delegation_id"] is not None and not any(
                e.get("_label") == f"G{row['id']}" for e in STATE.board(board_id)._entries):
            later = STATE.store.one(
                "SELECT MAX(id) FROM board_gists WHERE board_id = ? AND thread_id = ? AND delegation_id = ? "
                "AND type = 'UPDATE_SUMMARY' AND ts_epoch > ?",
                (board_id, row["thread_id"], row["delegation_id"], row["ts_epoch"]))[0]
            if later:
                return NoteOut(status="rejected", reason=f"its author has written G{later} in the place of G{row['id']}")
        entry = {"ts": float(row["ts_epoch"]), "thread_id": row["thread_id"], **clean, "_expires_at": expires_at,
                 "delegation_id": row["delegation_id"], "_changed_by": edit.thread_id, "_changed_ts": now}
        number = await _replace(board_id, row, entry, detail)
        if clean["type"] == "CLAIM" and expires_at is None:
            _release_claims(board_id, edit.thread_id, but=number)
    return NoteOut(status="admitted", gist_id=number, label=f"G{number}")


@app.post("/board/{board_id}/delete")
async def post_delete(board_id: str, delete: DeleteIn, x_internal_auth: str = Header('')) -> Dict[str, Any]:
    _authorize(delete.thread_id, board_id, x_internal_auth)
    _edits_allowed()
    reason = (delete.reason or "").strip()
    if len(reason) > MAX_CONTENT_CHARS:
        return {"status": "rejected", "reason": f"too long: {len(reason)} characters, and a reason holds {MAX_CONTENT_CHARS}"}
    if not _storable(reason):
        return {"status": "rejected", "reason": "invalid-text"}
    deleted, refused = [], []
    async with STATE.write_locks.setdefault(board_id, asyncio.Lock()):
        for label in dict.fromkeys(delete.labels):
            row, why = _changeable(board_id, label, delete.thread_id)
            if row is None:
                refused.append(why)
                continue
            now = time.time()
            await _replace(board_id, row, {"ts": now, "thread_id": delete.thread_id, "type": DELETED, "content": reason,
                                           "_changed_by": delete.thread_id, "_changed_ts": now})
            deleted.append(f"G{row['id']}")
    return {"status": "admitted" if deleted else "rejected", "deleted": deleted, "refused": refused}


@app.get("/board/{board_id}/read")
async def get_read(
    board_id: str,
    viewer: str = Query(..., description="Agent identity of the reader"),
    x_internal_auth: str = Header(''),
) -> Dict[str, Any]:
    _authorize(viewer, board_id, x_internal_auth)
    board = STATE.board(board_id)
    entries = [e for e in await board.read() if not _is_run_phase(e)]
    rendered = board.format_for_prompt(entries)
    index = unfold_mod.render_index(entries)
    if index:
        rendered += "\n\n" + index
    return {"board_id": board_id, "rendered": _with_run_phase(board_id, rendered, STATE.run_phases.get(board_id))}


@app.post("/board/{board_id}/lifecycle")
async def post_lifecycle(board_id: str, viewer: str = Query(...), x_internal_auth: str = Header('')) -> Dict[str, Any]:
    _authorize(viewer, board_id, x_internal_auth)
    out_dir = Path(os.environ.get("BOARD_LIFECYCLE_DIR", "/data/lifecycle"))
    path = out_dir / f"{board_id}.jsonl"
    root = os.path.realpath(out_dir)
    # Resolve symlinks before creating anything so exports stay under the configured root.
    destination = os.path.realpath(path)
    if destination == root or not destination.startswith(os.path.join(root, "")):
        raise HTTPException(status_code=400, detail="lifecycle path outside export directory")
    out_dir.mkdir(parents=True, exist_ok=True)
    await STATE.board(board_id).write_lifecycle_summary(Path(destination))
    return {"board_id": board_id, "path": str(path)}


@app.get("/board/{board_id}/read_all")
async def get_read_all(board_id: str, viewer: str = Query(...), x_internal_auth: str = Header('')) -> Dict[str, Any]:
    _authorize(viewer, board_id, x_internal_auth)
    b = STATE.board(board_id)
    entries = await b.read_all()
    return {"board_id": board_id, "count": len(entries), "entries": entries}


@app.get("/board/{board_id}/grep")
async def get_grep(
    board_id: str,
    viewer: str = Query(..., description="Agent identity of the reader"),
    words: str = Query(
        "",
        description="Optional boolean expression: '|' OR, '&' AND, '()' grouping. "
                    "e.g. (parser|lexer)&crash. Omit to filter by type alone; "
                    "at least one of words/types is required.",
    ),
    limit: int = Query(_GREP_DEFAULT_LIMIT, ge=1, le=_GREP_MAX_LIMIT),
    types: str = Query("", description="Optional type filter, '|' separated (e.g. FAIL|FACT)"),
    x_internal_auth: str = Header(''),
) -> Dict[str, Any]:
    _authorize(viewer, board_id, x_internal_auth)

    node = None
    if (words or "").strip():
        try:
            node = gquery.parse(words)
        except gquery.QueryError as e:
            raise HTTPException(status_code=400, detail=f"bad `words` expression: {e}")
        n_terms = gquery.count_terms(node)
        if n_terms > _GREP_MAX_TERMS:
            raise HTTPException(
                status_code=400,
                detail=f"`words` has {n_terms} terms; the limit is {_GREP_MAX_TERMS}",
            )

    try:
        type_filter = gquery.parse_type_list(types, VALID_TYPES)
    except gquery.QueryError as e:
        raise HTTPException(status_code=400, detail=f"bad `types` filter: {e}")

    if node is None and not type_filter:
        raise HTTPException(
            status_code=400,
            detail="provide words and/or types; both empty would return the whole board",
        )

    where = ["board_id=?", STANDING]
    params: List[Any] = [board_id]
    if node is not None:
        frag, ps = gquery.compile_sql(node)
        where.append(frag)
        params.extend(ps)
    if type_filter:
        where.append("type IN (" + ",".join(["?"] * len(type_filter)) + ")")
        params.extend(type_filter)
    where_sql = " AND ".join(where)

    row = STATE.store.one(f"SELECT COUNT(*) AS n FROM board_gists WHERE {where_sql}", params)
    total = int(row["n"]) if row else 0
    rows = [dict(r) for r in STATE.store.rows(
        "SELECT id, board_id, thread_id, type, content, delegation_id, ts_epoch, "
        "(detail IS NOT NULL AND detail <> '') AS has_detail, changed_by, changed_at "
        f"FROM board_gists WHERE {where_sql} ORDER BY id DESC LIMIT ?",
        params + [int(limit)],
    )]

    # Fetch the newest matches, then render that window in chronological order.
    rows = list(reversed(rows))

    entries = [
        {
            "id": int(r["id"]),
            "label": f"G{int(r['id'])}",
            "thread_id": r["thread_id"],
            "type": r["type"],
            "content": r["content"],
            "delegation_id": r.get("delegation_id"),
            "ts_epoch": float(r["ts_epoch"]) if r.get("ts_epoch") is not None else None,
        }
        for r in rows
    ]

    b = STATE.board(board_id)
    render_entries = [
        {
            "ts": float(r["ts_epoch"]) if r.get("ts_epoch") is not None else 0.0,
            "thread_id": r["thread_id"],
            "type": r["type"],
            "content": r["content"],
            "delegation_id": r.get("delegation_id"),
            "_expires_at": None,
            "_label": f"G{int(r['id'])}",
            "_has_detail": bool(r.get("has_detail")),
            "_changed_by": r.get("changed_by"),
            "_changed_ts": r.get("changed_at"),
        }
        for r in rows
    ]
    try:
        rendered = b.format_for_prompt(render_entries, history=True)
        idx = unfold_mod.render_index(render_entries)
        if idx:
            rendered = rendered + "\n\n" + idx
    except Exception:
        rendered = ""
    out: Dict[str, Any] = {
        "board_id": board_id,
        "words": words,
        "total": total,
        "returned": len(entries),
        "truncated": total > len(entries),
        "rendered": rendered,
        "entries": entries,
    }
    return out


@app.get("/snapshot")
async def get_snapshot(
    viewer: str = Query(..., description="Agent identity of the reader"),
    boards: str = Query(..., description="Comma-separated board ids"),
    fresh: bool = Query(False, description="Include previously delivered notes for a fresh session"),
    x_internal_auth: str = Header(''),
) -> Dict[str, Any]:
    board_ids = [b.strip() for b in (boards or "").split(",") if b.strip()]
    if not board_ids:
        raise HTTPException(status_code=400, detail="boards must be non-empty")
    for bid in board_ids:
        _authorize(viewer, bid, x_internal_auth)

    snaps, at = await STATE.snapshot_many(board_ids)
    # Turn starts consume unread gists; explicit board_read returns the live view.
    out: Dict[str, Any] = {}
    for bid in board_ids:
        b = STATE.board(bid)
        phase = STATE.run_phases.get(bid)
        snap = [e for e in snaps[bid] if not _is_run_phase(e)]
        newest = max((_gist_id(e) for e in snap), default=0)
        if fresh:
            snap = [e for e in snap if e.get("type") != DELETED]
        else:
            snap = b.news(viewer, await _get_board_cursor(viewer, bid), snap)
        entries = b._select_entries(snap)
        rendered = b.format_for_prompt(entries)
        idx = unfold_mod.render_index(entries)
        if idx:
            rendered = rendered + "\n\n" + idx
        out[bid] = {"rendered": _with_run_phase(bid, rendered, phase)}

        try:
            # Past every note this snapshot considered: one it folded into another or left out as an
            # expired claim is not news at the next turn either.
            await _advance_board_cursor(viewer, bid, newest)
            if phase:
                await _advance_board_cursor(viewer, _phase_cursor_key(bid), _gist_id(phase))
                await _retire_run_phase_events(viewer, bid, _gist_id(phase))
        except Exception:
            pass
    return {"viewer": viewer, "snapshot_at": at, "boards": out}


@app.get("/board/{board_id}/unfold")
async def get_unfold(
    board_id: str,
    viewer: str = Query(...),
    labels: str = Query(..., description="Comma-separated gist labels, e.g. G12,G7"),
    x_internal_auth: str = Header(''),
) -> Dict[str, Any]:
    _authorize(viewer, board_id, x_internal_auth)
    requested = [label for label in labels.split(",") if label.strip()]
    if not requested:
        raise HTTPException(status_code=400, detail="labels must be non-empty")
    became = {number: text for number in map(unfold_mod.parse_label, requested[:unfold_mod.MAX_UNFOLD_LABELS])
              if number is not None and (text := _became(board_id, number))}
    return {"board_id": board_id, **unfold_mod.unfold(requested, STATE.details.get(board_id, {}), became)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=LISTEN_HOST, port=LISTEN_PORT, log_level="info", proxy_headers=False, workers=1)
