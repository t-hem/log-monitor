"""SQLite state (REL-1). The model holds none; everything that must survive a
restart is here.

Calls are short and synchronous; async callers wrap them in
``asyncio.to_thread``. One connection is shared behind a lock.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS file_offsets (
    source_id   TEXT NOT NULL,
    dev         INTEGER NOT NULL,
    inode       INTEGER NOT NULL,
    path        TEXT NOT NULL,       -- last name the file was seen under
    offset      INTEGER NOT NULL,    -- bytes judged so far
    head_len    INTEGER NOT NULL,    -- bytes covered by head_hash
    head_hash   TEXT NOT NULL,       -- guards against inode reuse
    updated_at  REAL NOT NULL,
    PRIMARY KEY (source_id, dev, inode)
);

CREATE TABLE IF NOT EXISTS evaluations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id      TEXT NOT NULL,
    started_at     REAL NOT NULL,
    latency_ms     INTEGER NOT NULL,
    model          TEXT NOT NULL,
    lines          INTEGER NOT NULL,
    dropped_lines  INTEGER NOT NULL,
    triggered      INTEGER NOT NULL,
    status         TEXT NOT NULL,    -- ok | invalid_output | model_error
    window_status  TEXT,             -- normal | notable | problem
    findings       TEXT NOT NULL,    -- JSON: findings that passed citation checks
    rejected       TEXT NOT NULL,    -- JSON: findings dropped (bad citations)
    raw_output     TEXT,
    error          TEXT
);
CREATE INDEX IF NOT EXISTS evaluations_source ON evaluations (source_id, started_at);

-- Incidents (INC-1, INC-5). At most one unresolved incident per
-- (source, key); a recurrence after resolution is a new row that links to
-- the resolved one through recurrence_of.
CREATE TABLE IF NOT EXISTS incidents (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id        TEXT NOT NULL,
    incident_key     TEXT NOT NULL,
    state            TEXT NOT NULL,  -- open | escalated | acknowledged | resolved | muted
    severity         TEXT NOT NULL,  -- highest seen
    category         TEXT NOT NULL,
    summary          TEXT NOT NULL,  -- latest observation
    first_seen       REAL NOT NULL,
    last_seen        REAL NOT NULL,
    occurrences      INTEGER NOT NULL,
    escalated_at     REAL,
    resolved_at      REAL,
    resolution_note  TEXT,
    recurrence_of    INTEGER REFERENCES incidents (id)
);
CREATE UNIQUE INDEX IF NOT EXISTS incidents_one_unresolved
    ON incidents (source_id, incident_key) WHERE state != 'resolved';

CREATE TABLE IF NOT EXISTS incident_evidence (
    incident_id  INTEGER NOT NULL REFERENCES incidents (id),
    evidence_id  TEXT NOT NULL,
    line         TEXT NOT NULL,
    seen_at      REAL NOT NULL,
    PRIMARY KEY (incident_id, evidence_id)
);

CREATE TABLE IF NOT EXISTS incident_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id  INTEGER NOT NULL REFERENCES incidents (id),
    at           REAL NOT NULL,
    kind         TEXT NOT NULL,  -- opened | occurrence | escalated | held | acknowledged | resolved | muted | unmuted | delivered
    detail       TEXT
);
CREATE INDEX IF NOT EXISTS incident_events_incident ON incident_events (incident_id, at);

-- Escalations waiting to be delivered (ESC-4). Nothing is lost while the
-- notifier is down: rows stay until sent.
CREATE TABLE IF NOT EXISTS outbox (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id      INTEGER NOT NULL REFERENCES incidents (id),
    kind             TEXT NOT NULL,  -- escalation | follow_up
    payload          TEXT NOT NULL,  -- JSON message
    created_at       REAL NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  REAL NOT NULL,
    sent_at          REAL,
    delivery_ref     TEXT,           -- notifier's id for the sent message
    delivery_detail  TEXT,           -- what the far end said (e.g. whether it woke the recipient)
    uncertain        INTEGER NOT NULL DEFAULT 0,  -- last attempt may have been delivered
    refused_at       REAL,           -- refused for good: not retried until requeued
    last_error       TEXT
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox (sent_at, next_attempt_at);

CREATE TABLE IF NOT EXISTS journal_cursors (
    source_id   TEXT PRIMARY KEY,
    cursor      TEXT NOT NULL,       -- last judged journal entry
    updated_at  REAL NOT NULL
);
"""


@dataclass(frozen=True)
class StoredOffset:
    source_id: str
    dev: int
    inode: int
    path: str
    offset: int
    head_len: int
    head_hash: str


class Database:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One transaction on the shared connection, under its lock."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def query(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    # -- offsets (SRC-4) ---------------------------------------------------

    def offsets_for(self, source_id: str) -> list[StoredOffset]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT source_id, dev, inode, path, offset, head_len, head_hash"
                " FROM file_offsets WHERE source_id = ?",
                (source_id,),
            ).fetchall()
        return [StoredOffset(**dict(r)) for r in rows]

    def save_offsets(self, offsets: list[StoredOffset]) -> None:
        if not offsets:
            return
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.executemany(
                    "INSERT INTO file_offsets"
                    " (source_id, dev, inode, path, offset, head_len, head_hash, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (source_id, dev, inode) DO UPDATE SET"
                    " path = excluded.path, offset = excluded.offset,"
                    " head_len = excluded.head_len, head_hash = excluded.head_hash,"
                    " updated_at = excluded.updated_at",
                    [
                        (o.source_id, o.dev, o.inode, o.path, o.offset, o.head_len, o.head_hash, now)
                        for o in offsets
                    ],
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def forget_offset(self, source_id: str, dev: int, inode: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM file_offsets WHERE source_id = ? AND dev = ? AND inode = ?",
                (source_id, dev, inode),
            )

    # -- journal cursors (SRC-5) -------------------------------------------

    def journal_cursor(self, source_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT cursor FROM journal_cursors WHERE source_id = ?", (source_id,)
            ).fetchone()
        return row["cursor"] if row else None

    def save_journal_cursor(self, source_id: str, cursor: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO journal_cursors (source_id, cursor, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (source_id) DO UPDATE SET cursor = excluded.cursor,"
                " updated_at = excluded.updated_at",
                (source_id, cursor, time.time()),
            )

    # -- evaluations (UI-1 model stats, later EVAL reports) ----------------

    def record_evaluation(
        self,
        *,
        source_id: str,
        started_at: float,
        latency_ms: int,
        model: str,
        lines: int,
        dropped_lines: int,
        triggered: bool,
        status: str,
        window_status: str | None,
        findings: list[dict],
        rejected: list[dict],
        raw_output: str | None,
        error: str | None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO evaluations (source_id, started_at, latency_ms, model, lines,"
                " dropped_lines, triggered, status, window_status, findings, rejected,"
                " raw_output, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id, started_at, latency_ms, model, lines, dropped_lines,
                    int(triggered), status, window_status, json.dumps(findings),
                    json.dumps(rejected), raw_output, error,
                ),
            )
            return int(cur.lastrowid)

    def evaluations(self, source_id: str | None = None, limit: int = 50) -> list[dict]:
        sql = "SELECT * FROM evaluations"
        args: tuple = ()
        if source_id:
            sql += " WHERE source_id = ?"
            args = (source_id,)
        sql += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, (*args, limit)).fetchall()
        return [dict(r) for r in rows]
