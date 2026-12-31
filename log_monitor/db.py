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

SCHEMA_VERSION = 3

# Columns added to evaluations after it first shipped; added on open when missing.
EVALUATION_COLUMNS = {
    "input_tokens": "INTEGER NOT NULL DEFAULT 0",
    "output_tokens": "INTEGER NOT NULL DEFAULT 0",
    "cached_tokens": "INTEGER NOT NULL DEFAULT 0",  # prompt tokens served from the server's cache
    "chunks": "INTEGER NOT NULL DEFAULT 1",  # model turns for this window
    "context_tokens": "INTEGER NOT NULL DEFAULT 0",  # conversation size afterwards
    "resets": "INTEGER NOT NULL DEFAULT 0",  # conversation restarts during this window
    "ignored_lines": "INTEGER NOT NULL DEFAULT 0",
    "unjudged_lines": "INTEGER NOT NULL DEFAULT 0",  # lines in turns that failed validation
    "wait_ms": "INTEGER NOT NULL DEFAULT 0",  # window ready -> model call started
    "lag_ms": "INTEGER NOT NULL DEFAULT 0",  # first line read -> judged
    "backlog_windows": "INTEGER NOT NULL DEFAULT 0",  # other windows waiting in the lane
}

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
    -- more columns are added by EVALUATION_COLUMNS below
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
    kind         TEXT NOT NULL,  -- opened | occurrence | escalated | held | acknowledged | resolved | muted | unmuted | reopened | delivered | reply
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

-- Line patterns per source per local day (patterns.py), for the prompt's
-- noise hints and the daily log report.
CREATE TABLE IF NOT EXISTS pattern_counts (
    source_id   TEXT NOT NULL,
    day         TEXT NOT NULL,       -- YYYY-MM-DD, local time
    pattern     TEXT NOT NULL,
    count       INTEGER NOT NULL,
    sample      TEXT NOT NULL,       -- the first line seen with this pattern that day
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL,
    PRIMARY KEY (source_id, day, pattern)
);

CREATE TABLE IF NOT EXISTS line_counts (
    source_id   TEXT NOT NULL,
    hour        INTEGER NOT NULL,    -- unix time of the hour's start
    lines       INTEGER NOT NULL,
    errors      INTEGER NOT NULL,
    warnings    INTEGER NOT NULL,
    chars       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (source_id, hour)
);

-- One row per source per minute the monitor was reading it (coverage).
CREATE TABLE IF NOT EXISTS coverage_minutes (
    source_id   TEXT NOT NULL,
    minute      INTEGER NOT NULL,    -- unix time // 60
    missing     INTEGER NOT NULL,    -- 1 = the file or journal could not be read
    PRIMARY KEY (source_id, minute)
);

-- Metrics per day, per source / app / the monitor, kept so each report can
-- compare today with earlier days without opening old reports.
CREATE TABLE IF NOT EXISTS daily_metrics (
    scope       TEXT NOT NULL,       -- source id, "app:<name>" or "monitor"
    day         TEXT NOT NULL,
    metric      TEXT NOT NULL,
    value       REAL NOT NULL,
    PRIMARY KEY (scope, day, metric)
);

-- Liveness for the watchdog: written by the running monitor.
CREATE TABLE IF NOT EXISTS monitor_state (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  REAL NOT NULL
);

-- Acknowledgement statuses on the monitor's Relay messages already applied
-- to their incidents (wakes.py), so a repeated wake changes nothing twice.
CREATE TABLE IF NOT EXISTS relay_acks (
    message_id      INTEGER NOT NULL,
    participant_id  TEXT NOT NULL,
    status          TEXT NOT NULL,
    at              REAL NOT NULL,
    applied_at      REAL NOT NULL,
    PRIMARY KEY (message_id, participant_id, status, at)
);

-- Findings dropped by a drop_findings rule with count_as (pipeline.py):
-- never incidents, only counted per day in the daily log report.
CREATE TABLE IF NOT EXISTS finding_counts (
    source_id   TEXT NOT NULL,
    day         TEXT NOT NULL,       -- YYYY-MM-DD, local time
    label       TEXT NOT NULL,
    count       INTEGER NOT NULL,
    last_seen   REAL NOT NULL,
    last_summary TEXT NOT NULL,
    PRIMARY KEY (source_id, day, label)
);

-- Daily log reports written and posted (report.py).
CREATE TABLE IF NOT EXISTS daily_reports (
    app         TEXT NOT NULL,
    day         TEXT NOT NULL,
    path        TEXT NOT NULL,
    written_at  REAL NOT NULL,
    summary     TEXT NOT NULL,       -- one line, also used in the post
    posted_at   REAL,
    post_ref    TEXT,
    last_error  TEXT,
    PRIMARY KEY (app, day)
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
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(evaluations)")}
            for col, decl in EVALUATION_COLUMNS.items():
                if col not in have:
                    self._conn.execute(f"ALTER TABLE evaluations ADD COLUMN {col} {decl}")
            # Who made a state change (a Relay username, or the web UI).
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(incident_events)")}
            if "actor" not in have:
                self._conn.execute("ALTER TABLE incident_events ADD COLUMN actor TEXT")
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(incidents)")}
            if "resolved_by" not in have:
                self._conn.execute("ALTER TABLE incidents ADD COLUMN resolved_by TEXT")
            have = {r[1] for r in self._conn.execute("PRAGMA table_info(line_counts)")}
            if "chars" not in have:
                self._conn.execute("ALTER TABLE line_counts ADD COLUMN chars INTEGER NOT NULL DEFAULT 0")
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

    def count_finding(self, source_id: str, day: str, label: str, now: float, summary: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO finding_counts (source_id, day, label, count, last_seen, last_summary)"
                " VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT (source_id, day, label) DO UPDATE SET"
                " count = count + 1, last_seen = excluded.last_seen, last_summary = excluded.last_summary",
                (source_id, day, label, now, summary[:500]),
            )

    def set_state(self, key: str, value: str, now: float) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO monitor_state (key, value, updated_at) VALUES (?, ?, ?)"
                      " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                      (key, value, now))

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
        **extra: int,
    ) -> int:
        bad = set(extra) - set(EVALUATION_COLUMNS)
        if bad:
            raise ValueError(f"unknown evaluation fields: {sorted(bad)}")
        cols = list(extra)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO evaluations (source_id, started_at, latency_ms, model, lines,"
                " dropped_lines, triggered, status, window_status, findings, rejected,"
                " raw_output, error" + "".join(f", {c}" for c in cols) + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
                + ", ?" * len(cols) + ")",
                (
                    source_id, started_at, latency_ms, model, lines, dropped_lines,
                    int(triggered), status, window_status, json.dumps(findings),
                    json.dumps(rejected), raw_output, error, *[extra[c] for c in cols],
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
