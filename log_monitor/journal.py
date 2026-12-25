"""Following a systemd journal unit (SRC-5).

``JournalTailer`` gives the pipeline the same ``Line`` objects as the file
tailer, so windowing, the model call and checkpoints are unchanged. It runs
``journalctl -u UNIT -o json`` on each poll, starting after the last cursor
it read, and stops after ``MAX_ENTRIES_PER_POLL`` so a big backlog arrives
over several polls instead of all at once.

Mapping onto ``Line``:

- ``path`` is the unit name, so evidence ids read ``source:unit:seqnum``;
- ``key`` is ``(0, seqnum id)``: the journal's sequence-number series, so a
  series change (journal reset) inside one window still gives unique ids;
- ``offset`` is ``__SEQNUM`` and ``end`` is ``offset + 1``.

The durable position is the journal cursor of the last judged entry, stored
in ``journal_cursors``. A cursor journalctl no longer accepts (journal
vacuumed or reset) falls back to reading from the time the monitor started.

With a ``RemoteHost`` (remote.py) the same journalctl command runs on
another machine over ssh; cursors work the same way, so a dropped link
loses and repeats nothing.

Each line is formatted like ``journalctl -o short-iso`` with the priority
added: ``2026-12-20T10:01:02.123 err switchboard-daemon.sh[123]: message``.
Timestamps matter here because journal messages usually carry none, and the
model needs them to judge rates. systemd's own messages about the unit
(started, stopped, failed) are included by ``-u``.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from collections.abc import Sequence
from datetime import datetime

from log_monitor.db import Database
from log_monitor.remote import SSH_FAILED, RemoteHost
from log_monitor.tail import FileKey, Line

log = logging.getLogger("log_monitor")

MAX_ENTRIES_PER_POLL = 5000
POLL_TIMEOUT = 120.0  # hard limit on one journalctl run (a hung ssh link)
JOURNALCTL: tuple[str, ...] = ("journalctl",)
FIELDS = "MESSAGE,PRIORITY,SYSLOG_IDENTIFIER,_PID,_COMM"
PRIORITIES = ["emerg", "alert", "crit", "err", "warning", "notice", "info", "debug"]


def format_entry(entry: dict) -> str:
    try:
        ts = datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1e6)
        stamp = ts.isoformat(timespec="milliseconds")
    except (KeyError, ValueError):
        stamp = "?"
    try:
        prio = PRIORITIES[int(entry.get("PRIORITY", 6))]
    except (ValueError, IndexError):
        prio = "info"
    ident = entry.get("SYSLOG_IDENTIFIER") or entry.get("_COMM") or "?"
    pid = entry.get("_PID")
    who = f"{ident}[{pid}]" if pid else ident
    msg = entry.get("MESSAGE", "")
    if isinstance(msg, list):  # binary messages come as a byte array
        msg = bytes(b for b in msg if isinstance(b, int) and 0 <= b < 256).decode("utf-8", "replace")
    elif not isinstance(msg, str):
        msg = str(msg)
    msg = msg.rstrip("\n").replace("\n", "\\n")
    return f"{stamp} {prio} {who}: {msg}"


def cursor_time(cursor: str) -> float | None:
    """The realtime timestamp inside a journal cursor (``t=`` is hex µs)."""
    for part in cursor.split(";"):
        if part.startswith("t="):
            try:
                return int(part[2:], 16) / 1e6
            except ValueError:
                return None
    return None


def _seqnum_key(entry: dict) -> FileKey:
    sid = entry.get("__SEQNUM_ID") or ""
    if not sid:
        cursor = entry.get("__CURSOR", "")
        sid = next((p[2:] for p in cursor.split(";") if p.startswith("s=")), "")
    try:
        return (0, int(sid, 16))
    except ValueError:
        return (0, 0)


class JournalTailer:
    def __init__(
        self,
        source_id: str,
        unit: str,
        scope: str = "user",
        start_at: str = "end",
        cursor: str | None = None,
        command: Sequence[str] | None = None,
        clock=time.time,
        remote: RemoteHost | None = None,
        timeout: float = POLL_TIMEOUT,
        min_interval: float = 0.0,
        monotonic=time.monotonic,
    ):
        self.source_id = source_id
        self.unit = unit
        self.scope = scope
        self.start_at = start_at
        self.command = list(command or JOURNALCTL)
        self.remote = remote  # read over ssh on another machine (remote.py)
        self.timeout = timeout
        # Least time between two journalctl runs. The pipeline polls every
        # second, which is fine locally but would be an ssh connection a
        # second per remote source.
        self.min_interval = min_interval
        self._monotonic = monotonic
        self._last_run: float | None = None
        self.unreachable = False  # the last poll could not reach the remote host
        self._cursor = cursor  # last entry read (not necessarily judged)
        self._committed = cursor
        self._since: float | None = None
        if cursor is None and start_at == "end":
            self._since = clock()
        self._fallback_since = clock()
        self._read_cursors: dict[tuple[FileKey, int], tuple[int, str]] = {}  # (key, end) -> (order, cursor)
        self._order = 0
        self._counter = 0  # stand-in seqnum when an entry has none
        self._lock = threading.Lock()
        self.missing = False  # journalctl failed (REL-3)
        self._ssh_failed = False
        self.error: str | None = None
        self._primed = False

    @property
    def tracked_paths(self) -> list[str]:
        return [] if self.missing else [self.unit]

    def _base_args(self) -> list[str]:
        # Over ssh the remote side always runs plain journalctl.
        args = ["journalctl"] if self.remote is not None else list(self.command)
        if self.scope == "user":
            args.append("--user")
        args += ["-u", self.unit, "-o", "json", "--no-pager", f"--output-fields={FIELDS}"]
        return args

    def _prime(self) -> None:
        """Starting at the end with no saved cursor: take the newest entry's
        cursor as the start, so a restart before anything is judged resumes
        from here instead of skipping ahead again."""
        self._primed = True
        if self._cursor is not None or self.start_at != "end":
            return
        if self.remote is not None and self.remote.blocked():
            self._primed = False  # try again once the host is reachable
            return
        try:
            out = subprocess.run(
                self._wrap(self._base_args() + ["-n", "1"]), capture_output=True, text=True, timeout=30
            )
        except (OSError, subprocess.TimeoutExpired):
            if self.remote is not None:
                self._primed = False
            return
        if self.remote is not None and out.returncode == SSH_FAILED:
            self._primed = False
            return
        last = [l for l in out.stdout.splitlines() if l.strip()]
        if out.returncode == 0 and last:
            try:
                self._cursor = json.loads(last[-1])["__CURSOR"]
                self._since = None
            except (ValueError, KeyError):
                pass

    def _args(self) -> list[str]:
        args = self._base_args()
        if self._cursor is not None:
            args.append(f"--after-cursor={self._cursor}")
        elif self._since is not None:
            args.append(f"--since=@{self._since:.6f}")
        return args

    def _wrap(self, args: list[str]) -> list[str]:
        return self.remote.command(args) if self.remote is not None else args

    def poll(self) -> list[Line]:
        with self._lock:
            if self.min_interval:
                t = self._monotonic()
                if self._last_run is not None and t - self._last_run < self.min_interval:
                    return []
                self._last_run = t
            if self.remote is not None:
                wait = self.remote.blocked()
                if wait:
                    # Host down: no attempt until the shared backoff ends.
                    # The cursor stays put, so the next poll that gets
                    # through reads everything written meanwhile.
                    self.missing = self.unreachable = True
                    self.error = f"{self.remote.name} unreachable ({self.remote.last_error}); retry in {wait:.0f}s"
                    return []
            if not self._primed:
                self._prime()
            lines, ok, err = self._run(self._args())
            if self.remote is not None and self._ssh_failed:
                delay = self.remote.failed(err)
                if self.remote.failures == 1 or not self.unreachable:
                    log.warning("source %s: cannot reach %s (%s); retrying in %.0fs",
                                self.source_id, self.remote.name, err.strip()[:200], delay)
                self.missing = self.unreachable = True
                self.error = f"{self.remote.name} unreachable ({err.strip()[:200] or 'ssh failed'})"
                return lines  # entries read before the link dropped are still good
            if self.remote is not None:
                if self.remote.ok():
                    log.warning("source %s: %s reachable again; resuming from the saved position",
                                self.source_id, self.remote.name)
                elif self.unreachable:
                    log.info("source %s: %s reachable again", self.source_id, self.remote.name)
                self.unreachable = False
            if not ok and self._cursor is not None and "cursor" in err.lower():
                # Journal vacuumed or reset: resume from the cursor's own
                # timestamp (may repeat that one entry), else monitor start.
                since = cursor_time(self._cursor) or self._fallback_since
                log.warning("source %s: journal cursor no longer valid; reading from %s",
                            self.source_id, datetime.fromtimestamp(since).isoformat(timespec="seconds"))
                self._cursor = None
                self._since = since
                lines, ok, err = self._run(self._args())
            self.missing = not ok
            self.error = None if ok else (err.strip()[:300] or "journalctl failed")
            return lines

    def _run(self, args: list[str]) -> tuple[list[Line], bool, str]:
        self._ssh_failed = False
        try:
            proc = subprocess.Popen(
                self._wrap(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"
            )
        except OSError as exc:
            return [], False, str(exc)
        out: list[Line] = []
        assert proc.stdout is not None
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(self.timeout, _kill)
        timer.daemon = True
        timer.start()
        try:
            for raw in proc.stdout:
                if not raw.strip():
                    continue
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                out.append(self._line(entry))
                if len(out) >= MAX_ENTRIES_PER_POLL:
                    proc.kill()
                    break
        finally:
            proc.stdout.close()
            stderr = proc.stderr.read() if proc.stderr else ""
            if proc.stderr:
                proc.stderr.close()
            code = proc.wait()
            timer.cancel()
        stopped_early = len(out) >= MAX_ENTRIES_PER_POLL
        if timed_out.is_set() and not stopped_early:
            stderr = f"no answer within {self.timeout:.0f}s; killed. {stderr}"
            code = SSH_FAILED if self.remote is not None else -1
        if self.remote is not None and code == SSH_FAILED and not stopped_early:
            self._ssh_failed = True
        return out, code == 0 or stopped_early, stderr

    def _line(self, entry: dict) -> Line:
        key = _seqnum_key(entry)
        try:
            seq = int(entry["__SEQNUM"])
        except (KeyError, ValueError):
            self._counter += 1
            seq = self._counter
        cursor = entry.get("__CURSOR")
        if cursor:
            self._cursor = cursor
            self._since = None
            self._order += 1
            self._read_cursors[(key, seq + 1)] = (self._order, cursor)
        return Line(self.source_id, self.unit, key, seq, seq + 1, format_entry(entry))

    def checkpoint(self, ends: dict[FileKey, tuple[str, int]]) -> str | None:
        """The cursor to persist once lines up to ``ends`` are judged, or
        None if nothing new. Before any window, the primed start cursor."""
        with self._lock:
            best: tuple[int, str] | None = None
            for key, (_path, end) in ends.items():
                hit = self._read_cursors.get((key, end))
                if hit and (best is None or hit[0] > best[0]):
                    best = hit
            if best is None:
                if self._committed is None and self._cursor is not None and not self._read_cursors:
                    self._committed = self._cursor
                    return self._cursor
                return None
            order = best[0]
            self._read_cursors = {k: v for k, v in self._read_cursors.items() if v[0] > order}
            if best[1] == self._committed:
                return None
            self._committed = best[1]
            return best[1]

    def commit(self, db: Database, ends: dict[FileKey, tuple[str, int]]) -> None:
        cursor = self.checkpoint(ends)
        if cursor is not None:
            db.save_journal_cursor(self.source_id, cursor)

    def close(self) -> None:
        pass
