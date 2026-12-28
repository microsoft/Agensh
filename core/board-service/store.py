# The task's SQLite database, as the board service uses it: one connection, opened in WAL mode so that the
# routers (one process per worker, core/mini-router) read and write the same file beside it.

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterable, List, Sequence

SCHEMA = Path(__file__).resolve().with_name("schema.sql")
# How long a statement waits for another process's write to finish.
BUSY_TIMEOUT_MS = 30_000


def contains(content: Any, term: Any) -> int:
    """Whether `term` occurs in `content`, whatever the case of either (SQLite's LIKE folds ASCII only)."""
    return int(str(term or "").casefold() in str(content or "").casefold())


class Store:
    """Every statement commits on its own: the board's writes are single rows, ordered by the service's locks."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The service's handlers run on one event loop; autocommit keeps no transaction open between them.
        self.connection = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None,
                                          check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        self.connection.create_function("agensh_contains", 2, contains, deterministic=True)
        # A database of before notes could be changed has the notes' table without the columns for it.
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(board_gists)")}
        for name, kind in (("replaces", "INTEGER"), ("changed_by", "TEXT"), ("changed_at", "REAL")):
            if columns and name not in columns:
                self.connection.execute(f"ALTER TABLE board_gists ADD COLUMN {name} {kind}")
        self.connection.executescript(SCHEMA.read_text(encoding="utf-8"))

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self.connection.execute(sql, tuple(params))

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> sqlite3.Cursor:
        return self.connection.executemany(sql, [tuple(row) for row in rows])

    def rows(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        return self.connection.execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        return self.connection.execute(sql, tuple(params)).fetchone()

    def close(self) -> None:
        self.connection.close()
