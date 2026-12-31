import asyncio
from datetime import datetime

from log_monitor.config import Settings
from log_monitor.db import Database
from log_monitor.escalate import LogNotifier
from log_monitor.patterns import PatternStats, pattern_of
from log_monitor.report import DailyReports


def test_pattern_masks_variable_parts_but_not_words():
    a = pattern_of('INFO:     127.0.0.1:51234 - "POST /v1/sessions/heartbeat HTTP/1.1" 200 OK')
    b = pattern_of('INFO:     127.0.0.1:60001 - "POST /v1/sessions/heartbeat HTTP/1.1" 200 OK')
    c = pattern_of('INFO:     127.0.0.1:60001 - "POST /v1/sessions/inbox HTTP/1.1" 200 OK')
    assert a == b != c
    assert pattern_of("utterance_id=ec2f96d4-774a-4cab-af60-acef5c8a141f done") == "utterance_id=<uuid> done"


def settings(tmp_path):
    return Settings.model_validate({
        "reports": {"dir": str(tmp_path / "reports"), "noise_min_count": 50, "monitor_leads": ["monitor-lead"]},
        "sources": [
            {"id": "relay", "journal": {"unit": "relay.service"}, "app": "Relay",
             "escalation": {"mentions": ["Carol"]}},
            {"id": "shop-api", "location": "/x/runtime.log", "app": "Shop",
             "escalation": {"mentions": ["alice", "dave"]}},
            {"id": "shop-events", "location": "/x/events.log", "app": "Shop",
             "escalation": {"mentions": ["alice"]}},
            # Added after the reported day: no report for its app.
            {"id": "gpu", "journal": {"unit": "gpu.service"}, "app": "GPU", "host": "llm"},
        ],
    })


def test_daily_report_files_and_posts(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    day_ts = datetime(2026, 12, 24, 12, 0).timestamp()
    stats = PatternStats(db, lambda: day_ts)
    noisy = [f'INFO: 10.0.0.1:{5000 + i} - "POST /v1/heartbeat HTTP/1.1" 200 OK' for i in range(900)]
    stats.add("relay", noisy + ["ERROR something broke"] * 3, day_ts)
    stats.add("shop-api", ["tts done in 1.2s"] * 20, day_ts)
    stats.cover("relay", day_ts, False)
    stats.cover("shop-api", day_ts, False)
    stats.flush(day_ts)
    s = settings(tmp_path)
    notifier = LogNotifier()
    reports = DailyReports(s, db, notifier, stats, host="monitor-host")
    after_midnight = datetime(2026, 12, 25, 0, 15).timestamp()
    paths = asyncio.run(reports.tick(after_midnight))
    assert sorted(p.name for p in paths) == ["log-monitor-2026-12-24.md", "relay-2026-12-24.md", "shop-2026-12-24.md"]
    relay = (tmp_path / "reports/relay/relay-2026-12-24.md").read_text()
    for section in ("## Overview", "## Incidents", "## Errors and warnings", "## Log hygiene", "## Trends",
                    "## Observations", "## Coverage", "## Recommendations"):
        assert section in relay
    assert "likely noise" in relay and "/v1/heartbeat" in relay and "| relay | 903 |" in relay
    shop = (tmp_path / "reports/shop/shop-2026-12-24.md").read_text()
    assert "### shop-api" in shop and "shop-events: no lines that day" in shop
    mon = (tmp_path / "reports/log-monitor/log-monitor-2026-12-24.md").read_text()
    for section in ("## Flags", "## Global", "## Applications", "## Sources", "Δ vs. 7-day median",
                    "forward it to that app's lead"):
        assert section in mon
    posts = {p["incident_id"]: (p["target"], body) for p, body, _ in notifier.sent}
    target, body = posts["report:Relay:2026-12-24"]
    lines = body.splitlines()
    assert target == "#daily-log-report"
    assert lines[0] == "@Carol — Relay daily log report — Dec 24, 2026"
    assert "- 903 lines read" in lines and lines[-2] == "Full report on monitor-host:"
    assert lines[-1].endswith("relay-2026-12-24.md`")
    assert posts["report:Log Monitor:2026-12-24"][1].startswith("@monitor-lead — Log Monitor daily report")
    # Once written and posted, nothing happens again that day.
    assert asyncio.run(reports.tick(after_midnight + 3600)) == [] and len(notifier.sent) == 3


def test_trends_compare_with_earlier_days(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    reports = DailyReports(settings(tmp_path), db, LogNotifier())
    for i, v in enumerate([100, 200, 300]):
        reports._store("relay", f"2026-12-2{i}", {"lines": v})
    h = reports.history("relay", "lines", "2026-12-23")
    assert h["yesterday"] == 300 and h["median7"] == 200 and h["mean_all"] == 200 and h["n"] == 3
    rows = reports._trend_rows("relay", "2026-12-23", {"lines": 400}, [("lines", "Lines")], full=True)
    assert rows[-1] == "| Lines | 400 | 300 | 200 | 200 | 200 | 200 | +100% |"


def test_report_waits_for_its_time(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    reports = DailyReports(settings(tmp_path), db, LogNotifier())
    assert reports.due_day(datetime(2026, 12, 25, 0, 5).timestamp()) is None
    assert reports.due_day(datetime(2026, 12, 25, 0, 10).timestamp()) == "2026-12-24"


def test_no_report_for_a_day_the_monitor_did_not_run(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    reports = DailyReports(settings(tmp_path), db, LogNotifier())
    assert asyncio.run(reports.tick(datetime(2026, 12, 25, 0, 15).timestamp())) == []
