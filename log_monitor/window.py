"""Rolling windows (WIN-1 to WIN-5).

New lines for a source collect in a ``WindowBuilder``. A window is due on the
source's interval, or at once when a trigger line arrives. Lines matching an
ignore pattern never reach the model but still count as read, so their
offsets are checkpointed with the window.

When a window is over its line or character budget it keeps the trigger
lines (with a few lines after each, so a traceback keeps its frames) and then
the newest lines, and records how many were dropped (WIN-3).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from log_monitor.config import SourceConfig
from log_monitor.tail import FileKey, Line

TRIGGER_CONTEXT_LINES = 10
# Lines that are the same apart from timestamps are
# shown at most this often (the first ones and the last); the rest become a
# count in the prompt, so a burst of 124 identical tracebacks shows as one
# complete traceback and "x124" instead of filling the window.
REPEAT_KEEP_FIRST = 2
REPEAT_KEEP_LAST = 1
# After a trigger line, wait this long so the rest of a traceback is in.
TRIGGER_SETTLE_SECONDS = 2.0
# A window that ends inside a traceback (header, then only indented frames)
# waits up to this long for the exception line, so the model sees the cause.
TRACEBACK_HOLD_SECONDS = 5.0
_TRACEBACK_HEAD = re.compile(r"Traceback \(most recent call last\)")
# Lines are sent whole up to this length; only a longer one is cut, marked.
MAX_LINE_CHARS = 16_000


@dataclass
class Window:
    source_id: str
    lines: list[Line]  # what the model sees, oldest first
    ends: dict[FileKey, tuple[str, int]]  # per file: path, offset read up to
    trigger_offsets: set[tuple[FileKey, int]] = field(default_factory=set)
    dropped: int = 0
    ignored: int = 0
    repeats: dict[str, "Repeat"] = field(default_factory=dict)  # pattern -> lines left out as repeats
    opened_at: float = 0.0  # clock time its first line was read
    ready_at: float = 0.0  # clock time it was closed and queued

    @property
    def triggered(self) -> bool:
        return bool(self.trigger_offsets)

    def evidence(self) -> dict[str, Line]:
        """Stable evidence id -> line (WIN-4). Ids are source:file:offset;
        if two files in one window share a name (a rotation inside the
        window), the inode is added so ids stay unique."""
        names: dict[str, set[FileKey]] = {}
        for ln in self.lines:
            names.setdefault(os.path.basename(ln.path), set()).add(ln.key)
        out: dict[str, Line] = {}
        for ln in self.lines:
            base = os.path.basename(ln.path)
            if len(names[base]) > 1:
                eid = f"{ln.source_id}:{base}@{ln.key[1]}:{ln.offset}"
            else:
                eid = ln.evidence_id
            out[eid] = ln
        return out

    def merge(self, newer: "Window", source: SourceConfig) -> "Window":
        """Fold a newer window for the same source into this one (WIN-5):
        nothing is silently discarded, the cap is applied again."""
        ends = dict(self.ends)
        for k, v in newer.ends.items():
            if k not in ends or v[1] > ends[k][1]:
                ends[k] = v
        lines, triggers = self.lines + newer.lines, self.trigger_offsets | newer.trigger_offsets
        totals = _pattern_totals(self)
        for p, n in _pattern_totals(newer).items():
            totals[p] = totals.get(p, 0) + n
        lines, repeats = compress_repeats(lines, totals)
        kept, dropped = cap_lines(lines, triggers, source.max_window_lines, source.max_window_chars)
        return Window(
            source_id=self.source_id,
            lines=kept,
            ends=ends,
            trigger_offsets={t for t in triggers if any((l.key, l.offset) == t for l in kept)},
            dropped=self.dropped + newer.dropped + dropped,
            ignored=self.ignored + newer.ignored,
            repeats=repeats,
            opened_at=min(self.opened_at, newer.opened_at),
            ready_at=min(self.ready_at, newer.ready_at),
        )


def _compile(patterns: list[str]) -> re.Pattern | None:
    if not patterns:
        return None
    return re.compile("|".join(f"(?:{p})" for p in patterns))


_NORMALISE = [
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?Z?"), "<ts>"),
    # Only timestamps: lines that differ by an ID are separate events (each
    # utterance's "completed" line must stay visible to pair with its start).
    (re.compile(r"\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"), "<t>"),
    (re.compile(r"\s+"), " "),
]


def pattern_of(text: str) -> str:
    for rx, rep in _NORMALISE:
        text = rx.sub(rep, text)
    return text.strip()


@dataclass
class Repeat:
    sample: str  # the first line with this pattern
    count: int  # how many lines had it in total
    shown: int  # how many of those are in the window


def compress_repeats(lines: list[Line], totals: dict[str, int] | None = None) -> tuple[list[Line], dict[str, Repeat]]:
    """Keep the first REPEAT_KEEP_FIRST and the last REPEAT_KEEP_LAST lines of
    each pattern. ``totals`` gives the true count per pattern when ``lines``
    were already compressed (a merge); otherwise the lines are counted."""
    by_pattern: dict[str, list[int]] = {}
    for i, ln in enumerate(lines):
        by_pattern.setdefault(pattern_of(ln.text), []).append(i)
    keep: set[int] = set()
    repeats: dict[str, Repeat] = {}
    for pat, idx in by_pattern.items():
        shown = idx if len(idx) <= REPEAT_KEEP_FIRST + REPEAT_KEEP_LAST else idx[:REPEAT_KEEP_FIRST] + idx[-REPEAT_KEEP_LAST:]
        keep.update(shown)
        total = (totals or {}).get(pat, len(idx))
        if total > len(shown):
            repeats[pat] = Repeat(lines[idx[0]].text, total, len(shown))
    return [ln for i, ln in enumerate(lines) if i in keep], repeats


def _pattern_totals(w: "Window") -> dict[str, int]:
    out: dict[str, int] = {}
    for ln in w.lines:
        p = pattern_of(ln.text)
        out[p] = out.get(p, 0) + 1
    for p, r in w.repeats.items():
        out[p] = r.count  # includes the lines shown
    return out


def cap_lines(
    lines: list[Line], triggers: set[tuple[FileKey, int]], max_lines: int, max_chars: int
) -> tuple[list[Line], int]:
    """Keep trigger lines and their context first, then the newest lines,
    within both budgets. Returns kept lines in original order and the
    number dropped."""
    def cost(ln: Line) -> int:
        return min(len(ln.text), MAX_LINE_CHARS) + 40  # + evidence id overhead

    if len(lines) <= max_lines and sum(cost(l) for l in lines) <= max_chars:
        return lines, 0

    priority: list[int] = []  # indexes, most recent trigger first
    trig_idx = [i for i, l in enumerate(lines) if (l.key, l.offset) in triggers]
    for i in reversed(trig_idx):
        for j in range(i, min(len(lines), i + 1 + TRIGGER_CONTEXT_LINES)):
            if j == i or (lines[j].key, lines[j].offset) not in triggers:
                priority.append(j)
    rest = [i for i in range(len(lines) - 1, -1, -1)]  # newest first

    chosen: set[int] = set()
    chars = 0
    for i in priority + rest:
        if i in chosen:
            continue
        if len(chosen) >= max_lines:
            break
        c = cost(lines[i])
        if chars + c > max_chars:
            continue
        chosen.add(i)
        chars += c
    kept = [lines[i] for i in sorted(chosen)]
    return kept, len(lines) - len(kept)


class WindowBuilder:
    def __init__(self, source: SourceConfig, now: float):
        self.source = source
        self._ignore = _compile(source.ignore_patterns)
        self._trigger = _compile(source.trigger_patterns)
        self._lines: list[Line] = []
        self._triggers: set[tuple[FileKey, int]] = set()
        self._ends: dict[FileKey, tuple[str, int]] = {}
        self._ignored = 0
        self._last_flush = now
        self._first_trigger: float | None = None
        self._hold_since: float | None = None
        self._opened_at: float | None = None

    def add(self, lines: list[Line], now: float) -> None:
        if lines and self._opened_at is None:
            self._opened_at = now
        for ln in lines:
            prev = self._ends.get(ln.key)
            if prev is None or ln.end > prev[1]:
                self._ends[ln.key] = (ln.path, ln.end)
            if self._ignore and self._ignore.search(ln.text):
                self._ignored += 1
                continue
            if not ln.text.strip():
                continue
            self._lines.append(ln)
            if self._trigger and self._trigger.search(ln.text):
                self._triggers.add((ln.key, ln.offset))
                if self._first_trigger is None:
                    self._first_trigger = now

    @property
    def pending(self) -> bool:
        return bool(self._ends)

    def _ends_mid_traceback(self) -> bool:
        for ln in reversed(self._lines[-300:]):
            if _TRACEBACK_HEAD.search(ln.text):
                return True
            if not ln.text[:1].isspace():
                return False
        return False

    def due(self, now: float) -> bool:
        if not self._ends:
            return False
        if self._ends_mid_traceback():
            if self._hold_since is None:
                self._hold_since = now
            if now - self._hold_since < TRACEBACK_HOLD_SECONDS:
                return False
        else:
            self._hold_since = None
        if self._first_trigger is not None and now - self._first_trigger >= TRIGGER_SETTLE_SECONDS:
            return True  # WIN-2: evaluate without waiting for the interval
        return now - self._last_flush >= self.source.interval_seconds

    def take(self, now: float) -> Window | None:
        """The window so far, or None if nothing was read. A window whose
        lines were all ignored has no lines: checkpoint it, skip the model."""
        if not self._ends:
            self._last_flush = now
            return None
        lines, repeats = compress_repeats(self._lines)
        kept, dropped = cap_lines(
            lines, self._triggers, self.source.max_window_lines, self.source.max_window_chars
        )
        w = Window(
            source_id=self.source.id,
            lines=kept,
            ends=self._ends,
            trigger_offsets={t for t in self._triggers if any((l.key, l.offset) == t for l in kept)},
            dropped=dropped,
            ignored=self._ignored,
            repeats=repeats,
            opened_at=self._opened_at if self._opened_at is not None else now,
            ready_at=now,
        )
        self._lines, self._triggers, self._ends, self._ignored = [], set(), {}, 0
        self._first_trigger = None
        self._hold_since = None
        self._opened_at = None
        self._last_flush = now
        return w
