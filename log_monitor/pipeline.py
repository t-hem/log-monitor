"""The monitor loop: tail every source at once, window, judge, checkpoint.

Each source runs in its own task (SRC-0), so a slow, missing or failing
source never holds up another. All model calls go through one queue
(WIN-5): if the model falls behind, a source's waiting windows are merged
into one, never dropped. If the model is down, windows stay queued and their
offsets are not saved, so nothing is lost across a restart (REL-2).

Incidents, the INC-2 gate and escalation come next; for now each judged
window is recorded in ``evaluations`` and passed to ``on_result``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from log_monitor.analysis import AnalysisResult, analyse
from log_monitor.config import Settings, SourceConfig
from log_monitor.db import Database
from log_monitor.escalate import LogNotifier, Notifier, Outbox
from log_monitor.incidents import IncidentStore, Outcome
from log_monitor.model import ModelClient
from log_monitor.journal import JournalTailer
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


@dataclass
class SourceHealth:
    tracked_files: int = 0
    missing: bool = False
    last_line_at: float | None = None
    last_evaluation_at: float | None = None
    lines_read: int = 0
    error: str | None = None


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
    ):
        self.settings = settings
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
        # One model queue per slot lane (WIN-5), so a busy lane (e.g. Lumi
        # on slot 0) never delays sources pinned to another slot.
        self._lanes: dict[int | None, _Lane] = {}
        for s in self.sources.values():
            self._lanes.setdefault(s.model_slot, _Lane())
        self.model_down_since: float | None = None

    async def run(self, stop: asyncio.Event) -> None:
        for sid, src in self.sources.items():
            self.tailers[sid] = await asyncio.to_thread(make_tailer, src, self.db)
        tasks = [asyncio.create_task(self._source_loop(s, stop), name=f"source:{s.id}")
                 for s in self.sources.values()]
        for slot, lane in self._lanes.items():
            tasks.append(asyncio.create_task(self._model_worker(stop, lane), name=f"model:slot={slot}"))
        tasks.append(asyncio.create_task(self.outbox.run(stop), name="outbox"))
        try:
            await stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for t in self.tailers.values():
                t.close()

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
                if tailer.missing and not health.missing:
                    if isinstance(tailer, JournalTailer):
                        log.warning("source %s: cannot read journal for %s: %s", src.id, src.journal.unit, tailer.error)
                    else:
                        log.warning("source %s: %s matches no files", src.id, src.location)
                health.missing = tailer.missing
                health.error = None
                if lines:
                    health.lines_read += len(lines)
                    health.last_line_at = time.time()
                    builder.add(lines, now)
                if builder.due(now):
                    window = builder.take(now)
                    if window is not None:
                        if window.lines:
                            self._enqueue(window)
                        else:  # only ignored lines: no model call (WIN-1)
                            await self._checkpoint(window.source_id, window.ends)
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

    async def _model_worker(self, stop: asyncio.Event, lane: "_Lane") -> None:
        backoff = BACKOFF_START
        while not stop.is_set():
            if not lane.pending:
                lane.wake.clear()
                await lane.wake.wait()
                continue
            sid, window = lane.pending.popitem(last=False)
            src = self.sources[sid]
            started = time.time()
            open_incidents = await asyncio.to_thread(self.incidents.open_for_prompt, sid)
            result = await analyse(self.client, src, window, open_incidents)
            await asyncio.to_thread(self._record, src, window, result, started)

            if result.status == "model_error":
                # REL-2: keep the window (merged with anything newer), do
                # not save offsets, and wait before trying again.
                if self.model_down_since is None:
                    self.model_down_since = time.time()
                    log.error("model unavailable: %s", result.error)
                newer = lane.pending.pop(sid, None)
                lane.pending[sid] = window.merge(newer, src) if newer else window
                lane.pending.move_to_end(sid, last=False)
                await _sleep_or_stop(stop, backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue

            if self.model_down_since is not None:
                log.info("model back after %.0f s", time.time() - self.model_down_since)
                self.model_down_since = None
            backoff = BACKOFF_START
            if result.status == "invalid_output":
                log.warning("source %s: model output failed validation twice: %s", sid, result.error)
            self.health[sid].last_evaluation_at = time.time()
            outcomes = await asyncio.to_thread(
                process_findings, self.incidents, src, window, result, self.wall_clock()
            )
            if any(o.outbox_id for o in outcomes):
                self.outbox.wake()
            await self._checkpoint(window.source_id, window.ends)
            if self.on_result is not None:
                ret = self.on_result(src, window, result)
                if asyncio.iscoroutine(ret):
                    await ret

    def _record(self, src: SourceConfig, window: Window, r: AnalysisResult, started: float) -> None:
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
        )

    async def _checkpoint(self, source_id: str, ends: dict) -> None:
        await asyncio.to_thread(self.tailers[source_id].commit, self.db, ends)


def process_findings(
    store: IncidentStore, src: SourceConfig, window: Window, result: AnalysisResult, now: float
) -> list[Outcome]:
    """Record each validated finding on its incident; the store decides
    whether it is sent (INC-2). Shared with replay mode."""
    if result.status != "ok":
        return []
    evidence = window.evidence()
    outcomes = []
    for f in result.findings:
        cited = [(eid, evidence[eid].text) for eid in f.evidence_ids]
        files = [evidence[eid].path for eid in f.evidence_ids]
        o = store.record(src, f, cited, now, files)
        log.info("source %s: %s -> incident #%d %s%s", src.id, f.incident_key, o.incident_id, o.action,
                 f" (recurrence of #{o.recurrence_of})" if o.recurrence_of and o.action == "escalated" else "")
        outcomes.append(o)
    return outcomes


def make_tailer(src: SourceConfig, db: Database) -> SourceTailer | JournalTailer:
    if src.journal is not None:
        return JournalTailer(
            src.id, src.journal.unit, src.journal.scope, src.start_at, db.journal_cursor(src.id)
        )
    return SourceTailer(src.id, src.location, src.start_at, db.offsets_for(src.id))


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass
