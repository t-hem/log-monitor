"""Daily log reports: one file per app per day, plus the monitor's own.

Built entirely from what the monitor records (patterns.py counts, coverage
minutes, incidents, evaluations, the outbox); no model call. The detail stays
in the file, so it never lands in anyone's context unless they open it; the
post in the report channel is a short summary with the host and the path,
tagging the app's contact in Relay, or while it has none its leads (the @mentions
of its sources' escalation settings). The report file is attached to the post.

Each report stores its numbers in daily_metrics, so later reports can show
today next to the 7-day median and the all-time average without anyone
opening old reports.

Files: <reports.dir>/<app>/<app>-<YYYY-MM-DD>.md on the monitor's host.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path

from log_monitor.config import Settings, SourceConfig
from log_monitor.db import Database
from log_monitor.escalate import (
    Notifier,
    NotifierError,
    NotifierRefused,
    NotifierUncertain,
)
from log_monitor.patterns import OTHER, PatternStats, compile_errors, level_of
from log_monitor.snapshot import redact

log = logging.getLogger(__name__)

TOP_PATTERNS = 15
TOP_LEVEL_PATTERNS = 10
NEW_PATTERNS = 10
RETRY_POST_SECONDS = 600
MINUTES_PER_DAY = 1440
POST_ATTENTION = 5  # incidents named in the post; the rest are in the report
SEVERITIES = ["low", "medium", "high", "critical"]
# A metric is flagged when it is at least this many times its 7-day median
# (or at most 1/this for line volume), given enough history.
FLAG_RATIO = 2.0
FLAG_MIN_HISTORY = 3
# ... and differs from that median by at least this much, so a small base
# ("132 lines, 132x its median of 1") or a few seconds of extra model time
# on a quiet day is not a flag.
FLAG_MIN_CHANGE = {"lines": 500, "errors": 10, "lag_p95_ms": 30_000, "wait_p95_ms": 30_000,
                   "backlog_max_windows": 5, "latency_p95_ms": 30_000}

MONITOR_NOTE = (
    "**For {leads}:** if something here looks wrong for an application (a spike or drop in its "
    "lines, errors, backlog or lag, a source that went silent or unreadable), forward it to that "
    "app's lead to investigate, with the numbers. You don't need to investigate it yourself. "
    "Problems with the monitor itself (latency, invalid outputs, cache, slots, deliveries) are yours."
)


def _slug(app: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", app.lower()).strip("-") or "app"


def _day_bounds(day: str) -> tuple[float, float]:
    start = datetime.strptime(day, "%Y-%m-%d")
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def _pretty_day(day: str) -> str:
    d = datetime.strptime(day, "%Y-%m-%d")
    return f"{d:%b} {d.day}, {d.year}"


def _hm(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "-"


def _age(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(seconds, 0) / 60:.0f} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.0f} d"


def _code(text: str, limit: int = 200) -> str:
    t = redact(text).replace("`", "'").replace("\n", " ").replace("|", "\\|")
    return "`" + (t[:limit] + "..." if len(t) > limit else t) + "`"


def _secs(ms: float | None) -> str:
    return "-" if ms is None else f"{ms / 1000:.1f} s"


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x:.1%}"


def _num(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{x:,.0f}" if abs(x) >= 100 or float(x).is_integer() else f"{x:,.2f}"


def _median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


def _pctl(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(len(s) * q))]


def eval_stats(ev: list) -> dict:
    """Model-side numbers over a set of evaluation rows (a source, an app or
    the whole monitor). Timings get median, p95 and p99: averages hide
    intermittent stalls."""
    ok = [r for r in ev if r["status"] == "ok"]
    m: dict = {"windows": len(ev), "turns": sum(r["chunks"] for r in ev)}
    for key, rows, col in (("latency", ok, "latency_ms"), ("wait", ev, "wait_ms"), ("lag", ok, "lag_ms")):
        xs = [r[col] for r in rows]
        m[f"{key}_median_ms"] = _median(xs)
        m[f"{key}_p95_ms"] = _pctl(xs, 0.95)
        m[f"{key}_p99_ms"] = _pctl(xs, 0.99)
        m[f"{key}_max_ms"] = max(xs, default=None)
    m["model_busy_seconds"] = sum(r["latency_ms"] for r in ev) / 1000
    for col in ("input_tokens", "output_tokens", "cached_tokens", "resets", "dropped_lines", "unjudged_lines",
                "ignored_lines"):
        m[col] = sum(r[col] for r in ev)
    m["cache_hit_rate"] = m["cached_tokens"] / m["input_tokens"] if m["input_tokens"] else None
    m["max_context_tokens"] = max((r["context_tokens"] for r in ev), default=0)
    m["backlog_max_windows"] = max((r["backlog_windows"] for r in ev), default=0)
    m["invalid_outputs"] = sum(1 for r in ev if r["status"] == "invalid_output")
    m["model_errors"] = sum(1 for r in ev if r["status"] == "model_error")
    return m


class DailyReports:
    def __init__(self, settings: Settings, db: Database, notifier: Notifier, patterns: PatternStats | None = None,
                 wall_clock=time.time, host: str | None = None):
        self.settings = settings
        self.cfg = settings.reports
        self.db = db
        self.notifier = notifier
        self.patterns = patterns
        self.clock = wall_clock
        self.host = host or socket.gethostname()
        self._last_attempt: dict[tuple[str, str], float] = {}
        self.save_metrics = True  # off for previews, so a partial day never becomes history

    # -- scheduling ------------------------------------------------------------

    def apps(self) -> dict[str, list[SourceConfig]]:
        out: dict[str, list[SourceConfig]] = {}
        for s in self.settings.sources:
            out.setdefault(s.app, []).append(s)
        return out

    def leads(self, sources: list[SourceConfig]) -> list[str]:
        seen: list[str] = []
        for s in sources:
            for m in s.escalation.mentions:
                if m not in seen:
                    seen.append(m)
        return seen

    def due_day(self, now: float) -> str | None:
        """Yesterday, once today's report time has passed."""
        t = datetime.fromtimestamp(now)
        h, m = (int(x) for x in self.cfg.at.split(":"))
        if (t.hour, t.minute) < (h, m):
            return None
        return (t - timedelta(days=1)).strftime("%Y-%m-%d")

    def path_for(self, app: str, day: str) -> Path:
        slug = _slug(app)
        return Path(self.cfg.dir).expanduser() / slug / f"{slug}-{day}.md"

    async def run(self, stop: asyncio.Event, every: float = 60.0) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("daily report failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=every)
            except TimeoutError:
                pass

    async def tick(self, now: float | None = None, day: str | None = None) -> list[Path]:
        now = self.clock() if now is None else now
        day = day or self.due_day(now)
        if day is None:
            return []
        start, end = _day_bounds(day)
        ran = self.db.query("SELECT 1 FROM coverage_minutes WHERE minute >= ? AND minute < ? LIMIT 1",
                            (int(start // 60), int(end // 60)))
        if not ran:
            return []  # the monitor wasn't running that day: nothing to report
        if self.patterns is not None:
            await asyncio.to_thread(self.patterns.flush, now)
        written = []
        covered = {r["source_id"] for r in self.db.query(
            "SELECT DISTINCT source_id FROM coverage_minutes WHERE minute >= ? AND minute < ?",
            (int(start // 60), int(end // 60)))}
        # An app none of whose sources was watched that day (added later) has
        # nothing to report for it.
        jobs: list[tuple[str, list[SourceConfig], list[str]]] = [
            (app, sources, self.leads(sources)) for app, sources in self.apps().items()
            if any(s.id in covered for s in sources)
        ]
        jobs.append((self.cfg.monitor_name, self.settings.sources, list(self.cfg.monitor_leads)))
        contacts = getattr(self.notifier, "contacts", None)
        for app, sources, leads in jobs:
            row = self.db.query("SELECT * FROM daily_reports WHERE app = ? AND day = ?", (app, day))
            if not row:
                if contacts is not None:
                    # The app's contact in Relay, else the configured leads.
                    leads, _how = await contacts.mentions(app, leads)
                monitor = app == self.cfg.monitor_name
                path, post = await asyncio.to_thread(self.write, app, sources, leads, day, now, monitor)
                with self.db.tx() as c:
                    c.execute("INSERT INTO daily_reports (app, day, path, written_at, summary) VALUES (?, ?, ?, ?, ?)",
                              (app, day, str(path), now, post))
                written.append(path)
                row = self.db.query("SELECT * FROM daily_reports WHERE app = ? AND day = ?", (app, day))
            r = row[0]
            if r["posted_at"] is None and now - self._last_attempt.get((app, day), 0) >= RETRY_POST_SECONDS:
                self._last_attempt[(app, day)] = now
                await self._post(app, day, r["summary"], now, r["path"])
        return written

    async def _post(self, app: str, day: str, body: str, now: float, path: str | None = None) -> None:
        # A new message each day, never a reply; the file goes with it.
        payload = {"target": self.cfg.channel, "incident_id": f"report:{app}:{day}", "type": "log_monitor.daily_report"}
        if path and self.settings.notifier.attach_reports:
            payload["attach"] = [path]
        try:
            d = await self.notifier.send(payload, body, None)
        except NotifierRefused as exc:
            err = f"refused: {exc}"
        except (NotifierUncertain, NotifierError) as exc:
            err = str(exc)
        else:
            with self.db.tx() as c:
                c.execute("UPDATE daily_reports SET posted_at = ?, post_ref = ?, last_error = NULL"
                          " WHERE app = ? AND day = ?", (now, d.ref, app, day))
            log.info("daily report for %s %s posted (%s)", app, day, d.ref)
            return
        log.warning("daily report for %s %s not posted: %s", app, day, err[:300])
        with self.db.tx() as c:
            c.execute("UPDATE daily_reports SET last_error = ? WHERE app = ? AND day = ?", (err[:500], app, day))

    def write(self, app: str, sources: list[SourceConfig], leads: list[str], day: str, now: float,
              monitor: bool = False) -> tuple[Path, str]:
        """Write the file; return its path and the post that announces it."""
        if monitor:
            text, summary = self.build_monitor(sources, leads, day, now)
        else:
            text, summary = self.build(app, sources, leads, day, now)
        path = self.path_for(app, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        mentions = " ".join(f"@{m}" for m in leads)
        title = f"{app} daily {'report' if monitor else 'log report'} — {_pretty_day(day)}"
        head = f"{mentions} — {title}" if mentions else title
        return path, f"{head}\n{summary}\nFull report on {self.host}:\n`{path}`"

    # -- numbers -----------------------------------------------------------------

    def owners(self, inc_ids: list[int]) -> dict[int, list[str]]:
        """Whom each incident's latest escalation tagged."""
        out: dict[int, list[str]] = {}
        for i in inc_ids:
            rows = self.db.query("SELECT json_extract(payload, '$.mentions') AS m FROM outbox WHERE incident_id = ?"
                                 " AND kind = 'escalation' ORDER BY id DESC LIMIT 1", (i,))
            if rows and rows[0]["m"]:
                try:
                    out[i] = [str(x) for x in json.loads(rows[0]["m"])]
                except (ValueError, TypeError):
                    pass
        return out

    def source_metrics(self, src: SourceConfig, day: str) -> dict:
        """Everything known about one source for one day. Keys starting with
        _ hold rows for the report text and are not stored as metrics."""
        start, end = _day_bounds(day)
        m: dict = {}
        hours = self.db.query("SELECT hour, lines, errors, warnings, chars FROM line_counts WHERE source_id = ?"
                              " AND hour >= ? AND hour < ? ORDER BY hour", (src.id, int(start), int(end)))
        m["_hours"] = hours
        m["lines"] = sum(h["lines"] for h in hours)
        m["errors"] = sum(h["errors"] for h in hours)
        m["warnings"] = sum(h["warnings"] for h in hours)
        m["chars"] = sum(h["chars"] for h in hours)
        pats = self.db.query("SELECT pattern, count, sample, first_seen, last_seen FROM pattern_counts"
                             " WHERE source_id = ? AND day = ? ORDER BY count DESC", (src.id, day))
        m["_patterns"] = pats
        if not m["lines"]:
            m["lines"] = sum(p["count"] for p in pats)
        m["patterns"] = len(pats)
        prev_day = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        prev = {r["pattern"] for r in self.db.query(
            "SELECT pattern FROM pattern_counts WHERE source_id = ? AND day = ?", (src.id, prev_day))}
        m["_new"] = [p for p in pats if p["pattern"] not in prev and p["pattern"] != OTHER] if prev else []
        m["new_patterns"] = len(m["_new"]) if prev else None
        lines = m["lines"] or 0
        rep = sum(p["count"] for p in pats if p["pattern"] != OTHER and p["count"] >= self.cfg.repeat_min_count)
        m["repetitive_share"] = rep / lines if lines else None
        m["_noise"] = [p for p in pats if lines and p["pattern"] != OTHER and p["count"] / lines >= self.cfg.noise_share
                       and p["count"] >= self.cfg.noise_min_count]
        m["noise_patterns"] = len(m["_noise"])
        cov = self.db.query("SELECT missing, COUNT(*) AS n FROM coverage_minutes WHERE source_id = ?"
                            " AND minute >= ? AND minute < ? GROUP BY missing",
                            (src.id, int(start // 60), int(end // 60)))
        counts = {r["missing"]: r["n"] for r in cov}
        m["covered_minutes"] = counts.get(0, 0)
        m["missing_minutes"] = counts.get(1, 0)
        m["coverage"] = m["covered_minutes"] / MINUTES_PER_DAY

        inc = self.db.query(
            "SELECT * FROM incidents WHERE source_id = ? AND (first_seen >= ? AND first_seen < ?"
            " OR resolved_at >= ? AND resolved_at < ? OR (first_seen < ? AND (resolved_at IS NULL OR resolved_at >= ?)))"
            " ORDER BY id", (src.id, start, end, start, end, end, end))
        m["_incidents"] = inc
        m["incidents_opened"] = sum(1 for r in inc if start <= r["first_seen"] < end)
        m["incidents_resolved"] = sum(1 for r in inc if r["resolved_at"] and start <= r["resolved_at"] < end)
        unresolved = [r for r in inc if r["first_seen"] < end and (r["resolved_at"] is None or r["resolved_at"] >= end)]
        # Muted: the lead looked and called it harmless, so it isn't waiting on anyone.
        m["incidents_muted"] = sum(1 for r in unresolved if r["state"] == "muted")
        m["incidents_outstanding"] = len(unresolved) - m["incidents_muted"]
        # Need attention: medium or higher, not muted. Low ones are only counted.
        m["_attention"] = [r for r in unresolved if r["state"] != "muted" and r["severity"] != "low"]
        m["incidents_attention"] = len(m["_attention"])
        m["incidents_low_open"] = m["incidents_outstanding"] - m["incidents_attention"]
        m["_counted"] = self.db.query(
            "SELECT label, count, last_seen, last_summary FROM finding_counts WHERE source_id = ? AND day = ?"
            " ORDER BY count DESC", (src.id, day))
        m["findings_counted"] = sum(r["count"] for r in m["_counted"])
        m["recurrences"] = sum(1 for r in inc if start <= r["first_seen"] < end and r["recurrence_of"])

        ev = self.db.query("SELECT * FROM evaluations WHERE source_id = ? AND started_at >= ? AND started_at < ?",
                           (src.id, start, end))
        m["_evaluations"] = ev
        m.update(eval_stats(ev))
        return m

    def _store(self, scope: str, day: str, metrics: dict) -> None:
        if not self.save_metrics:
            return
        with self.db.tx() as c:
            for k, v in metrics.items():
                if k.startswith("_") or v is None or not isinstance(v, (int, float)):
                    continue
                c.execute("INSERT INTO daily_metrics (scope, day, metric, value) VALUES (?, ?, ?, ?)"
                          " ON CONFLICT (scope, day, metric) DO UPDATE SET value = excluded.value",
                          (scope, day, k, float(v)))

    def history(self, scope: str, metric: str, day: str) -> dict:
        """Earlier days of one metric: yesterday, 7-day mean and median, all-time
        mean and median, and how many days there are."""
        rows = self.db.query("SELECT day, value FROM daily_metrics WHERE scope = ? AND metric = ? AND day < ?"
                             " ORDER BY day DESC", (scope, metric, day))
        vals = [r["value"] for r in rows]
        prev_day = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        week = vals[:7]
        return {
            "n": len(vals),
            "yesterday": rows[0]["value"] if rows and rows[0]["day"] == prev_day else None,
            "mean7": sum(week) / len(week) if week else None,
            "median7": statistics.median(week) if week else None,
            "mean_all": sum(vals) / len(vals) if vals else None,
            "median_all": statistics.median(vals) if vals else None,
        }

    def _trend_rows(self, scope: str, day: str, metrics: dict, names: list[tuple[str, str]],
                    full: bool = False) -> list[str]:
        if full:
            out = ["| Metric | Today | Yesterday | 7-day mean | 7-day median | All-time mean | All-time median "
                   "| Δ vs. 7-day median |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
        else:
            out = ["| Metric | Today | 7-day median | Change | All-time average |", "|---|---:|---:|---:|---:|"]
        for key, label in names:
            today = metrics.get(key)
            h = self.history(scope, key, day)
            pct = key.endswith("_share") or key.endswith("_rate") or key == "coverage"
            fmt = _pct if pct else _num
            med = h["median7"]
            if today is None or med is None:
                change = "-"
            elif med:
                change = f"{(today - med) / med:+.0%}"
            else:
                change = "new" if today else "0%"
            if full:
                out.append(f"| {label} | {fmt(today)} | {fmt(h['yesterday'])} | {fmt(h['mean7'])} | {fmt(med)} | "
                           f"{fmt(h['mean_all'])} | {fmt(h['median_all'])} | {change} |")
            else:
                out.append(f"| {label} | {fmt(today)} | {fmt(med)} | {change} | {fmt(h['mean_all'])} |")
        return out

    def _flags(self, scope: str, label: str, day: str, m: dict, absolute: bool = True) -> list[str]:
        """Changes against earlier days at every level; counts that should be
        zero only at source level, so they aren't repeated three times."""
        flags = []
        if absolute:
            if m.get("missing_minutes"):
                flags.append(f"{label}: unreadable for {m['missing_minutes']} minute(s)")
            for key in ("invalid_outputs", "model_errors", "unjudged_lines", "dropped_lines"):
                if m.get(key):
                    flags.append(f"{label}: {m[key]:,} {key.replace('_', ' ')}")
        checks = [("lines", "lines", True), ("errors", "error lines", False),
                  ("lag_p95_ms", "p95 read-to-judged time (ms)", False),
                  ("wait_p95_ms", "p95 queue wait (ms)", False), ("backlog_max_windows", "largest backlog", False),
                  ("latency_p95_ms", "p95 model time (ms)", False)]
        for key, name, both_ways in checks:
            today = m.get(key)
            h = self.history(scope, key, day)
            med, n = h["median7"], h["n"]
            if today is None or med is None or n < FLAG_MIN_HISTORY:
                continue
            if med > 0 and today >= FLAG_RATIO * med and today - med >= FLAG_MIN_CHANGE[key]:
                flags.append(f"{label}: {name} {_num(today)}, {today / med:.1f}x its 7-day median ({_num(med)})")
            elif both_ways and med > 0 and today <= med / FLAG_RATIO and med - today >= FLAG_MIN_CHANGE[key]:
                flags.append(f"{label}: {name} {_num(today)}, down from a 7-day median of {_num(med)}")
        return flags

    # -- an app's report ---------------------------------------------------------

    def build(self, app: str, sources: list[SourceConfig], leads: list[str], day: str, now: float) -> tuple[str, str]:
        start, end = _day_bounds(day)
        ms = {s.id: self.source_metrics(s, day) for s in sources}
        total = {k: sum((ms[s.id].get(k) or 0) for s in sources)
                 for k in ("lines", "errors", "warnings", "chars", "incidents_opened", "incidents_resolved",
                           "incidents_outstanding", "incidents_muted", "incidents_attention", "incidents_low_open",
                           "findings_counted", "recurrences", "covered_minutes", "missing_minutes", "noise_patterns")}
        rep_lines = sum((ms[s.id]["repetitive_share"] or 0) * ms[s.id]["lines"] for s in sources)
        total["repetitive_share"] = rep_lines / total["lines"] if total["lines"] else None
        total["coverage"] = min(ms[s.id]["coverage"] for s in sources) if sources else None

        o = [f"# {app}: daily log report, {_pretty_day(day)}", ""]
        o.append(f"Written {datetime.fromtimestamp(now):%Y-%m-%d %H:%M} by log-monitor on {self.host}. "
                 "Counts cover every line the monitor read that day (local time), including lines its "
                 "ignore patterns keep from the model." + (f" Leads: {', '.join('@' + x for x in leads)}." if leads else ""))
        o.append("")

        # Overview
        o += ["## Overview", "",
              "| Source | Lines | Volume | Per minute | Busiest hour | Monitored | Errors | Warnings |",
              "|---|---:|---:|---:|---|---:|---:|---:|"]
        for s in sources:
            m = ms[s.id]
            busiest = max(m["_hours"], key=lambda h: h["lines"]) if m["_hours"] else None
            busiest_txt = f"{_hm(busiest['hour'])} ({busiest['lines']:,})" if busiest else "-"
            o.append(f"| {s.id} | {m['lines']:,} | {m['chars'] / 1e6:,.1f} MB | {m['lines'] / MINUTES_PER_DAY:,.1f} | "
                     f"{busiest_txt} | {m['covered_minutes'] / 60:.1f} h | {m['errors']:,} | {m['warnings']:,} |")
        o.append("")
        for s in sources:
            where = f"journal {s.journal.scope}:{s.journal.unit}" if s.journal else s.location
            where += f" on {s.host or self.host}"
            o.append(f"- {s.id}: {where}")
        o.append("")

        # Incidents: what needs someone first; the full list is at the end.
        incs = [(s.id, r) for s in sources for r in ms[s.id]["_incidents"]]
        attention = sorted(((s, r) for s in sources for r in ms[s.id]["_attention"]),
                           key=lambda x: (-SEVERITIES.index(x[1]["severity"]), x[1]["first_seen"]))
        owners = self.owners([r["id"] for _, r in attention])
        o += ["## Need attention", "",
              f"{len(attention)} incident(s) of medium or higher severity, not muted, still open at the end of the day."
              + (" None." if not attention else ""), ""]
        for s, r in attention:
            who = owners.get(r["id"]) or s.escalation.mentions
            o.append(f"- inc_{r['id']:04d} {s.id}/{r['incident_key']} ({r['severity']}, {r['state']}, open "
                     f"{_age(end - r['first_seen'])}, last seen {_hm(r['last_seen'])}"
                     + (f", {', '.join(w.lstrip('@') for w in who)}" if who else "") + f"): {redact(r['summary'])[:240]}")
        if attention:
            o.append("")
        o += ["## Incidents", "",
              f"Opened {total['incidents_opened']}, resolved {total['incidents_resolved']}, "
              f"low and still open {total['incidents_low_open']}, muted as harmless "
              f"{total['incidents_muted']}, recurring {total['recurrences']}. Every incident of the day is listed "
              "under Incident details at the end.", ""]
        counted = [(s.id, c) for s in sources for c in ms[s.id]["_counted"]]
        if counted:
            o += ["Counted, not reported (findings the app's owners asked to count instead of report):", ""]
            for sid, c in counted:
                o.append(f"- {sid}: {c['label']} x{c['count']}, last at {_hm(c['last_seen'])}: {redact(c['last_summary'])[:200]}")
            o.append("")

        details = []
        for sid, r in incs:
            tags = []
            if start <= r["first_seen"] < end:
                tags.append(f"opened {_hm(r['first_seen'])}")
            if r["recurrence_of"]:
                tags.append(f"recurrence of inc_{r['recurrence_of']:04d}")
            if r["resolved_at"] and start <= r["resolved_at"] < end:
                tags.append(f"resolved {_hm(r['resolved_at'])}" + (f": {r['resolution_note']}" if r["resolution_note"] else ""))
            details.append(f"- inc_{r['id']:04d} {sid}/{r['incident_key']} ({r['severity']} {r['category']}, now {r['state']}, "
                           f"x{r['occurrences']}; {', '.join(tags) or 'still open'}): {redact(r['summary'])[:240]}")

        # Errors and warnings by pattern
        o += ["## Errors and warnings", "", "Grouped by pattern (numbers, IDs and times masked).", ""]
        for level in ("error", "warning"):
            rows = [(s.id, p) for s in sources for p in ms[s.id]["_patterns"]
                    if level_of(p["sample"], compile_errors(s.error_patterns)) == level]
            rows.sort(key=lambda x: -x[1]["count"])
            o += [f"### {level.capitalize()}s", ""]
            if not rows:
                o += [f"No {level} lines.", ""]
                continue
            o += ["| Lines | Source | First | Last | Example |", "|---:|---|---|---|---|"]
            for sid, p in rows[:TOP_LEVEL_PATTERNS]:
                o.append(f"| {p['count']:,} | {sid} | {_hm(p['first_seen'])} | {_hm(p['last_seen'])} | {_code(p['sample'])} |")
            if len(rows) > TOP_LEVEL_PATTERNS:
                o += ["", f"{len(rows) - TOP_LEVEL_PATTERNS} more {level} pattern(s) not shown."]
            o.append("")

        # Log hygiene
        o += ["## Log hygiene", "",
              f"Repetitive lines are lines whose pattern came up at least {self.cfg.repeat_min_count} times that day. "
              f"Likely noise is a pattern that is at least {self.cfg.noise_share:.0%} of a source's lines and at least "
              f"{self.cfg.noise_min_count:,} lines a day. If a line says nothing new each time, consider logging it at "
              "debug level, only on a change or failure, or as a periodic count.", ""]
        for s in sources:
            m = ms[s.id]
            if not m["lines"]:
                o.append(f"- {s.id}: no lines that day")
                continue
            avg_len = m["chars"] / m["lines"] if m["chars"] else None
            o.append(f"- {s.id}: {_pct(m['repetitive_share'])} repetitive, {m['patterns']:,} distinct patterns, "
                     f"{m['lines'] / MINUTES_PER_DAY:,.1f} lines a minute"
                     + (f", {avg_len:,.0f} characters a line on average" if avg_len else ""))
            for p in m["_noise"]:
                o.append(f"  - likely noise, {p['count'] / m['lines']:.0%} ({p['count']:,} lines): {_code(p['sample'], 300)}")
        noise_incs = [(sid, r) for sid, r in incs if r["category"] == "noise"]
        if noise_incs:
            o += ["", "Noise the model reported:"]
            for sid, r in noise_incs:
                o.append(f"- {sid}/{r['incident_key']} (now {r['state']}): {redact(r['summary'])[:240]}")
        o.append("")

        # Trends
        o += ["## Trends", ""]
        names = [("lines", "Lines"), ("errors", "Error lines"), ("warnings", "Warning lines"),
                 ("patterns", "Distinct patterns"), ("new_patterns", "New patterns"),
                 ("repetitive_share", "Repetitive share"), ("incidents_opened", "Incidents opened"),
                 ("coverage", "Coverage")]
        for s in sources:
            o += [f"### {s.id}", ""] + self._trend_rows(s.id, day, ms[s.id], names) + [""]

        # Observations
        watch: dict[tuple[str, str], dict] = {}
        for s in sources:
            for r in ms[s.id]["_evaluations"]:
                for f in json.loads(r["findings"] or "[]"):
                    if f.get("suggested_action") == "watch":
                        w = watch.setdefault((s.id, f["incident_key"]), {"n": 0, "obs": ""})
                        w["n"] += 1
                        w["obs"] = f.get("observation", "")
        o += ["## Observations", "", "Potential problems the monitor is keeping an eye on.", ""]
        if not watch:
            o += ["None.", ""]
        for (sid, key), w in watch.items():
            o.append(f"- Watching: {sid}/{key}, seen {w['n']} time(s): {w['obs'][:200]}")
        if watch:
            o.append("")

        # Coverage
        o += ["## Coverage", "",
              "| Source | Monitored | Unreadable | Longest queue wait | Read to judged (median / max) | Dropped | Unjudged | Ignored |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for s in sources:
            m = ms[s.id]
            o.append(f"| {s.id} | {_pct(m['coverage'])} | {m['missing_minutes']} min | {_secs(m['wait_max_ms'])} | "
                     f"{_secs(m['lag_median_ms'])} / {_secs(m['lag_max_ms'])} | {m['dropped_lines']:,} | "
                     f"{m['unjudged_lines']:,} | {m['ignored_lines']:,} |")
        o += ["", "Monitored is the share of the day's minutes the monitor read the source. Dropped lines were left "
              "out by the backlog safety limit; unjudged lines were in turns whose model output failed twice; "
              "ignored lines match the source's ignore patterns.", ""]

        # Recommendations
        recs: dict[tuple[str, str], dict] = {}
        for s in sources:
            for r in ms[s.id]["_evaluations"]:
                for f in json.loads(r["findings"] or "[]"):
                    e = recs.setdefault((s.id, f["incident_key"]),
                                        {"n": 0, "sev": "low", "cat": f.get("category"), "obs": "", "act": ""})
                    e["n"] += 1
                    sev = f.get("severity", "low")
                    if sev in SEVERITIES and SEVERITIES.index(sev) > SEVERITIES.index(e["sev"]):
                        e["sev"] = sev
                    e["obs"], e["act"] = f.get("observation", ""), f.get("suggested_action", "")
        o += ["## Recommendations", "", "Findings the model made that day, with the newest observation for each.", ""]
        if not recs:
            o += ["None.", ""]
        for (sid, key), e in sorted(recs.items(), key=lambda kv: -kv[1]["n"]):
            what = "change the logging" if e["cat"] == "noise" else e["act"]
            o.append(f"- {sid}/{key} ({e['sev']} {e['cat']}, x{e['n']}, suggested: {what}): {e['obs'][:300]}")
        if recs:
            o.append("")

        # Appendix: top and new patterns
        o += ["## Top patterns", ""]
        for s in sources:
            m = ms[s.id]
            if not m["_patterns"]:
                continue
            o += [f"### {s.id}", "", "| Lines | Share | First | Last | Example |", "|---:|---:|---|---|---|"]
            for p in m["_patterns"][:TOP_PATTERNS]:
                o.append(f"| {p['count']:,} | {p['count'] / m['lines']:.1%} | {_hm(p['first_seen'])} | "
                         f"{_hm(p['last_seen'])} | {_code(p['sample'])} |")
            if m["_new"]:
                o += ["", "New patterns (not seen the day before):", ""]
                for p in m["_new"][:NEW_PATTERNS]:
                    o.append(f"- {p['count']:,} lines from {_hm(p['first_seen'])}: {_code(p['sample'], 300)}")
            o.append("")

        o += ["## Incident details", ""] + (details or ["None."]) + [""]

        for s in sources:
            self._store(s.id, day, ms[s.id])
        self._store(f"app:{app}", day, total)

        post = [f"- {total['incidents_attention']} need attention"
                + (": " + "; ".join(
                    f"inc_{r['id']:04d} {r['incident_key']} ({r['severity']}, {_age(end - r['first_seen'])}"
                    + (f", {', '.join(w.lstrip('@') for w in (owners.get(r['id']) or s.escalation.mentions))}"
                       if (owners.get(r['id']) or s.escalation.mentions) else "") + ")"
                    for s, r in attention[:POST_ATTENTION])
                   + (f"; {len(attention) - POST_ATTENTION} more in the report" if len(attention) > POST_ATTENTION else "")
                   if attention else ""),
                f"- {total['lines']:,} lines read",
                f"- {total['incidents_resolved']} incident(s) resolved, {total['incidents_low_open']} low still open"
                + (f", {total['incidents_muted']} muted as harmless" if total["incidents_muted"] else "")
                + (f", {total['findings_counted']} counted, not reported" if total["findings_counted"] else "")]
        if total["incidents_opened"]:
            post.append(f"- {total['incidents_opened']} incident(s) opened")
        if total["repetitive_share"] is not None:
            post.append(f"- {_pct(total['repetitive_share'])} repetitive log entries")
        post.append(f"- {_pct(total['coverage'])} monitoring coverage")
        return "\n".join(o).rstrip() + "\n", "\n".join(post)

    # -- the monitor's own report ----------------------------------------------

    def build_monitor(self, sources: list[SourceConfig], leads: list[str], day: str, now: float) -> tuple[str, str]:
        """The monitor's own report, at three levels: global (the monitor's
        health and capacity), application (which app is driving a change) and
        source (which log file or unit)."""
        start, end = _day_bounds(day)
        name = self.cfg.monitor_name
        ms = {s.id: self.source_metrics(s, day) for s in sources}
        apps: dict[str, list[SourceConfig]] = {}
        for s in sources:
            apps.setdefault(s.app, []).append(s)

        def level(srcs: list[SourceConfig]) -> dict:
            m = eval_stats([r for s in srcs for r in ms[s.id]["_evaluations"]])
            for k in ("lines", "errors", "missing_minutes"):
                m[k] = sum(ms[s.id][k] for s in srcs)
            m["coverage"] = min((ms[s.id]["coverage"] for s in srcs), default=None)
            return m

        g = level(sources)
        am = {app: level(srcs) for app, srcs in apps.items()}
        ob = self.db.query("SELECT kind, sent_at, refused_at, attempts, last_error, created_at FROM outbox"
                           " WHERE created_at >= ? AND created_at < ?", (start, end))
        g["deliveries"] = len(ob)
        g["deliveries_refused"] = sum(1 for r in ob if r["refused_at"])
        g["deliveries_retried"] = sum(1 for r in ob if (r["attempts"] or 0) > 1)
        g["deliveries_unsent"] = sum(1 for r in ob if not r["sent_at"] and not r["refused_at"])
        g["delivery_failures"] = g["deliveries_refused"] + g["deliveries_unsent"]
        all_minutes = self.db.query("SELECT COUNT(DISTINCT minute) AS n FROM coverage_minutes WHERE minute >= ? AND minute < ?",
                                    (int(start // 60), int(end // 60)))[0]["n"]
        g["monitor_down_minutes"] = MINUTES_PER_DAY - all_minutes
        slots: dict[str, float] = {}
        for s in sources:
            slots[str(s.model_slot)] = slots.get(str(s.model_slot), 0.0) + ms[s.id]["model_busy_seconds"]
        for slot, busy in slots.items():
            g[f"slot_{slot}_busy_share"] = busy / 86400
        prev_day = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        reports = self.db.query("SELECT app, posted_at, last_error FROM daily_reports WHERE day = ?", (prev_day,))

        flags: list[str] = []
        # A level made of one part would repeat that part's flags word for word:
        # the whole monitor with one app, an app with one source.
        if len(apps) > 1:
            flags += self._flags("monitor", "Whole monitor", day, g, absolute=False)
        for app, srcs in apps.items():
            if len(srcs) > 1:
                flags += self._flags(f"app:{app}", app, day, am[app], absolute=False)
        for s in sources:
            flags += self._flags(s.id, f"{s.app} / {s.id}", day, ms[s.id])
        if g["delivery_failures"]:
            flags.append(f"Relay: {g['deliveries_refused']} refused and {g['deliveries_unsent']} unsent message(s)")
        if g["monitor_down_minutes"] and all_minutes:
            flags.append(f"the monitor was not running for {g['monitor_down_minutes']} minute(s)")
        for r in reports:
            if not r["posted_at"]:
                flags.append(f"the previous day's report for {r['app']} was never posted: {r['last_error'] or 'no error recorded'}")
        flags = list(dict.fromkeys(flags))

        o = [f"# {name}: daily report, {_pretty_day(day)}", "",
             f"Written {datetime.fromtimestamp(now):%Y-%m-%d %H:%M} by log-monitor on {self.host}.", "",
             MONITOR_NOTE.format(leads=", ".join("@" + x for x in leads) or "the reader"), ""]
        o += ["## Flags", ""]
        o += [f"- {f}" for f in flags] if flags else ["Nothing stands out."]
        o += ["", "Timings: model time is one window's model calls; queue wait is a window ready until its model "
              "call starts (other sources on the same slot go first); read to judged is a window's first line "
              "read until the window is judged (lines are read within about a second of being written). Cache "
              "hits are prompt tokens the server reused instead of processing them again.", ""]

        def timing_cells(m: dict) -> str:
            return " | ".join(f"{_secs(m[f'{k}_median_ms'])} / {_secs(m[f'{k}_p95_ms'])} / {_secs(m[f'{k}_p99_ms'])}"
                              for k in ("latency", "wait", "lag"))

        # Global
        o += ["## Global", "",
              f"- Windows judged: {g['windows']:,} in {g['turns']:,} model turns",
              f"- Model time median / p95 / p99: {_secs(g['latency_median_ms'])} / {_secs(g['latency_p95_ms'])} / "
              f"{_secs(g['latency_p99_ms'])}",
              f"- Queue wait median / p95 / p99: {_secs(g['wait_median_ms'])} / {_secs(g['wait_p95_ms'])} / "
              f"{_secs(g['wait_p99_ms'])}",
              f"- Read to judged median / p95 / p99: {_secs(g['lag_median_ms'])} / {_secs(g['lag_p95_ms'])} / "
              f"{_secs(g['lag_p99_ms'])}",
              f"- Tokens: {g['input_tokens']:,} in, {g['output_tokens']:,} out; prompt cache hits "
              f"{_pct(g['cache_hit_rate'])} of input tokens",
              f"- Context restarts: {g['resets']:,}; largest context {g['max_context_tokens']:,} tokens "
              f"(budget {self.settings.model.context_tokens:,})",
              f"- Invalid model outputs: {g['invalid_outputs']}; model errors: {g['model_errors']}",
              f"- Lines: {g['lines']:,} read; {g['dropped_lines']:,} dropped, {g['unjudged_lines']:,} unjudged, "
              f"{g['ignored_lines']:,} ignored by pattern",
              f"- Relay: {g['deliveries']} message(s) queued, {g['deliveries_retried']} needed retries, "
              f"{g['deliveries_refused']} refused, {g['deliveries_unsent']} still unsent",
              f"- Monitor not running: {g['monitor_down_minutes']} minute(s)", "",
              "### Slot load", ""]
        for slot, busy in sorted(slots.items()):
            users = ", ".join(s.id for s in sources if str(s.model_slot) == slot)
            o.append(f"- Slot {slot}: {busy / 86400:.1%} busy ({busy / 3600:.1f} h), used by {users}")
        o += ["", "### Trends", ""] + self._trend_rows("monitor", day, g, [
            ("lines", "Lines read"), ("windows", "Windows"), ("turns", "Model turns"),
            ("latency_median_ms", "Model time, median (ms)"), ("latency_p95_ms", "Model time, p95 (ms)"),
            ("latency_p99_ms", "Model time, p99 (ms)"), ("wait_p95_ms", "Queue wait, p95 (ms)"),
            ("wait_p99_ms", "Queue wait, p99 (ms)"), ("lag_p95_ms", "Read to judged, p95 (ms)"),
            ("lag_p99_ms", "Read to judged, p99 (ms)"), ("input_tokens", "Tokens in"), ("output_tokens", "Tokens out"),
            ("cache_hit_rate", "Cache hit rate"), ("resets", "Context restarts"),
            ("backlog_max_windows", "Largest backlog"), ("invalid_outputs", "Invalid outputs"),
            ("model_errors", "Model errors"), ("delivery_failures", "Failed Relay deliveries"),
            ("monitor_down_minutes", "Minutes not running"),
        ] + [(f"slot_{slot}_busy_share", f"Slot {slot} busy share") for slot in sorted(slots)], full=True) + [""]

        # Applications
        o += ["## Applications", "",
              "| App | Lines | Windows | Turns | Model time (med / p95 / p99) | Queue wait (med / p95 / p99) | "
              "Read to judged (med / p95 / p99) | Tokens in / out | Cache hits | Restarts | Max backlog | "
              "Invalid / errors | Monitored |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for app in apps:
            m = am[app]
            o.append(f"| {app} | {m['lines']:,} | {m['windows']:,} | {m['turns']:,} | {timing_cells(m)} | "
                     f"{m['input_tokens']:,} / {m['output_tokens']:,} | {_pct(m['cache_hit_rate'])} | {m['resets']} | "
                     f"{m['backlog_max_windows']} | {m['invalid_outputs']} / {m['model_errors']} | {_pct(m['coverage'])} |")
        o.append("")
        app_trends = [("lines", "Lines"), ("errors", "Error lines"), ("turns", "Model turns"),
                      ("latency_p95_ms", "Model time, p95 (ms)"), ("latency_p99_ms", "Model time, p99 (ms)"),
                      ("wait_p95_ms", "Queue wait, p95 (ms)"), ("lag_p95_ms", "Read to judged, p95 (ms)"),
                      ("lag_p99_ms", "Read to judged, p99 (ms)"), ("input_tokens", "Tokens in"),
                      ("cache_hit_rate", "Cache hit rate"), ("backlog_max_windows", "Largest backlog")]
        for app in apps:
            o += [f"### {app}", ""] + self._trend_rows(f"app:{app}", day, am[app], app_trends, full=True) + [""]

        # Sources
        o += ["## Sources", "",
              "| Source | App | Lines | Windows | Turns | Model time (med / p95 / p99) | Queue wait (med / p95 / p99) | "
              "Read to judged (med / p95 / p99) | Tokens in / out | Cache hits | Restarts | Max context | Max backlog | "
              "Invalid / errors | Dropped / unjudged | Monitored |",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for s in sources:
            m = ms[s.id]
            o.append(f"| {s.id} | {s.app} | {m['lines']:,} | {m['windows']:,} | {m['turns']:,} | {timing_cells(m)} | "
                     f"{m['input_tokens']:,} / {m['output_tokens']:,} | {_pct(m['cache_hit_rate'])} | {m['resets']} | "
                     f"{m['max_context_tokens']:,} | {m['backlog_max_windows']} | {m['invalid_outputs']} / "
                     f"{m['model_errors']} | {m['dropped_lines']:,} / {m['unjudged_lines']:,} | {_pct(m['coverage'])} |")
        o.append("")
        src_trends = app_trends + [("resets", "Context restarts"), ("unjudged_lines", "Unjudged lines"),
                                   ("missing_minutes", "Minutes unreadable")]
        for s in sources:
            o += [f"### {s.app} / {s.id}", ""] + self._trend_rows(s.id, day, ms[s.id], src_trends, full=True) + [""]

        for s in sources:
            self._store(s.id, day, ms[s.id])
        for app in apps:
            self._store(f"app:{app}", day, am[app])
        self._store("monitor", day, g)

        post = [f"- {g['windows']:,} windows judged in {g['turns']:,} turns; model time median "
                f"{_secs(g['latency_median_ms'])}, p95 {_secs(g['latency_p95_ms'])}, p99 {_secs(g['latency_p99_ms'])}",
                f"- {_pct(g['cache_hit_rate'])} prompt cache hits, {g['resets']} context restarts"
                if g["cache_hit_rate"] is not None else f"- {g['resets']} context restarts",
                f"- {g['invalid_outputs']} invalid outputs, {g['model_errors']} model errors, "
                f"{g['delivery_failures']} failed Relay deliveries",
                f"- {len(flags)} flag(s) to look at" if flags else "- nothing flagged"]
        return "\n".join(o).rstrip() + "\n", "\n".join(post)
