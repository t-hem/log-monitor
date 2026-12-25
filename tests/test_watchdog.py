import json
import sqlite3
from datetime import datetime

from log_monitor import watchdog
from log_monitor.db import Database

NOW = datetime(2026, 12, 25, 12, 0).timestamp()


def db_with(tmp_path, heartbeat_age=10, state=None):
    Database(tmp_path / "m.sqlite3").close()
    c = sqlite3.connect(tmp_path / "m.sqlite3")
    c.row_factory = sqlite3.Row
    st = state or {"started_at": NOW - 7200, "model_down_since": None,
                   "sources": {"relay": {"missing": False, "last_line_at": NOW - 5, "last_evaluation_at": NOW - 40}}}
    c.execute("INSERT INTO monitor_state VALUES ('heartbeat', ?, ?)", (json.dumps(st), NOW - heartbeat_age))
    c.execute("INSERT INTO daily_reports (app, day, path, written_at, summary, posted_at) VALUES"
              " ('Relay', '2026-12-24', '/r', ?, 's', ?)", (NOW - 3600 * 11, NOW - 3600 * 11))
    c.commit()
    return c


def test_healthy_monitor_has_no_problems(tmp_path):
    assert watchdog.check(db_with(tmp_path), NOW, "active", 0, 0, "00:10") == {}


def test_down_service_and_restart_loop(tmp_path):
    p = watchdog.check(db_with(tmp_path), NOW, "failed", 9, 2, "00:10")
    assert set(p) == {"service", "restart_loop"}


def test_stale_heartbeat_and_stalled_source(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert "heartbeat" in watchdog.check(db_with(tmp_path / "a", heartbeat_age=600), NOW, "active", 0, 0, "00:10")
    st = {"started_at": NOW - 7200, "sources": {"relay": {"last_line_at": NOW - 5, "last_evaluation_at": NOW - 3600}}}
    assert "stalled:relay" in watchdog.check(db_with(tmp_path / "b", state=st), NOW, "active", 0, 0, "00:10")


def test_stall_counts_from_when_lines_started_waiting(tmp_path):
    for d in "abc":
        (tmp_path / d).mkdir()
    def stalled(d, waiting):
        st = {"started_at": NOW - 7200, "sources": {"relay": {
            "last_line_at": NOW - 5, "last_evaluation_at": NOW - 5 * 3600, "waiting_since": waiting}}}
        return "stalled:relay" in watchdog.check(db_with(tmp_path / d, state=st), NOW, "active", 0, 0, "00:10")
    # A quiet source whose first line in hours arrived seconds ago is not stuck.
    assert not stalled("a", NOW - 5)
    assert not stalled("b", None)
    assert stalled("c", NOW - 3600)


def test_stuck_outbox_and_missing_reports(tmp_path):
    c = db_with(tmp_path)
    c.execute("INSERT INTO outbox (incident_id, kind, payload, created_at, next_attempt_at) VALUES (1, 'escalation', '{}', ?, ?)",
              (NOW - 7200, NOW))
    c.execute("DELETE FROM daily_reports")
    c.commit()
    # The monitor did not run on Dec 24: no reports are due.
    assert "reports" not in watchdog.check(c, NOW, "active", 0, 0, "00:10")
    ran = int(datetime(2026, 12, 24, 15, 0).timestamp() // 60)
    c.execute("INSERT INTO coverage_minutes (source_id, minute, missing) VALUES ('relay', ?, 0)", (ran,))
    c.commit()
    p = watchdog.check(c, NOW, "active", 0, 0, "00:10")
    assert "outbox" in p and "reports" in p


def test_alerts_repeat_only_after_a_while_and_recover():
    a, r, st = watchdog.decide({"service": "down"}, {}, NOW)
    assert a == ["service"] and r == []
    a, r, st = watchdog.decide({"service": "down"}, {"alerts": st}, NOW + 600)
    assert a == [] and st == {"service": NOW}
    a, r, st = watchdog.decide({}, {"alerts": st}, NOW + 900)
    assert r == ["service"] and st == {}


def test_unreachable_host_alerts_after_its_limit_once_per_outage(tmp_path):
    def src(since, limit, host="tom-laptop-linux"):
        return {"missing": True, "unreachable": True, "host": host, "missing_since": since,
                "unavailable_alert_minutes": limit, "last_line_at": NOW - 9000}
    st = {"started_at": NOW - 90000, "sources": {
        "relay-bridge-laptop": src(NOW - 3 * 3600, 120), "muse-glimmer": src(NOW - 3 * 3600 + 60, 120),
        "relay-bridge-llm": src(NOW - 600, 15, "tom-llm-machine"),  # not long enough yet
        "local": {"missing": True, "missing_since": NOW - 90000},  # local unreadable: daily report only
    }}
    p = watchdog.check(db_with(tmp_path, state=st), NOW, "active", 0, 0, "00:10")
    assert set(p) == {"unreachable:tom-laptop-linux"}
    assert "muse-glimmer, relay-bridge-laptop" in p["unreachable:tom-laptop-linux"]
    a, r, alerts = watchdog.decide(p, {}, NOW)
    assert a == ["unreachable:tom-laptop-linux"]
    a, r, alerts = watchdog.decide(p, {"alerts": alerts}, NOW + 7 * 3600)
    assert a == [] and r == []  # no reminder while still down
    a, r, alerts = watchdog.decide({}, {"alerts": alerts}, NOW + 8 * 3600)
    assert r == ["unreachable:tom-laptop-linux"]
