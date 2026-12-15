# Serve shared context over HTTP, persisting every admitted gist in MySQL.
# Turn-start snapshots and MCP notices share delivery cursors; the recent board
# is an in-memory view, while grep searches the complete persisted history.

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import re
import secrets
import stat
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiomysql
from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from shared_lessons import SharedLessons, VALID_TYPES
from verifier import verify_note
import unfold as unfold_mod
import gquery

MYSQL_DSN = os.environ["MYSQL_DSN"]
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
RESERVED_EVENT_KINDS = ('dm', 'post', 'group', 'post_edited', 'post_deleted', 'run_phase', 'group_message_history')

BOARD_OPERATOR = os.environ.get("BOARD_OPERATOR", "harness")

_GREP_DEFAULT_LIMIT = int(os.environ.get("BOARD_GREP_DEFAULT_LIMIT", "500"))
_GREP_MAX_LIMIT = int(os.environ.get("BOARD_GREP_MAX_LIMIT", "500"))
_GREP_MAX_TERMS = int(os.environ.get("BOARD_GREP_MAX_TERMS", "50"))

CLAIM_TTL_SECONDS = float(os.environ.get("BOARD_CLAIM_TTL_SECONDS", "3600"))

PENDING_LEASE_SECONDS = 30.0


def _parse_dsn(dsn: str) -> Dict[str, Any]:
    body = dsn.split("://", 1)[1] if "://" in dsn else dsn
    auth, _, tail = body.partition("@")
    user, _, password = auth.partition(":")
    host_port, _, db = tail.partition("/")
    host, _, port = host_port.partition(":")
    return {
        "user": user,
        "password": password or "",
        "host": host or "127.0.0.1",
        "port": int(port) if port else 3306,
        "db": db,
        "autocommit": True,
    }


class State:
    # Recent render state and long details are rebuilt from the database at startup.
    def __init__(self) -> None:
        self.pool: Optional[aiomysql.Pool] = None
        self.boards: Dict[str, SharedLessons] = {}
        self.details: Dict[str, Dict[int, str]] = {}
        self.write_locks: Dict[str, asyncio.Lock] = {}
        self.run_phases: Dict[str, Dict[str, Any]] = {}

    def board(self, board_id: str) -> SharedLessons:
        b = self.boards.get(board_id)
        if b is None:
            b = SharedLessons(
                task_id=board_id,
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
        # Replay admission rules so patch replacement and failure status survive restarts.
        async with self.pool.acquire() as conn:
            async with conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(
                    "SELECT id, board_id, thread_id, type, content, "
                    "ts_epoch, expires_at, delegation_id, detail "
                    "FROM board_gists ORDER BY id"
                )
                rows = await cur.fetchall()
        earliest: Dict[str, float] = {}
        for r in rows:
            b = self.board(r["board_id"])
            gid = int(r["id"])
            _bts = float(r["ts_epoch"])
            _bid = r["board_id"]
            if _bts < earliest.get(_bid, float("inf")):
                earliest[_bid] = _bts
            detail = r.get("detail")
            if detail:
                self.details.setdefault(r["board_id"], {})[gid] = detail
            entry = {
                "ts": float(r["ts_epoch"]),
                "thread_id": r["thread_id"],
                "type": r["type"],
                "content": r["content"],
                "delegation_id": r.get("delegation_id"),
                "_expires_at": (float(r["expires_at"]) if r["expires_at"] is not None else None),
                "_label": f"G{gid}",
                "_has_detail": bool(detail),
            }
            b._admit(entry)
            if _is_run_phase(entry):
                self.run_phases[r["board_id"]] = entry

        for bid, ts0 in earliest.items():
            b = self.boards.get(bid)
            if b is not None:
                b._start_time = min(b._start_time, ts0)


STATE = State()


class NoteIn(BaseModel):
    thread_id: str = Field(..., description="Agent identity, e.g. 'pbench-worker3'")
    type: str = Field(..., description="A note (FACT/OBSERVED/FAIL/CLAIM/PATCH_SUMMARY/SUGGESTION) or a worker lifecycle event")
    turn_id: Optional[str] = Field(None, max_length=96)
    content: str
    delegation_id: Optional[str] = Field(None, max_length=128)
    ttl_seconds: Optional[float] = None
    # Kept in memory for the run and relayed to the skills whole: bounded well inside their 16 MiB.
    detail: Optional[str] = Field(None, max_length=1 << 20)


class SystemEventIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=255)
    agents: List[str]
    kind: str
    summary: str
    # raw.prompt: the notice is the agent's next prompt, alone and as written, never shown mid-turn.
    raw: Dict[str, Any] = Field(default_factory=dict)


class NoteOut(BaseModel):
    status: str
    reason: Optional[str] = None
    gist_id: Optional[int] = None
    label: Optional[str] = None


def _same_secret(given: str, expected: str) -> bool:
    # As bytes: compare_digest refuses text outside ASCII, which a header may carry.
    return secrets.compare_digest(given.encode(), expected.encode())


def _system_auth(x_internal_auth: str) -> None:
    auth = os.environ.get('SECRET_SERVICE_INTERNAL_AUTH')
    if not auth or not _same_secret(x_internal_auth, auth):
        raise HTTPException(status_code=401, detail='system authentication required')


def _operator_auth(request: Request, x_internal_auth: str) -> None:
    """The operator identity belongs to the harness alone. Its skills hold the internal secret (they
    reach the board through the relay in the identity service's container), and a caller inside
    this container is the host's operator. Workers have neither."""
    client = request.client.host if request.client else ''
    try:
        local = ipaddress.ip_address(client).is_loopback
    except ValueError:
        local = False
    if not local:
        _system_auth(x_internal_auth)


def _authorize(agent: str, board_id: str, request: Request, x_internal_auth: str = '') -> None:
    # A member's identity is the caller's word within the private service network; the operator's is not.
    if agent == BOARD_OPERATOR:
        _operator_auth(request, x_internal_auth)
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
                        detail: Optional[str] = None) -> int:
    # Persist a new row even when the recent view replaces an older patch summary.
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO board_gists "
                "(board_id, thread_id, type, content, ts_epoch, expires_at, "
                " delegation_id, detail) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    board_id,
                    entry["thread_id"],
                    entry["type"],
                    entry["content"],
                    entry["ts"],
                    entry.get("_expires_at"),
                    entry.get("delegation_id"),
                    detail,
                ),
            )
            return int(cur.lastrowid)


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
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            # Started: a turn is in flight (its kickoff's, perhaps) or one was delivered.
            await cur.execute("SELECT DISTINCT agent FROM events WHERE agent IN ("
                              + ", ".join(["%s"] * len(members)) + ") AND (state = 'sending' "
                              "OR (state = 'sent' AND sent_at IS NOT NULL))", tuple(members))
            started = sorted(row[0] for row in await cur.fetchall())
            for agent in started:
                payload = dict(event_id=event_id, source='system', target_agent=agent, kind='run_phase',
                    summary=summary, observed_at=now, raw=dict(board_id=board_id, gist_id=_gist_id(entry)))
                await cur.execute("INSERT IGNORE INTO events (dedup_key, source, agent, payload, created_at) "
                    "VALUES (%s, 'system', %s, %s, %s)", (event_id, agent, json.dumps(payload), now))
        await conn.commit()


async def _retire_run_phase_events(agent: str, board_id: str, gist_id: int) -> None:
    """The agent saw the board's phase: its router must not start a turn just to show it again."""
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT IGNORE INTO shown (event_id, agent) SELECT id, agent FROM events "
                " WHERE agent = %s AND state = 'pending' "
                "   AND JSON_UNQUOTE(JSON_EXTRACT(payload, '$.kind')) = 'run_phase' "
                "   AND JSON_UNQUOTE(JSON_EXTRACT(payload, '$.raw.board_id')) = %s "
                "   AND CAST(JSON_EXTRACT(payload, '$.raw.gist_id') AS UNSIGNED) <= %s",
                (agent, board_id, gist_id),
            )
        await conn.commit()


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


def _current_turn(agent: str) -> Optional[Dict[str, Any]]:
    """The worker's current turn, else None. The file is in the worker's own directory and read on the board's
    only event loop: it is opened without following a link and without waiting, and only a small regular
    file holding a turn is one."""
    root = Path(os.environ.get('BOARD_ACP_ROOT', '/data/acp')).resolve()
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
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT gist_id FROM board_cursor WHERE agent=%s AND board_id=%s",
                (agent, board_id),
            )
            row = await cur.fetchone()
    return int(row[0]) if row else 0


async def _advance_board_cursor(agent: str, board_id: str, gist_id: int) -> None:
    if gist_id <= 0:
        return
    # Concurrent snapshot and shim acknowledgements must never move a cursor back.
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO board_cursor (agent, board_id, gist_id) VALUES (%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE gist_id = GREATEST(gist_id, VALUES(gist_id))",
                (agent, board_id, int(gist_id)),
            )
        await conn.commit()


async def _claim_pending_lease(agent: str) -> Optional[str]:
    # One short lease prevents simultaneous MCP wrappers from draining the same notices.
    token = secrets.token_hex(16)
    now = time.time()
    until = now + PENDING_LEASE_SECONDS
    acquired = False
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE pending_leases SET lease_token=%s, lease_until=%s "
                "WHERE agent=%s AND lease_until <= %s",
                (token, until, agent, now),
            )
            acquired = cur.rowcount == 1
            if not acquired:
                await cur.execute(
                    "INSERT IGNORE INTO pending_leases "
                    "(agent, lease_token, lease_until) VALUES (%s,%s,%s)",
                    (agent, token, until),
                )
                acquired = cur.rowcount == 1
        await conn.commit()
    return token if acquired else None


async def _release_pending_lease(agent: str, token: str) -> None:
    # An expired holder cannot release a newer wrapper's lease.
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM pending_leases WHERE agent=%s AND lease_token=%s",
                (agent, token),
            )
        await conn.commit()


# Every table is defined once, in core/docker/mysql-init/, which MySQL applies to a fresh data
# directory. The board creates none: one that is missing, or lacks a column the board reads, is reported at
# startup.
_TABLES = {
    'events': ('id', 'agent', 'payload', 'state', 'created_at'),
    'board_gists': ('id', 'board_id', 'thread_id', 'type', 'content', 'ts_epoch', 'expires_at', 'delegation_id',
                    'detail'),
    'shown': ('event_id', 'agent'),
    'pending_leases': ('agent', 'lease_token', 'lease_until'),
    'board_cursor': ('agent', 'board_id', 'gist_id'),
}
_NO_SUCH_TABLE = 1146
_NO_SUCH_COLUMN = 1054


async def _require_schema() -> None:
    missing = []
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            for table, columns in _TABLES.items():
                try:
                    await cur.execute(f"SELECT {', '.join(columns)} FROM {table} LIMIT 0")
                except aiomysql.Error as error:
                    if not error.args or error.args[0] not in (_NO_SUCH_TABLE, _NO_SUCH_COLUMN):
                        raise
                    missing.append(f"{table} ({error.args[1]})" if len(error.args) > 1 else table)
    if missing:
        raise SystemExit("board: the database lacks what the board reads: " + "; ".join(missing)
                         + "; start MySQL on a fresh data directory with core/docker/mysql-init/")


app = FastAPI(title="agensh-board", version="0.1.0")


@app.on_event("startup")
async def _startup() -> None:
    kwargs = _parse_dsn(MYSQL_DSN)
    delays = [1, 2, 3, 5, 8, 13, 21]
    last: Exception | None = None
    for i, d in enumerate([0, *delays]):
        if d:
            await asyncio.sleep(d)
        try:
            _pool_max = int(os.environ.get("BOARD_MYSQL_POOL_MAX", "32"))
            STATE.pool = await aiomysql.create_pool(
                minsize=1, maxsize=_pool_max, **kwargs)
            break
        except Exception as e:
            last = e
            print(f"[board] mysql connect attempt {i + 1} failed: {e}", flush=True)
    if STATE.pool is None:
        raise SystemExit(f"board: cannot reach mysql after retries: {last}")
    await _require_schema()
    await STATE.hydrate()


@app.on_event("shutdown")
async def _shutdown() -> None:
    if STATE.pool is not None:
        STATE.pool.close()
        await STATE.pool.wait_closed()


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
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            for agent in sorted(set(event.agents)):
                payload = dict(event_id=event.event_id, source='system', target_agent=agent,
                    kind=event.kind, summary=event.summary, observed_at=now, raw=event.raw)
                await cur.execute("INSERT IGNORE INTO events (dedup_key, source, agent, payload, created_at) "
                    "VALUES (%s, 'system', %s, %s, %s)",
                    (event.event_id, agent, json.dumps(payload), now))
        await conn.commit()
    return {'queued': len(set(event.agents))}



@app.get("/system/queue/{agent}")
async def get_system_queue(agent: str, x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """How many events are still to be delivered to an agent's current account, for the harness."""
    _system_auth(x_internal_auth)
    account = (_current_turn(agent) or {}).get('username')
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM events WHERE agent = %s "
                " AND (state IN ('pending','sending','retrying') "
                "      OR (state = 'failed' AND attempts < 5 AND next_retry_at IS NOT NULL)) "
                " AND (%s IS NULL OR JSON_UNQUOTE(JSON_EXTRACT(payload, '$.raw.worker_account')) IS NULL "
                "      OR JSON_UNQUOTE(JSON_EXTRACT(payload, '$.raw.worker_account')) = %s)",
                (agent, account, account))
            row = await cur.fetchone()
    return {'agent': agent, 'pending': int(row[0]) if row else 0}


@app.get("/system/board/{board_id}/newest")
async def get_system_newest(board_id: str, thread: str = Query(...), x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """The number of the newest note an agent has on a board (0 without one), for the harness."""
    _system_auth(x_internal_auth)
    async with STATE.pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT COALESCE(MAX(id), 0) FROM board_gists WHERE board_id = %s AND thread_id = %s",
                              (board_id, thread))
            row = await cur.fetchone()
    return {'board_id': board_id, 'thread': thread, 'gist_id': int(row[0]) if row else 0}


@app.get("/system/board/{board_id}/entries")
async def get_system_entries(board_id: str, after: int = 0, limit: int = 200,
                             x_internal_auth: str = Header('')) -> Dict[str, Any]:
    """The entries a board received after one, oldest first, for the harness: they trigger its skills."""
    _system_auth(x_internal_auth)
    async with STATE.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id, thread_id, type, content, detail, ts_epoch FROM board_gists "
                " WHERE board_id = %s AND id > %s ORDER BY id LIMIT %s",
                (board_id, int(after), max(1, min(500, int(limit)))))
            rows = list(await cur.fetchall())
    return {'board_id': board_id, 'entries': [
        dict(id=int(row['id']), thread=row['thread_id'], type=row['type'], content=row['content'],
             detail=row['detail'], at_ms=int(float(row['ts_epoch']) * 1000)) for row in rows]}


@app.get("/pending/{agent}")
async def get_pending(agent: str, limit: int = 50) -> Dict[str, Any]:
    # Only new DM posts, the harness's notices and peer gists use this path; edits/reactions stay queued,
    # and so does a notice that is to be the agent's next prompt (raw.prompt).
    _require_queue(agent)
    lease_token = await _claim_pending_lease(agent)
    if lease_token is None:
        return {"agent": agent, "notices": []}

    async with STATE.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT e.id, e.payload FROM events e "
                " LEFT JOIN shown s ON s.event_id = e.id AND s.agent = e.agent "
                " WHERE e.agent = %s AND e.state = 'pending' "
                "   AND ((e.source = 'mattermost' AND JSON_UNQUOTE(JSON_EXTRACT(e.payload, '$.kind')) = 'dm') "
                "        OR JSON_EXTRACT(e.payload, '$.urgent') = true "
                "        OR (e.source = 'system' "
                "            AND JSON_UNQUOTE(JSON_EXTRACT(e.payload, '$.kind')) NOT IN ('run_phase') "
                "            AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(e.payload, '$.raw.prompt')), 'false') <> 'true')) "
                "   AND s.event_id IS NULL "
                " ORDER BY e.id ASC LIMIT %s",
                (agent, max(1, min(200, int(limit)))),
            )
            rows = list(await cur.fetchall())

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
        fresh = [e for e in snap if not _is_run_phase(e)
                 and _gist_id(e) > cursor and e.get("thread_id") != agent]
        phase = STATE.run_phases.get(bid)
        if phase and _gist_id(phase) > await _get_board_cursor(agent, _phase_cursor_key(bid)):
            fresh.append(phase)
        fresh.sort(key=_gist_id)
        b = STATE.board(bid)
        rendered: List[Dict[str, Any]] = []
        for e in fresh:
            try:
                line = _run_phase_text(bid, e) if _is_run_phase(e) else b.format_entry_line(e, now_ts)
            except Exception:
                break
            prefix = "p" if _is_run_phase(e) else "g"
            notices.append({"id": f"{prefix}{_gist_id(e)}", "text": line})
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
        return {"recorded": 0}
    if event_ids:
        async with STATE.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT IGNORE INTO shown (event_id, agent) VALUES (%s, %s)",
                    [(i, agent) for i in event_ids],
                )
            await conn.commit()
    if gist_ids or phase_ids:
        # Gist ids are global, but cursors are per board. Resolve each ack to its
        # actual board rather than pushing every board to the global maximum;
        # otherwise a temporarily unreadable board can lose lower-numbered gists.
        all_gist_ids = gist_ids + phase_ids
        placeholders = ",".join(["%s"] * len(all_gist_ids))
        async with STATE.pool.acquire() as conn:
            async with conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(
                    f"SELECT id, board_id, thread_id, type, delegation_id FROM board_gists WHERE id IN ({placeholders})",
                    tuple(all_gist_ids),
                )
                gist_rows = list(await cur.fetchall())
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
            await _advance_board_cursor(agent, bid, top)
        for bid, top in phases.items():
            await _retire_run_phase_events(agent, bid, top)
    if lease_token is not None:
        # The mutex was acquired before /pending read anything, so after all
        # retirement writes above commit there is no stale losing reader to race
        # this release. Token matching protects a newer post-expiry owner.
        await _release_pending_lease(agent, lease_token)
    return {"recorded": len(event_ids) + len(gist_ids) + len(phase_ids)}



@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    return {"ok": True, "boards": list(STATE.boards.keys())}


@app.post("/board/{board_id}/note", response_model=NoteOut)
async def post_note(board_id: str, note: NoteIn, request: Request, x_internal_auth: str = Header('')) -> NoteOut:
    _authorize(note.thread_id, board_id, request, x_internal_auth)
    clean, status = verify_note({"type": note.type, "content": note.content})
    if clean is None:
        return NoteOut(status="rejected", reason=status)
    try:
        # Text the database cannot store (a lone surrogate, say) would fail every later read of the board.
        clean["content"].encode("utf-8")
        (note.detail or "").encode("utf-8")
    except UnicodeEncodeError:
        return NoteOut(status="rejected", reason="invalid-text")
    marker = None
    if clean["type"] in ("PATCH_SUMMARY", "RETIRE"):
        root = Path(os.environ.get('BOARD_ACP_ROOT', '/data/acp')).resolve()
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
    b = STATE.board(board_id)
    async with STATE.write_locks.setdefault(board_id, asyncio.Lock()):
        # Keep admission, persisted ID assignment and detail caching ordered per board.
        entry = b.prepare(
            thread_id=note.thread_id,
            type=clean["type"],
            content=clean["content"],
            delegation_id=note.delegation_id,
            ttl_seconds=(
                note.ttl_seconds
                if note.ttl_seconds is not None
                else (CLAIM_TTL_SECONDS if clean["type"] == "CLAIM" else None)
            ),
        )
        if entry is None:
            return NoteOut(status="rejected", reason="admission-filter")
        # Recorded before it is shown: a note the history could not take changes nothing of the view (not the
        # patch it would have replaced there, nor the one it would have marked as failed).
        gid = await _persist_gist(board_id, entry, detail=note.detail)
        entry["_label"] = f"G{gid}"
        entry["_has_detail"] = bool(note.detail)
        await b.admit(entry)
        if note.detail:
            STATE.details.setdefault(board_id, {})[gid] = note.detail
        if _is_run_phase(entry):
            STATE.run_phases[board_id] = entry
    if _is_run_phase(entry):
        try:
            await _queue_run_phase(board_id, entry)
        except Exception as error:
            # The phase is pinned: busy workers still see it, idle ones at their next turn.
            print(f"[board] run phase G{gid} pinned without waking idle workers: {error}", flush=True)
    if marker:
        _publish_marker(marker, {"gist_id": gid, "board_id": board_id, "admitted_at_ms": int(time.time() * 1000)})
    return NoteOut(status="admitted", gist_id=gid, label=f"G{gid}")


@app.get("/board/{board_id}/read")
async def get_read(
    board_id: str,
    request: Request,
    viewer: str = Query(..., description="Agent identity of the reader"),
    x_internal_auth: str = Header(''),
) -> Dict[str, Any]:
    _authorize(viewer, board_id, request, x_internal_auth)
    board = STATE.board(board_id)
    entries = [e for e in await board.read() if not _is_run_phase(e)]
    rendered = board.format_for_prompt(entries)
    index = unfold_mod.render_index(entries)
    if index:
        rendered += "\n\n" + index
    return {"board_id": board_id, "rendered": _with_run_phase(board_id, rendered, STATE.run_phases.get(board_id))}


@app.post("/board/{board_id}/lifecycle")
async def post_lifecycle(board_id: str, request: Request, viewer: str = Query(...),
                         x_internal_auth: str = Header('')) -> Dict[str, Any]:
    _authorize(viewer, board_id, request, x_internal_auth)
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
async def get_read_all(board_id: str, request: Request, viewer: str = Query(...),
                       x_internal_auth: str = Header('')) -> Dict[str, Any]:
    _authorize(viewer, board_id, request, x_internal_auth)
    b = STATE.board(board_id)
    entries = await b.read_all()
    return {"board_id": board_id, "count": len(entries), "entries": entries}


@app.get("/board/{board_id}/grep")
async def get_grep(
    board_id: str,
    request: Request,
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
    _authorize(viewer, board_id, request, x_internal_auth)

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

    def _lit(term: str) -> str:
        # Search terms are literal substrings, including SQL LIKE wildcard characters.
        out = term.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        return f"%{out}%"

    where = ["board_id=%s"]
    params: List[Any] = [board_id]
    if node is not None:
        frag, ps = gquery.compile_sql(node, _lit)
        where.append(frag)
        params.extend(ps)
    if type_filter:
        where.append("type IN (" + ",".join(["%s"] * len(type_filter)) + ")")
        params.extend(type_filter)
    where_sql = " AND ".join(where)

    async with STATE.pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(f"SELECT COUNT(*) AS n FROM board_gists WHERE {where_sql}", params)
            row = await cur.fetchone()
            total = int((row or {}).get("n", 0))
            await cur.execute(
                "SELECT id, board_id, thread_id, type, content, delegation_id, ts_epoch, "
                "(detail IS NOT NULL AND detail <> '') AS has_detail "
                f"FROM board_gists WHERE {where_sql} ORDER BY id DESC LIMIT %s",
                params + [int(limit)],
            )
            rows = await cur.fetchall() or []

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
    request: Request,
    viewer: str = Query(..., description="Agent identity of the reader"),
    boards: str = Query(..., description="Comma-separated board ids"),
    fresh: bool = Query(False, description="Include previously delivered notes for a fresh session"),
    x_internal_auth: str = Header(''),
) -> Dict[str, Any]:
    board_ids = [b.strip() for b in (boards or "").split(",") if b.strip()]
    if not board_ids:
        raise HTTPException(status_code=400, detail="boards must be non-empty")
    for bid in board_ids:
        _authorize(viewer, bid, request, x_internal_auth)

    snaps, at = await STATE.snapshot_many(board_ids)
    # Turn starts consume unread gists; explicit board_read returns the live view.
    out: Dict[str, Any] = {}
    for bid in board_ids:
        b = STATE.board(bid)
        phase = STATE.run_phases.get(bid)
        snap = [e for e in snaps[bid] if not _is_run_phase(e)]
        if not fresh:
            _cur = await _get_board_cursor(viewer, bid)
            snap = [e for e in snap if _gist_id(e) > _cur]
        entries = b._select_entries(snap)
        rendered = b.format_for_prompt(entries)
        idx = unfold_mod.render_index(entries)
        if idx:
            rendered = rendered + "\n\n" + idx
        out[bid] = {"rendered": _with_run_phase(bid, rendered, phase)}

        try:
            # Past every note this snapshot considered: one it folded into another or left out as an
            # expired claim is not news at the next turn either.
            await _advance_board_cursor(
                viewer, bid, max((_gist_id(e) for e in snap), default=0)
            )
            if phase:
                await _advance_board_cursor(viewer, _phase_cursor_key(bid), _gist_id(phase))
                await _retire_run_phase_events(viewer, bid, _gist_id(phase))
        except Exception:
            pass
    return {"viewer": viewer, "snapshot_at": at, "boards": out}


@app.get("/board/{board_id}/unfold")
async def get_unfold(
    board_id: str,
    request: Request,
    viewer: str = Query(...),
    labels: str = Query(..., description="Comma-separated gist labels, e.g. G12,G7"),
    x_internal_auth: str = Header(''),
) -> Dict[str, Any]:
    _authorize(viewer, board_id, request, x_internal_auth)
    requested = [label for label in labels.split(",") if label.strip()]
    if not requested:
        raise HTTPException(status_code=400, detail="labels must be non-empty")
    return {"board_id": board_id, **unfold_mod.unfold(requested, STATE.details.get(board_id, {}))}


if __name__ == "__main__":
    import uvicorn
    # No proxy stands in front of the board: the peer address is the caller's, whatever headers it sends.
    uvicorn.run(app, host="0.0.0.0", port=LISTEN_PORT, log_level="info", proxy_headers=False)
