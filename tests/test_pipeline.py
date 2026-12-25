import asyncio
import json
import sys
import time

import pytest

from log_monitor import pipeline
from log_monitor.config import Settings, SourceConfig
from log_monitor.db import Database
from log_monitor.model import ModelError, ModelReply
from log_monitor.pipeline import Monitor

NORMAL = json.dumps({"window_status": "normal", "findings": []})


def fast_clock():
    # 1 ms of real time is 1 s of monitor time, so 15 s intervals take 15 ms.
    return time.monotonic() * 1000


class ScriptedClient:
    """Answers normal; can be told to fail for the first N calls."""
    name = "fake:model"

    def __init__(self, fail_first=0):
        self.fail_first = fail_first
        self.calls = []  # (source line texts) per call

    async def complete(self, messages, schema, slot=None):
        body = messages[-1]["content"].split("<<<LOG\n")[1].split("\nLOG>>>")[0]
        self.calls.append([l.split(" ", 1)[1] for l in body.splitlines()])
        if self.fail_first:
            self.fail_first -= 1
            raise ModelError("connection refused")
        return ModelReply(text=NORMAL, model="fake", latency_ms=1)

    async def aclose(self):
        pass


def append(path, text):
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


async def run_until(monitor, cond, timeout=5.0):
    stop = asyncio.Event()
    task = asyncio.create_task(monitor.run(stop))
    deadline = time.monotonic() + timeout
    try:
        while not cond():
            if time.monotonic() > deadline:
                raise AssertionError("condition not reached")
            await asyncio.sleep(0.01)
    finally:
        stop.set()
        await task


def settings(tmp_path, *sources):
    return Settings(database=str(tmp_path / "s.sqlite3"), poll_seconds=0.005, sources=list(sources),
                    reports={"dir": str(tmp_path / "reports")})


def src(sid, location, **kw):
    return SourceConfig(id=sid, location=str(location), interval_seconds=15, start_at="beginning", **kw)


@pytest.fixture(autouse=True)
def fast_backoff(monkeypatch):
    monkeypatch.setattr(pipeline, "BACKOFF_START", 0.01)
    monkeypatch.setattr(pipeline, "BACKOFF_MAX", 0.02)


def test_many_sources_tailed_independently(tmp_path):
    (tmp_path / "logs").mkdir()
    append(tmp_path / "a.log", "a1\na2\n")
    append(tmp_path / "logs" / "x.log", "x1\n")
    append(tmp_path / "logs" / "y.log", "y1\n")
    s = settings(
        tmp_path,
        src("a", tmp_path / "a.log"),
        src("dir", tmp_path / "logs"),
        src("gone", tmp_path / "missing" / "*.log"),  # matches nothing: must not block others
    )
    db = Database(s.database)
    client = ScriptedClient()
    results = []
    m = Monitor(s, db, client, on_result=lambda src, w, r: results.append((src.id, r.status)), clock=fast_clock)
    asyncio.run(run_until(m, lambda: {r[0] for r in results} >= {"a", "dir"}))
    assert sorted(sum(client.calls, [])) == ["a1", "a2", "x1", "y1"]
    assert m.health["gone"].missing and not m.health["a"].missing
    assert {e["source_id"] for e in db.evaluations()} == {"a", "dir"}


def test_model_outage_keeps_lines_and_retries(tmp_path):
    append(tmp_path / "a.log", "one\ntwo\n")
    s = settings(tmp_path, src("a", tmp_path / "a.log"))
    db = Database(s.database)
    client = ScriptedClient(fail_first=2)
    ok = []
    m = Monitor(s, db, client, clock=fast_clock,
                on_result=lambda src, w, r: ok.append((r.status, m.health["a"].waiting_since)))
    asyncio.run(run_until(m, lambda: ok))
    assert ok == [("ok", None)]  # judged: nothing is waiting any more
    assert client.calls[-1] == ["one", "two"]  # the same lines, not lost
    statuses = [e["status"] for e in reversed(db.evaluations())]
    assert statuses == ["model_error", "model_error", "ok"]


def test_restart_resumes_without_rejudging(tmp_path):
    log = tmp_path / "a.log"
    append(log, "before 1\nbefore 2\n")
    s = settings(tmp_path, src("a", log))
    db = Database(s.database)
    client = ScriptedClient()
    asyncio.run(run_until(Monitor(s, db, client, clock=fast_clock), lambda: client.calls))
    assert client.calls == [["before 1", "before 2"]]

    append(log, "after restart\n")
    client2 = ScriptedClient()
    asyncio.run(run_until(Monitor(s, db, client2, clock=fast_clock), lambda: client2.calls))
    assert client2.calls == [["after restart"]]


def test_file_and_journal_sources_together(tmp_path, monkeypatch):
    from log_monitor import journal
    from tests.test_journal import FAKE, Journal, entry

    j = Journal(tmp_path)
    j.add(entry(1, "Started switchboard.service", ident="systemd", pid=1), entry(2, "listening"))
    monkeypatch.setattr(journal, "JOURNALCTL", (sys.executable, FAKE, str(j.path)))
    append(tmp_path / "a.log", "file line\n")
    s = settings(
        tmp_path,
        src("a", tmp_path / "a.log"),
        SourceConfig(id="sb", journal={"unit": "switchboard.service"}, interval_seconds=15, start_at="beginning"),
    )
    db = Database(s.database)
    client = ScriptedClient()
    m = Monitor(s, db, client, clock=fast_clock)
    asyncio.run(run_until(m, lambda: len(client.calls) >= 2))
    flat = sum(client.calls, [])
    assert "file line" in flat
    assert any(t.endswith("systemd[1]: Started switchboard.service") for t in flat)
    assert db.journal_cursor("sb") == entry(2, "")["__CURSOR"]


def test_failing_result_handler_does_not_stop_judging(tmp_path):
    """A handler bug once killed the slot's worker silently: every source on
    the slot stopped being judged until a restart."""
    append(tmp_path / "a.log", "a1\n")
    append(tmp_path / "b.log", "b1\n")
    s = settings(tmp_path, src("a", tmp_path / "a.log"), src("b", tmp_path / "b.log"))
    db = Database(s.database)
    seen = []

    def handler(src, w, r):
        seen.append(src.id)
        raise KeyError("relay:relay.service:1")

    m = Monitor(s, db, ScriptedClient(), on_result=handler, clock=fast_clock)
    asyncio.run(run_until(m, lambda: {"a", "b"} <= set(seen)))
    assert {e["source_id"] for e in db.evaluations()} == {"a", "b"}


def test_print_result_shows_lines_cited_from_earlier_turns(caplog):
    from log_monitor.analysis import AnalysisResult, Finding
    from log_monitor.cli import _print_result
    from log_monitor.window import Line, Window

    w = Window("a", [Line("a", "/l", ("/l", 1), 0, 3, "now")], ends={})
    old = Line("a", "/l", ("/l", 1), 100, 112, "earlier line")
    f = Finding(severity="low", category="noise", incident_key="k", observation="o",
                evidence_ids=["old", "missing"], matches_open_incident=False, suggested_action="escalate")
    r = AnalysisResult(status="ok", model="m", latency_ms=1, window_status="notable", findings=[f],
                       cited={"old": old})
    with caplog.at_level("INFO"):
        _print_result(SourceConfig(id="a", location="/l"), w, r)
    assert "earlier line" in caplog.text and "(not in this window)" in caplog.text


def test_source_with_only_ignored_lines_is_up_to_date(tmp_path):
    """Otherwise the watchdog reports a stall for a source whose lines are all
    routine (relay-bridge's successful httpx requests)."""
    append(tmp_path / "a.log", "GET /poll 200\nGET /poll 200\n")
    s = settings(tmp_path, src("a", tmp_path / "a.log", ignore_patterns=["200$"]))
    db = Database(s.database)
    client = ScriptedClient()
    m = Monitor(s, db, client, clock=fast_clock)
    asyncio.run(run_until(m, lambda: m.health["a"].last_evaluation_at is not None))
    assert client.calls == [] and m.health["a"].lines_read == 2
    assert m.health["a"].waiting_since is None


def test_config_changes_apply_live_without_losing_or_repeating_lines(tmp_path):
    """SRC-3: add, change, pause and archive sources while running."""
    append(tmp_path / "a.log", "a1\n")
    append(tmp_path / "b.log", "b1\n")
    s = settings(tmp_path, src("a", tmp_path / "a.log"))
    db = Database(s.database)
    client = ScriptedClient()
    seen = []
    m = Monitor(s, db, client, clock=fast_clock, on_result=lambda src, w, r: seen.append((src.id, [l.text for l in w.lines])))

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(m.run(stop))

        async def until(cond):
            deadline = time.monotonic() + 5
            while not cond():
                assert time.monotonic() < deadline, f"not reached; seen {seen}"
                await asyncio.sleep(0.01)
        try:
            await until(lambda: ("a", ["a1"]) in seen)
            # Add b, change a's instructions.
            new = settings(tmp_path, src("a", tmp_path / "a.log", instructions="new rules"), src("b", tmp_path / "b.log"))
            done = await m.apply_settings(new)
            assert done == {"started": ["b"], "stopped": [], "restarted": ["a"]}
            assert m.sources["a"].instructions == "new rules" and s.sources[0].instructions == "new rules"
            append(tmp_path / "a.log", "a2\n")
            await until(lambda: ("b", ["b1"]) in seen and ("a", ["a2"]) in seen)
            # Archive a: it stops, and is resumed from where it stopped when it comes back.
            new = settings(tmp_path, src("b", tmp_path / "b.log"))
            new.archived_sources.append(src("a", tmp_path / "a.log", archived_at="2026-12-25T18:00"))
            assert (await m.apply_settings(new))["stopped"] == ["a"]
            assert "a" not in m.sources and "a" not in m.health
            append(tmp_path / "a.log", "a3 while archived\n")
            await asyncio.sleep(0.1)
            assert all("a3 while archived" not in lines for _, lines in seen)
            assert await m.apply_settings(settings(tmp_path, src("a", tmp_path / "a.log"), src("b", tmp_path / "b.log"))) \
                == {"started": ["a"], "stopped": [], "restarted": []}
            await until(lambda: ("a", ["a3 while archived"]) in seen)
            # Something outside the sources changed: flagged for a restart, not applied.
            new = settings(tmp_path, src("a", tmp_path / "a.log"), src("b", tmp_path / "b.log"))
            new.max_escalations_per_hour = 99
            await m.apply_settings(new)
            assert m.restart_needed == ["max_escalations_per_hour"]
        finally:
            stop.set()
            await task

    asyncio.run(scenario())
    a_lines = [l for sid, lines in seen if sid == "a" for l in lines]
    assert a_lines == ["a1", "a2", "a3 while archived"]  # nothing lost, nothing judged twice


def test_config_file_is_watched_and_a_bad_edit_is_ignored(tmp_path, caplog):
    append(tmp_path / "a.log", "a1\n")
    append(tmp_path / "b.log", "b1\n")
    cfg = tmp_path / "config.yaml"
    base = f"database: {tmp_path / 's.sqlite3'}\npoll_seconds: 0.005\nreports: {{dir: {tmp_path / 'r'}}}\nsources:\n"
    entry = "  - {{id: {0}, location: {1}, interval_seconds: 15, start_at: beginning}}\n"
    cfg.write_text(base + entry.format("a", tmp_path / "a.log"))
    from log_monitor.config import load_settings
    s = load_settings(cfg)
    m = Monitor(s, Database(s.database), ScriptedClient(), clock=fast_clock, config_path=cfg)
    m_seen = []
    m.on_result = lambda src, w, r: m_seen.append(src.id)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(m.run(stop))
        watch = asyncio.create_task(m._watch_config(stop, every=0.02))
        try:
            await asyncio.sleep(0.05)
            cfg.write_text("sources: [not valid")
            import os
            os.utime(cfg, (time.time() + 5, time.time() + 5))
            await asyncio.sleep(0.1)
            assert set(m.sources) == {"a"}
            cfg.write_text(base + entry.format("a", tmp_path / "a.log") + entry.format("b", tmp_path / "b.log"))
            os.utime(cfg, (time.time() + 10, time.time() + 10))
            deadline = time.monotonic() + 5
            while "b" not in m_seen:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
        finally:
            stop.set()
            await asyncio.gather(task, watch)

    asyncio.run(scenario())
    assert "not valid" in caplog.text
