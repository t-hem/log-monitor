"""When a log line was written, from the timestamp in its text."""

from __future__ import annotations

import re
from datetime import datetime

TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:[.,](\d{1,6}))?")


def parse_ts(text: str) -> float | None:
    """An ISO-like timestamp near the start of a line, as local time."""
    m = TS_RE.search(text, 0, 64)
    if not m:
        return None
    try:
        dt = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
    except ValueError:
        return None
    frac = m.group(3)
    return dt.timestamp() + (int(frac) / 10 ** len(frac) if frac else 0.0)


def newest_written(texts: list[str]) -> float | None:
    """The newest time these lines were written, or None if any line has no
    timestamp (then when they were written can't be told)."""
    times = [parse_ts(t) for t in texts]
    if not times or any(t is None for t in times):
        return None
    return max(times)
