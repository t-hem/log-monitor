"""The monitor loop: tail every source at once, window, judge, checkpoint.

Each source runs in its own task (SRC-0), so a slow, missing or failing
source never holds up another; a source may be a file, a local journal or
a journal on another machine (remote.py). Model calls go through one queue
per llama.cpp slot (WIN-5, MOD-5): if the model falls behind, a source's
waiting windows are merged into one, never dropped. Each source keeps one
running conversation with the model (stream.py). If the model is down,
windows stay queued and their offsets are not saved, so nothing is lost
across a restart (REL-2).

Each judged window is recorded in ``evaluations``, its findings go through
the incident store (the INC-2 gate, which writes sends to the outbox), and
it is passed to ``on_result``. The loop also writes a heartbeat for the
watchdog and runs the daily reports.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from log_monitor.analysis import AnalysisResult
from log_monitor.config import Settings, SourceConfig, load_settings
from log_monitor.db import Database
from log_monitor.escalate import LogNotifier, Notifier, Outbox
from log_monitor.incidents import IncidentStore, Outcome
from log_monitor.journal import JournalTailer
from log_monitor.model import ModelClient
from log_monitor.patterns import PatternStats, compile_errors, day_of
from log_monitor.remote import RemoteHost
from log_monitor.report import DailyReports
from log_monitor.stream import StreamSession
from log_monitor.tail import SourceTailer
from log_monitor.window import Window, WindowBuilder

log = logging.getLogger("log_monitor")

BACKOFF_START = 5.0
BACKOFF_MAX = 120.0

ResultHandler = Callable[[SourceConfig, Window, AnalysisResult], Awaitable[None] | None]


@dataclass
class _Lane:
    pending: OrderedDict = field(default_factory=OrderedDict)  # source id -> Window
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    judging: str | None = None  # the source whose window is with the model now


@dataclass
class SourceHealth:
    tracked_files: int = 0
    missing: bool = False
    last_line_at: float | None = None
    last_evaluation_at: float | None = None
    lines_read: int = 0
    error: str | None = None
    missing_since: float | None = None  # wall clock, when the source became unreadable
    unreachable: bool = False  # a remote source whose host can't be reached
    # When the oldest line not yet judged was read, by stage (wall clock):
    # still in the window builder, queued for the model, or being judged.
    # The watchdog's stall check reads waiting_since.
    buffered_since: float | None = None
    queued_since: float | None = None
    judging_since: float | None = None

    @property
    def waiting_since(self) -> float | None:
        times = [t for t in (self.buffered_since, self.queued_since, self.judging_since) if t is not None]
        return min(times) if times else None


class Monitor:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        client: ModelClient,
        on_result: ResultHandler | None = None,
        clock: Callable[[], float] = time.monotonic,
        notifier: Notifier | None = None,
        wall_clock: Callable[[], float] = time.time,
        config_path: str | Path | None = None,
    ):
        self.settings = settings
        # SRC-3: config.yaml is watched while running; changed sources are
        # applied live (apply_settings), anything else waits for a restart.
        self.config_path = Path(config_path) if config_path else None
        self._config_mtime = self.config_path.stat().st_mtime if self.config_path else 0.0
        self._started_with = settings.restart_settings()
        self.restart_needed: list[str] = []
        self._stop: asyncio.Event | None = None
        self._source_tasks: dict[str, asyncio.Task] = {}
        self._lane_tasks: dict[int | None, asyncio.Task] = {}
        self._remotes: dict[str, RemoteHost] = {}
        self._apply_lock = asyncio.Lock()
        self.db = db
        self.client = client
        self.on_result = on_result
        self.wall_clock = wall_clock
        self.incidents = IncidentStore(db, settings)
        self.outbox = Outbox(db, notifier or LogNotifier(), wall_clock)
        self.clock = clock
        self.sources = {s.id: s for s in settings.sources if not s.paused}
        self.tailers: dict[str, SourceTailer | JournalTailer] = {}
        self.health: dict[str, SourceHealth] = {sid: SourceHealth() for sid in self.sources}
        # One model queue per slot lane (WIN-5), so a busy lane (e.g. a dense
        # log on slot 0) never delays sources pinned to another slot.
        self._lanes: dict[int | None, _Lane] = {}
        for s in self.sources.values():
            self._lanes.setdefault(s.model_slot, _Lane())
        self.model_down_since: float | None = None
        self.patterns = PatternStats(db, wall_clock)
        self.sessions: dict[str, StreamSession] = {
            sid: make_session(client, settings, s, self.patterns) for sid, s in self.sources.items()
        }
        self.reports = DailyReports(settings, db, self.outbox.notifier, self.patterns, wall_clock)

    async def run(self, stop: asyncio.Event) -> None:
        self._stop = stop
        self._remotes = make_remotes(self.settings)
        for sid, src in list(self.sources.items()):
            self.tailers[sid] = await asyncio.to_thread(make_tailer, src, self.db, self._remotes, self.settings)
            self._source_tasks[sid] = asyncio.create_task(self._source_loop(src, stop), name=f"source:{sid}")
        for slot in list(self._lanes):
            self._start_lane(slot)
        tasks: list[asyncio.Task] = []
        tasks.append(asyncio.create_task(self.outbox.run(stop), name="outbox"))
        if self.config_path is not None:
            tasks.append(asyncio.create_task(self._watch_config(stop), name="config-watch"))
        if self.settings.reports.enabled:
            tasks.append(asyncio.create_task(self.reports.run(stop), name="daily-reports"))
        tasks.append(asyncio.create_task(self._heartbeat(stop), name="heartbeat"))
        tasks.append(asyncio.create_task(self._close_stale(stop), name="close-stale"))
        try:
            await stop.wait()
        finally:
            tasks += list(self._source_tasks.values()) + list(self._lane_tasks.values())
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for t in self.tailers.values():
                t.close()
            self.patterns.flush()

    async def _heartbeat(self, stop: asyncio.Event, every: float = 30.0) -> None:
        """Liveness for the watchdog (watchdog.py), which runs separately."""
        started = self.wall_clock()
        while not stop.is_set():
            now = self.wall_clock()
            state = {
                "pid": os.getpid(), "started_at": started,
                "model_down_since": self.model_down_since,
                "pending": {str(slot): len(lane.pending) for slot, lane in self._lanes.items()},
                "restart_needed": self.restart_needed,
                "sources": {sid: {"missing": h.missing, "error": h.error, "lines_read": h.lines_read,
                                  "last_line_at": h.last_line_at, "last_evaluation_at": h.last_evaluation_at,
                                  "waiting_since": h.waiting_since,
                                  "missing_since": h.missing_since, "unreachable": h.unreachable,
                                  "host": self.sources[sid].host or None,
                                  "unavailable_alert_minutes": (
                                      self.settings.host_config(self.sources[sid].host).unavailable_alert_minutes
                                      if self.sources[sid].host else None)}
                            for sid, h in self.health.items() if sid in self.sources},
            }
            try:
                await asyncio.to_thread(self.db.set_state, "heartbeat", json.dumps(state), now)
            except Exception:
                log.exception("heartbeat write failed")
            await _sleep_or_stop(stop, every)

    async def _close_stale(self, stop: asyncio.Event, every: float = 600.0) -> None:
        """Resolve low and medium incidents that stopped happening and that
        nobody acknowledged (Settings.stale). The first sweep waits one
        interval, so a backlog after downtime is judged first."""
        await _sleep_or_stop(stop, every)
        while not stop.is_set():
            st = self.settings.stale
            try:
                closed = await asyncio.to_thread(self.incidents.close_stale, self.wall_clock(),
                                                 st.low_hours, st.medium_hours)
                if closed:
                    log.info("closed %d stale incident(s): %s", len(closed),
                             ", ".join(f"inc_{i:04d}" for i in closed))
            except Exception:
                log.exception("closing stale incidents failed")
            await _sleep_or_stop(stop, every)

    # -- per source --------------------------------------------------------

    async def _source_loop(self, src: SourceConfig, stop: asyncio.Event) -> None:
        tailer = self.tailers[src.id]
        builder = WindowBuilder(src, self.clock())
        health = self.health[src.id]
        first = True
        while not stop.is_set():
            try:
                lines = await asyncio.to_thread(tailer.poll)
                if first:
                    # Save where each file starts, so a restart before the
                    # first window resumes here instead of skipping ahead.
                    await self._checkpoint(src.id, {})
                    first = False
                now = self.clock()
                health.tracked_files = len(tailer.tracked_paths)
                unreachable = bool(getattr(tailer, "unreachable", False))
                if tailer.missing and not health.missing:
                    health.missing_since = self.wall_clock()
                    if unreachable:
                        pass  # the tailer logs host connection problems itself, once per host outage
                    elif isinstance(tailer, JournalTailer):
                        log.warning("source %s: cannot read journal for %s: %s", src.id, src.journal.unit, tailer.error)
                    else:
                        log.warning("source %s: %s matches no files", src.id, src.location)
                elif not tailer.missing:
                    health.missing_since = None
                health.missing = tailer.missing
                health.unreachable = unreachable
                health.error = getattr(tailer, "error", None) if tailer.missing else None
                self.patterns.cover(src.id, self.wall_clock(), tailer.missing)
                if lines:
                    await asyncio.to_thread(self.patterns.add, src.id, [ln.text for ln in lines], self.wall_clock(),
                                            compile_errors(src.error_patterns))
                    health.lines_read += len(lines)
                    health.last_line_at = time.time()
                    if health.buffered_since is None:
                        health.buffered_since = health.last_line_at
                    builder.add(lines, now)
                if builder.due(now):
                    window = builder.take(now)
                    if window is not None:
                        buffered, health.buffered_since = health.buffered_since, None
                        if window.lines:
                            health.queued_since = _earliest(health.queued_since, buffered)
                            self._enqueue(window)
                        else:  # only ignored lines: no model call (WIN-1)
                            await self._checkpoint(window.source_id, window.ends)
                            # Nothing was left to judge, so the source is up to
                            # date (the watchdog's stall check reads this).
                            health.last_evaluation_at = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the other sources running
                health.error = f"{type(exc).__name__}: {exc}"
                log.exception("source %s failed; retrying", src.id)
            await _sleep_or_stop(stop, self.settings.poll_seconds)

    def _enqueue(self, window: Window) -> None:
        sid = window.source_id
        lane = self._lanes[self.sources[sid].model_slot]
        if sid in lane.pending:
            lane.pending[sid] = lane.pending[sid].merge(window, self.sources[sid])
        else:
            lane.pending[sid] = window
        lane.wake.set()

    # -- model queue -------------------------------------------------------

    async def _model_worker(self, stop: asyncio.Event, lane: _Lane) -> None:
        """Runs the lane until stop. A bug in one window must not silently end
        judging for every source on the slot (the task's exception would only
        surface at shutdown): log it and carry on with the next window."""
        while not stop.is_set():
            try:
                await self._model_lane(stop, lane)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("model worker crashed; restarting it")
                await _sleep_or_stop(stop, BACKOFF_START)

    async def _model_lane(self, stop: asyncio.Event, lane: _Lane) -> None:
        backoff = BACKOFF_START
        while not stop.is_set():
            if not lane.pending:
                lane.wake.clear()
                await lane.wake.wait()
                continue
            sid, window = lane.pending.popitem(last=False)
            if sid not in self.sources:  # stopped or archived since it was queued
                continue
            lane.judging = sid  # a live config change waits for this window (apply_settings)
            try:
                ok = await self._judge(lane, sid, window)
            finally:
                lane.judging = None
            if ok:
                backoff = BACKOFF_START
            else:
                await _sleep_or_stop(stop, backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)

    async def _judge(self, lane: _Lane, sid: str, window: Window) -> bool:
        """One window with the model. False after a model error: the window is
        queued again, and the lane waits before the next try."""
        src = self.sources[sid]
        health = self.health[sid]
        health.judging_since, health.queued_since = health.queued_since, None
        started = time.time()
        t0 = self.clock()
        timing = {"wait_ms": int(max(0.0, t0 - window.ready_at) * 1000), "backlog_windows": len(lane.pending)}
        open_incidents = await asyncio.to_thread(self.incidents.open_for_prompt, sid)
        result = await self.sessions[sid].analyse(window, open_incidents)
        timing["lag_ms"] = int(max(0.0, self.clock() - window.opened_at) * 1000)
        await asyncio.to_thread(self._record, src, window, result, started, timing)

        if result.status == "model_error":
            # REL-2: keep the window (merged with anything newer), do
            # not save offsets, and wait before trying again.
            if self.model_down_since is None:
                self.model_down_since = time.time()
                log.error("model unavailable: %s", result.error)
            health.queued_since = _earliest(health.queued_since, health.judging_since)
            health.judging_since = None
            newer = lane.pending.pop(sid, None)
            lane.pending[sid] = window.merge(newer, src) if newer else window
            lane.pending.move_to_end(sid, last=False)
            return False

        if self.model_down_since is not None:
            log.info("model back after %.0f s", time.time() - self.model_down_since)
            self.model_down_since = None
        if result.status == "invalid_output":
            log.warning("source %s: model output failed validation twice: %s", sid, result.error)
        health.last_evaluation_at = time.time()
        health.judging_since = None
        recent_lines, _top = self.patterns.top_recent(sid, 0)
        outcomes = await asyncio.to_thread(
            process_findings, self.incidents, src, window, result, self.wall_clock(), recent_lines
        )
        if any(o.outbox_id for o in outcomes):
            self.outbox.wake()
        await self._checkpoint(window.source_id, window.ends)
        if self.on_result is not None:
            try:
                ret = self.on_result(src, window, result)
                if asyncio.iscoroutine(ret):
                    await ret
            except Exception:
                log.exception("source %s: result handler failed", sid)
        return True

    # -- live config changes (SRC-3) ------------------------------------------

    def _start_lane(self, slot: int | None) -> None:
        lane = self._lanes.setdefault(slot, _Lane())
        if slot not in self._lane_tasks and self._stop is not None:
            self._lane_tasks[slot] = asyncio.create_task(self._model_worker(self._stop, lane), name=f"model:slot={slot}")

    async def _watch_config(self, stop: asyncio.Event, every: float = 5.0) -> None:
        while not stop.is_set():
            await _sleep_or_stop(stop, every)
            try:
                mtime = self.config_path.stat().st_mtime
                if mtime == self._config_mtime:
                    continue
                self._config_mtime = mtime
                try:
                    new = await asyncio.to_thread(load_settings, self.config_path)
                except Exception as exc:  # keep running on the last good config
                    log.error("config %s changed but is not valid; keeping the running settings: %s",
                              self.config_path, exc)
                    continue
                await self.apply_settings(new)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("applying the changed config failed")

    async def apply_settings(self, new: Settings) -> dict[str, list[str]]:
        """Start added sources, stop removed, paused and archived ones, and
        restart changed ones (from their saved position, with a fresh model
        conversation). Anything else that changed waits for a restart."""
        async with self._apply_lock:
            old = {sid: src.model_dump() for sid, src in self.sources.items()}
            want = {s.id: s for s in new.sources if not s.paused}
            stopped = [sid for sid in old if sid not in want]
            started = [sid for sid in want if sid not in old]
            changed = [sid for sid in want if sid in old and want[sid].model_dump() != old[sid]]
            for sid in stopped + changed:
                await self._stop_source(sid)
            # Shared objects (reports, incidents) hold this Settings: update it in place.
            self.settings.sources[:] = new.sources
            self.settings.archived_sources[:] = new.archived_sources
            self.settings.poll_seconds = new.poll_seconds
            for sid in started + changed:
                await self._start_source(want[sid])
            self.restart_needed = sorted(
                k for k, v in new.restart_settings().items() if v != self._started_with.get(k))
            if stopped or started or changed:
                log.info("config applied: started %s, stopped %s, restarted %s", started or "none",
                         stopped or "none", changed or "none")
            if self.restart_needed:
                log.warning("config: %s changed; applies after a restart", ", ".join(self.restart_needed))
            return {"started": started, "stopped": stopped, "restarted": changed}

    async def _stop_source(self, sid: str) -> None:
        task = self._source_tasks.pop(sid, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for lane in self._lanes.values():
            lane.pending.pop(sid, None)  # not checkpointed: read again if it comes back
        # A window with the model finishes first, so its lines are saved as
        # judged and not judged again by the restarted source.
        while any(lane.judging == sid for lane in self._lanes.values()):
            await asyncio.sleep(0.2)
        self.sources.pop(sid, None)
        self.sessions.pop(sid, None)
        self.health.pop(sid, None)
        tailer = self.tailers.pop(sid, None)
        if tailer is not None:
            await asyncio.to_thread(tailer.close)

    async def _start_source(self, src: SourceConfig) -> None:
        if src.host and src.host not in self._remotes:
            self._remotes.update({k: v for k, v in make_remotes(self.settings).items() if k not in self._remotes})
        self.sources[src.id] = src
        self.health[src.id] = SourceHealth()
        self.sessions[src.id] = make_session(self.client, self.settings, src, self.patterns)
        self.tailers[src.id] = await asyncio.to_thread(make_tailer, src, self.db, self._remotes, self.settings)
        self._start_lane(src.model_slot)
        if self._stop is not None:
            self._source_tasks[src.id] = asyncio.create_task(self._source_loop(src, self._stop), name=f"source:{src.id}")

    def _record(self, src: SourceConfig, window: Window, r: AnalysisResult, started: float,
                timing: dict | None = None) -> None:
        self.db.record_evaluation(
            source_id=src.id,
            started_at=started,
            latency_ms=r.latency_ms,
            model=r.model,
            lines=len(window.lines),
            dropped_lines=window.dropped,
            triggered=window.triggered,
            status=r.status,
            window_status=r.window_status,
            findings=[f.model_dump() for f in r.findings],
            rejected=r.rejected,
            raw_output=r.raw_output,
            error=r.error,
            input_tokens=r.input_tokens, output_tokens=r.output_tokens, cached_tokens=r.cached_tokens,
            chunks=r.chunks, context_tokens=r.context_tokens, resets=r.resets,
            ignored_lines=window.ignored, unjudged_lines=r.unjudged_lines,
            **(timing or {}),
        )

    async def _checkpoint(self, source_id: str, ends: dict) -> None:
        await asyncio.to_thread(self.tailers[source_id].commit, self.db, ends)


def process_findings(
    store: IncidentStore, src: SourceConfig, window: Window, result: AnalysisResult, now: float,
    recent_lines: int | None = None,  # lines the source wrote in the last hour, if known
) -> list[Outcome]:
    """Record each validated finding on its incident; the store decides
    whether it is sent (INC-2). Shared with replay mode."""
    if result.status != "ok":
        return []
    evidence = window.evidence()
    evidence.update(result.cited)  # streaming findings may cite lines from earlier turns
    outcomes = []
    snapshot_lines = [ln.text for ln in window.lines]
    for f in result.findings:
        rule = next((r for r in src.drop_findings if r.matches(f.incident_key, f.observation)), None)
        if rule is not None and rule.count_as:
            log.info("source %s: %s counted as %s (drop_findings)", src.id, f.incident_key, rule.count_as)
            store.db.count_finding(src.id, day_of(now), rule.count_as, now, f.observation)
            continue
        if rule is not None and not rule.severity:
            log.info("source %s: %s dropped (drop_findings)", src.id, f.incident_key)
            continue
        if rule is not None and f.severity != rule.severity:
            log.info("source %s: %s set to %s (drop_findings)", src.id, f.incident_key, rule.severity)
            f = f.model_copy(update={"severity": rule.severity})
        cited = [(eid, evidence[eid].text) for eid in f.evidence_ids]
        files = [evidence[eid].path for eid in f.evidence_ids]
        o = store.record(src, f, cited, now, files, recent_lines=recent_lines, snapshot_lines=snapshot_lines)
        log.info("source %s: %s -> incident #%d %s%s", src.id, f.incident_key, o.incident_id, o.action,
                 f" (recurrence of #{o.recurrence_of})" if o.recurrence_of and o.action == "escalated" else "")
        outcomes.append(o)
    return outcomes


def pattern_hint(stats: PatternStats, source_id: str) -> str:
    """The source's most common line patterns of the last hour, for the
    reminder at the end of each turn, so the model can see noise that its
    own chunk only shows a slice of."""
    lines, top = stats.top_recent(source_id, 3)
    if lines < 100 or not top:
        return ""
    shown = "; ".join(f"{c * 100 // lines}% like `{sample[:150]}`" for c, sample in top)
    return f"In the last hour this source wrote {lines} lines; the most common patterns: {shown}."


def make_session(client: ModelClient, settings: Settings, src: SourceConfig,
                 stats: PatternStats | None) -> StreamSession:
    m = settings.model
    return StreamSession(
        client, src, context_tokens=m.context_tokens, chunk_tokens=m.chunk_tokens, reply_tokens=m.max_tokens,
        hints=(lambda sid: pattern_hint(stats, sid)) if stats is not None else None,
    )


def make_remotes(settings: Settings) -> dict[str, RemoteHost]:
    """One RemoteHost per machine, shared by its sources (one backoff)."""
    ssh = settings.ssh
    out: dict[str, RemoteHost] = {}
    for s in settings.sources:
        if s.host and s.host not in out:
            hc = settings.host_config(s.host)
            out[s.host] = RemoteHost(
                s.host, hc.target, connect_timeout=ssh.connect_timeout,
                keepalive_interval=ssh.keepalive_interval, keepalive_count=ssh.keepalive_count,
                identity_file=ssh.identity_file, backoff_start=ssh.backoff_start, backoff_max=ssh.backoff_max,
            )
    return out


def make_tailer(src: SourceConfig, db: Database, remotes: dict[str, RemoteHost] | None = None,
                settings: Settings | None = None) -> SourceTailer | JournalTailer:
    if src.journal is not None:
        remote = None
        if src.host:
            remotes = remotes if remotes is not None else make_remotes(settings or Settings(sources=[src]))
            remote = remotes[src.host]
        timeout = settings.ssh.poll_timeout_seconds if settings is not None else 120.0
        return JournalTailer(
            src.id, src.journal.unit, src.journal.scope, src.start_at, db.journal_cursor(src.id),
            remote=remote, timeout=timeout,
            min_interval=settings.ssh.poll_seconds if (remote is not None and settings is not None) else 0.0,
        )
    return SourceTailer(src.id, src.location, src.start_at, db.offsets_for(src.id))


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


def _earliest(a: float | None, b: float | None) -> float | None:
    return b if a is None else a if b is None else min(a, b)
