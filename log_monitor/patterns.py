"""Line patterns per source: what repeats, how often, and since when.

Every line read is counted, including lines that ``ignore_patterns`` keep
from the model. A line's pattern is the line with its variable parts masked
(timestamps, IDs, IPs, numbers), so "POST /v1/heartbeat from 10.0.0.4:51234"
and "... from 10.0.0.4:51302" count as one pattern.

The counts feed two things: the top patterns of the last hour, which go into
each prompt so the model sees the shape of the log and can report noise, and
the daily log report (report.py), built from the totals kept in the database.
"""

from __future__ import annotations

import re
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime

from log_monitor.db import Database

# Distinct patterns kept per source per day. Logs with free text (e.g. text-to-
# speech lines) would otherwise make one pattern per line; past this they count as
# OTHER, so the report can still say how much of the log was one-off text.
MAX_PATTERNS_PER_DAY = 5000
OTHER = "(one-off lines: more distinct patterns than are tracked)"
SAMPLE_CHARS = 400
FLUSH_SECONDS = 60

_MASKS = [
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"), "<time>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"\b(?:0x)?(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", re.I), "<hex>"),
    (re.compile(r"\d+(?:\.\d+)?"), "N"),
    (re.compile(r"\s+"), " "),
]
_ERROR = re.compile(r"\b(?:CRITICAL|FATAL|ERROR|Traceback)\b")
# journald's priority names, only where journal.py writes them (after the
# timestamp): elsewhere "crit" or "err" is often ordinary text, such as a
# VTuber talking about critical hits.
_JOURNAL_ERROR = re.compile(r"^\S+ (?:emerg|alert|crit|err) ")
_WARNING = re.compile(r"\b(?:warning|WARNING|WARN)\b")


def pattern_of(text: str) -> str:
    for rx, rep in _MASKS:
        text = rx.sub(rep, text)
    return text.strip()[:SAMPLE_CHARS]


def compile_errors(patterns: list[str]) -> re.Pattern | None:
    """A source's ``error_patterns``: lines it writes once per failure that
    the usual level words miss (for example failures logged at INFO)."""
    return re.compile("|".join(f"(?:{p})" for p in patterns)) if patterns else None


def level_of(text: str, errors: re.Pattern | None = None) -> str:
    head = text[:200]
    if _ERROR.search(head) or _JOURNAL_ERROR.match(head) or (errors is not None and errors.search(text)):
        return "error"
    if _WARNING.search(head):
        return "warning"
    return "other"


def day_of(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


@dataclass
class _Entry:
    count: int
    sample: str
    first_seen: float
    last_seen: float


class PatternStats:
    """In memory between flushes; the database holds the daily totals."""

    def __init__(self, db: Database, clock=time.time):
        self.db = db
        self.clock = clock
        self._lock = threading.Lock()
        # (source, day) -> pattern -> entry, not yet flushed
        self._pending: dict[tuple[str, str], dict[str, _Entry]] = {}
        # (source, hour start) -> [lines, errors, warnings], not yet flushed
        self._hours: dict[tuple[str, int], list[int]] = {}
        # source -> patterns known today (to apply MAX_PATTERNS_PER_DAY)
        self._known: dict[tuple[str, str], set[str]] = {}
        # source -> recent minutes: deque[(minute, Counter, samples)]
        self._recent: dict[str, deque] = {}
        self._last_flush = clock()
        self._covered: set[tuple[str, int, int]] = set()  # (source, minute, missing)
        self._last_prune = 0.0

    def cover(self, source_id: str, now: float, missing: bool) -> None:
        """The source was polled this minute (coverage for the reports)."""
        with self._lock:
            self._covered.add((source_id, int(now // 60), int(missing)))

    def add(self, source_id: str, texts: list[str], now: float | None = None,
            errors: re.Pattern | None = None) -> None:
        now = self.clock() if now is None else now
        day = day_of(now)
        hour = int(now // 3600 * 3600)
        minute = int(now // 60)
        with self._lock:
            known = self._known.get((source_id, day))
            if known is None:
                known = self._known[(source_id, day)] = self._load_known(source_id, day)
                for k in [k for k in self._known if k[0] == source_id and k[1] != day]:
                    del self._known[k]
            pend = self._pending.setdefault((source_id, day), {})
            hours = self._hours.setdefault((source_id, hour), [0, 0, 0, 0])
            recent = self._recent.setdefault(source_id, deque())
            if not recent or recent[-1][0] != minute:
                recent.append((minute, Counter(), {}))
            while recent and recent[0][0] <= minute - 60:
                recent.popleft()
            _, minute_counts, samples = recent[-1]
            for text in texts:
                pat = pattern_of(text)
                if pat not in known:
                    if len(known) >= MAX_PATTERNS_PER_DAY:
                        pat = OTHER
                    else:
                        known.add(pat)
                e = pend.get(pat)
                if e is None:
                    pend[pat] = _Entry(1, text[:SAMPLE_CHARS], now, now)
                else:
                    e.count += 1
                    e.last_seen = now
                minute_counts[pat] += 1
                samples.setdefault(pat, text[:SAMPLE_CHARS])
                hours[0] += 1
                hours[3] += len(text) + 1
                lvl = level_of(text, errors)
                if lvl == "error":
                    hours[1] += 1
                elif lvl == "warning":
                    hours[2] += 1
        if now - self._last_flush >= FLUSH_SECONDS:
            self.flush(now)

    def _load_known(self, source_id: str, day: str) -> set[str]:
        rows = self.db.query("SELECT pattern FROM pattern_counts WHERE source_id = ? AND day = ?", (source_id, day))
        return {r["pattern"] for r in rows}

    def top_recent(self, source_id: str, n: int = 5) -> tuple[int, list[tuple[int, str]]]:
        """(lines in the last hour, [(count, sample line)] of the top patterns)."""
        with self._lock:
            total: Counter = Counter()
            samples: dict[str, str] = {}
            for _, counts, s in self._recent.get(source_id, ()):
                total.update(counts)
                for k, v in s.items():
                    samples.setdefault(k, v)
        lines = sum(total.values())
        return lines, [(c, samples[p]) for p, c in total.most_common(n)]

    def flush(self, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        with self._lock:
            pending, self._pending = self._pending, {}
            hours, self._hours = self._hours, {}
            covered, self._covered = self._covered, set()
            self._last_flush = now
        if not pending and not hours and not covered:
            return
        with self.db.tx() as c:
            for (sid, day), pats in pending.items():
                for pat, e in pats.items():
                    c.execute(
                        "INSERT INTO pattern_counts (source_id, day, pattern, count, sample, first_seen, last_seen)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT (source_id, day, pattern) DO UPDATE SET"
                        " count = count + excluded.count, last_seen = excluded.last_seen",
                        (sid, day, pat, e.count, e.sample, e.first_seen, e.last_seen),
                    )
            for (sid, hour), (n, err, warn, chars) in hours.items():
                c.execute(
                    "INSERT INTO line_counts (source_id, hour, lines, errors, warnings, chars) VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (source_id, hour) DO UPDATE SET lines = lines + excluded.lines,"
                    " errors = errors + excluded.errors, warnings = warnings + excluded.warnings,"
                    " chars = chars + excluded.chars",
                    (sid, hour, n, err, warn, chars),
                )
            # A minute counts as missing only if every poll in it failed.
            ok = {(s, m) for s, m, miss in covered if not miss}
            for sid, minute, miss in covered:
                if miss and (sid, minute) in ok:
                    continue
                c.execute("INSERT INTO coverage_minutes (source_id, minute, missing) VALUES (?, ?, ?)"
                          " ON CONFLICT (source_id, minute) DO UPDATE SET missing = MIN(missing, excluded.missing)",
                          (sid, minute, miss))
            if now - self._last_prune > 86400:
                self._last_prune = now
                c.execute("DELETE FROM coverage_minutes WHERE minute < ?", (int(now // 60) - 90 * 1440,))
