"""Replay mode (EVAL-1): run a saved log through the real pipeline at an
accelerated clock and report what would have been escalated.

The same windowing, model call, citation checks, incidents and send gate
are used as in ``run``; only the clock and the notifier differ. Time is the
log's own time: each line's timestamp if it has one (lines without one, such
as traceback frames, take the previous line's), otherwise a fixed rate of
``lines_per_second``. A window is closed exactly when ``run`` would have
closed it, then judged at once, so hours of log take as long as the model
calls do.

Inputs: a plain text log, or a ``journalctl -o json`` export (detected from
the first line), which is formatted the same way as a live journal source.

State goes to a fresh database (temporary unless ``--db`` is given), never
the live one, and nothing is posted anywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from log_monitor.config import Settings, SourceConfig
from log_monitor.db import Database
from log_monitor.escalate import Delivery, Outbox
from log_monitor.incidents import IncidentStore
from log_monitor.journal import format_entry
from log_monitor.model import ModelClient
from log_monitor.pipeline import process_findings
from log_monitor.tail import Line
from log_monitor.window import WindowBuilder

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


def read_log(path: Path, source_id: str, lines_per_second: float = 5.0,
             start_line: int = 0, max_lines: int | None = None) -> list[tuple[float, Line]]:
    """(log time, Line) for each line, in file order."""
    out: list[tuple[float | None, Line]] = []
    name = str(path)
    with open(path, "rb") as fh:
        first = fh.readline()
        fh.seek(0)
        journal = first.lstrip().startswith(b"{") and b"__CURSOR" in first
        offset = 0
        for i, raw in enumerate(fh):
            start, offset = offset, offset + len(raw)
            if i < start_line:
                continue
            if max_lines is not None and len(out) >= max_lines:
                break
            if journal:
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                ts = int(entry.get("__REALTIME_TIMESTAMP", 0)) / 1e6 or None
                seq = int(entry.get("__SEQNUM", i))
                unit = entry.get("_SYSTEMD_USER_UNIT") or entry.get("_SYSTEMD_UNIT") or entry.get("UNIT") or "journal"
                line = Line(source_id, unit, (0, 0), seq, seq + 1, format_entry(entry))
            else:
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                ts = parse_ts(text)
                line = Line(source_id, name, (0, 0), start, offset, text)
            out.append((ts, line))
    return _fill_times(out, lines_per_second)


def _fill_times(items: list[tuple[float | None, Line]], lines_per_second: float) -> list[tuple[float, Line]]:
    """Lines without a timestamp take the previous real one; lines before the
    first real one take that. A file with none at all gets a fixed rate."""
    first = next((t for t, _ in items if t is not None), None)
    if first is None:
        return [(i / lines_per_second, line) for i, (_, line) in enumerate(items)]
    # Next real time after each line, so interpolated times never pass it.
    nxt: list[float | None] = [None] * len(items)
    upcoming = None
    for i in range(len(items) - 1, -1, -1):
        nxt[i] = upcoming
        if items[i][0] is not None:
            upcoming = items[i][0]
    out, last, since = [], first, 0
    for i, (t, line) in enumerate(items):
        if t is not None:
            last, since = t, 0
            out.append((t, line))
            continue
        # No timestamp (stdout, traceback frames): advance at the fixed rate
        # from the last real time, so a log with few timestamps still forms
        # windows, but never past the next real time.
        since += 1
        guess = last + since / lines_per_second
        if nxt[i] is not None:
            guess = min(guess, nxt[i])
        out.append((guess, line))
    return out


class _QuietNotifier:
    name = "replay"

    def __init__(self) -> None:
        self.sent: list[tuple[dict, str | None]] = []

    async def send(self, payload: dict, body: str, reply_to: str | None) -> Delivery:
        self.sent.append((payload, reply_to))
        return Delivery(ref=f"replay:{len(self.sent)}", detail="replay only")

    async def find_sent(self, payload: dict) -> Delivery | None:
        return None


@dataclass
class ReplayReport:
    source_id: str
    path: str
    model: str
    lines: int
    span_seconds: float
    windows: int = 0
    triggered_windows: int = 0
    model_errors: int = 0
    invalid_outputs: int = 0
    findings: int = 0
    rejected_findings: int = 0
    latency_ms: list[int] = field(default_factory=list)
    escalations: list[dict] = field(default_factory=list)
    incidents: list[dict] = field(default_factory=list)
    wall_seconds: float = 0.0
    turns: int = 0  # model turns (a window may be split into several)
    resets: int = 0  # conversation restarts to stay within model.context_tokens
    max_context_tokens: int = 0

    @property
    def citation_validity(self) -> float | None:
        total = self.findings + self.rejected_findings
        return self.findings / total if total else None

    @property
    def escalations_per_hour(self) -> float | None:
        hours = self.span_seconds / 3600
        return len(self.escalations) / hours if hours > 0 else None

    def as_dict(self) -> dict:
        lat = sorted(self.latency_ms)
        return {
            "source": self.source_id, "path": self.path, "model": self.model,
            "lines": self.lines, "span_hours": round(self.span_seconds / 3600, 3),
            "windows": self.windows, "triggered_windows": self.triggered_windows,
            "model_errors": self.model_errors, "invalid_outputs": self.invalid_outputs,
            "schema_failure_rate": round(self.invalid_outputs / self.windows, 4) if self.windows else None,
            "findings": self.findings, "rejected_findings": self.rejected_findings,
            "citation_validity": round(self.citation_validity, 4) if self.citation_validity is not None else None,
            "latency_ms_median": lat[len(lat) // 2] if lat else None,
            "latency_ms_max": lat[-1] if lat else None,
            "escalations": self.escalations,
            "escalations_per_hour": round(self.escalations_per_hour, 3) if self.escalations_per_hour is not None else None,
            "incidents": self.incidents,
            "wall_seconds": round(self.wall_seconds, 1),
            "turns": self.turns, "resets": self.resets, "max_context_tokens": self.max_context_tokens,
        }


async def replay(
    settings: Settings,
    source: SourceConfig,
    path: Path,
    client: ModelClient,
    *,
    db_path: str | None = None,
    lines_per_second: float = 5.0,
    start_line: int = 0,
    max_lines: int | None = None,
    max_windows: int | None = None,
    on_window=None,
) -> ReplayReport:
    started = time.monotonic()
    items = read_log(path, source.id, lines_per_second, start_line, max_lines)
    tmp = None
    if db_path is None:
        tmp = tempfile.NamedTemporaryFile(prefix="log-monitor-replay-", suffix=".sqlite3", delete=False)
        tmp.close()
        db_path = tmp.name
    db = Database(db_path)
    store = IncidentStore(db, settings)
    notifier = _QuietNotifier()
    clock = {"now": items[0][0] if items else 0.0}
    outbox = Outbox(db, notifier, lambda: clock["now"])
    report = ReplayReport(source.id, str(path), client.name, len(items),
                          (items[-1][0] - items[0][0]) if items else 0.0)
    builder = WindowBuilder(source, items[0][0] if items else 0.0)
    from log_monitor.patterns import PatternStats
    from log_monitor.pipeline import make_session

    patterns = PatternStats(db, lambda: clock["now"])
    session = make_session(client, settings, source, patterns)

    async def judge(now: float) -> bool:
        window = builder.take(now)
        if window is None or not window.lines:
            return True
        clock["now"] = now
        report.windows += 1
        report.triggered_windows += int(window.triggered)
        open_incidents = store.open_for_prompt(source.id)
        result = await session.analyse(window, open_incidents)
        report.turns += result.chunks
        report.resets = session.resets
        report.max_context_tokens = max(report.max_context_tokens, result.context_tokens)
        report.latency_ms.append(result.latency_ms)
        if result.status == "model_error":
            report.model_errors += 1
        elif result.status == "invalid_output":
            report.invalid_outputs += 1
        report.findings += len(result.findings)
        report.rejected_findings += len(result.rejected)
        outcomes = process_findings(store, source, window, result, now)
        await outbox.flush()
        if on_window is not None:
            on_window(window, result, outcomes)
        return max_windows is None or report.windows < max_windows

    try:
        for ts, line in items:
            # Close the window as run would before this line arrives: on
            # the interval, or after a trigger has settled.
            if builder.due(ts) and not await judge(ts):
                break
            builder.add([line], ts)
            patterns.add(source.id, [line.text], ts)
        else:
            if builder.pending:
                end = items[-1][0] + source.interval_seconds
                await judge(end)
        for payload, reply_to in notifier.sent:
            report.escalations.append({
                "type": payload["type"], "incident_id": payload["incident_id"],
                "incident_key": payload["incident_key"], "severity": payload["severity"],
                "first_seen": payload["first_seen"], "summary": payload["summary"],
                "recurrence_of": (payload.get("recurrence_of") or {}).get("incident_id"),
                "evidence_ids": [e["id"] for e in payload.get("evidence", [])],
            })
        report.incidents = [
            {k: r[k] for k in ("id", "incident_key", "state", "severity", "category", "occurrences", "summary")}
            for r in store.list(("open", "escalated", "acknowledged", "muted", "resolved"), source.id)
        ]
    finally:
        db.close()
        if tmp is not None:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(tmp.name + suffix)
                except OSError:
                    pass
    report.wall_seconds = time.monotonic() - started
    return report


def format_report(r: ReplayReport) -> str:
    d = r.as_dict()
    out = [
        f"Replay of {d['path']} as source {d['source']} with {d['model']}",
        f"  {d['lines']} lines over {d['span_hours']} h of log, {d['windows']} windows "
        f"({d['triggered_windows']} triggered), {d['wall_seconds']} s wall time",
        f"  stream: {d['turns']} turns, {d['resets']} context restarts, largest context {d['max_context_tokens']} tokens",
        f"  model: median {d['latency_ms_median']} ms, max {d['latency_ms_max']} ms, "
        f"{d['model_errors']} errors, {d['invalid_outputs']} invalid outputs "
        f"(schema failure rate {d['schema_failure_rate']})",
        f"  findings: {d['findings']} kept, {d['rejected_findings']} dropped for bad citations "
        f"(citation validity {d['citation_validity']})",
        f"  would have escalated: {len(d['escalations'])} ({d['escalations_per_hour']} per hour of log)",
    ]
    for e in d["escalations"]:
        rec = f" [recurrence of {e['recurrence_of']}]" if e["recurrence_of"] else ""
        kind = "follow-up" if e["type"].endswith("follow_up") else "escalation"
        out.append(f"    {e['first_seen']} {kind} {e['incident_id']} {e['severity']} {e['incident_key']}{rec}: {e['summary']}")
    out.append(f"  incidents: {len(d['incidents'])}")
    for i in d["incidents"]:
        out.append(f"    #{i['id']} {i['state']:<12} {i['severity']:<8} x{i['occurrences']:<4} {i['incident_key']}: {i['summary'][:120]}")
    return "\n".join(out)
