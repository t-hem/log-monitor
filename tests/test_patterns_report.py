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


def test_report_leads_with_what_needs_attention_and_counts_the_rest(tmp_path):
    from log_monitor.analysis import Finding
    from log_monitor.incidents import IncidentStore

    db = Database(tmp_path / "m.sqlite3")
    s = settings(tmp_path)
    store = IncidentStore(db, s)
    shop = next(x for x in s.sources if x.id == "shop-api")
    day_ts = datetime(2026, 12, 24, 12, 0).timestamp()

    def f(key, sev):
        return Finding(incident_key=key, severity=sev, category="error", observation=f"{key} seen",
                       evidence_ids=["e:1"], matches_open_incident=False, suggested_action="escalate")
    store.record(shop, f("voice_drop", "high"), [("e:1", "x")], day_ts - 3 * 86400)
    store.record(shop, f("tts_slow", "medium"), [("e:1", "x")], day_ts)
    for i in range(3):
        store.record(shop, f(f"small_{i}", "low"), [("e:1", "x")], day_ts)
    muted = store.record(shop, f("harmless", "medium"), [("e:1", "x")], day_ts).incident_id
    store.mute(muted, day_ts + 1, "fine", "alice")
    db.count_finding("shop-api", "2026-12-24", "spoken_pick_contradiction", day_ts, "decision d-4 vs speech")
    db.count_finding("shop-api", "2026-12-24", "spoken_pick_contradiction", day_ts + 9, "decision d-9 vs speech")

    reports = DailyReports(s, db, LogNotifier(), PatternStats(db, lambda: day_ts), host="h")
    text, post = reports.build("Shop", [shop], ["alice"], "2026-12-24", day_ts + 86400)
    lines = post.splitlines()
    assert lines[0].startswith("- 2 need attention: inc_0001 voice_drop (high, 4 d, alice, dave); inc_0002 tts_slow (medium,")
    assert "@" not in lines[0]  # names only: a post's @mentions would wake them
    assert "3 low still open, 1 muted as harmless, 2 counted, not reported" in post
    assert text.index("## Need attention") < text.index("## Incidents") < text.index("## Incident details")
    assert "- shop-api: spoken_pick_contradiction x2" in text and "d-9" in text
    assert "small_0" not in text.split("## Incident details")[0]  # low ones only in the details


def test_flags_need_a_real_change_not_just_a_ratio(tmp_path):
    # "132 lines, 132x its median of 1" or a few extra seconds of model time
    # is a ratio on a tiny base, not something to look at.
    db = Database(tmp_path / "m.sqlite3")
    with db.tx() as c:
        for d in range(20, 27):
            for metric, value in (("lines", 1), ("latency_p95_ms", 2_000)):
                c.execute("INSERT INTO daily_metrics (scope, day, metric, value) VALUES (?, ?, ?, ?)",
                          ("src", f"2026-12-{d}", metric, value))
            c.execute("INSERT INTO daily_metrics (scope, day, metric, value) VALUES (?, ?, ?, ?)",
                      ("big", f"2026-12-{d}", "lines", 1_000))
    reports = DailyReports(settings(tmp_path), db, LogNotifier(), PatternStats(db, lambda: 0), host="h")
    assert reports._flags("src", "App / src", "2026-12-27", {"lines": 132, "latency_p95_ms": 22_000}) == []
    flags = reports._flags("big", "App / big", "2026-12-27", {"lines": 3_000})
    assert flags == ["App / big: lines 3,000, 3.0x its 7-day median (1,000)"]
    assert reports._flags("big", "App / big", "2026-12-27", {"lines": 400})[0].endswith("down from a 7-day median of 1,000")


def test_flags_are_not_repeated_by_a_level_made_of_one_part(tmp_path):
    # The whole monitor with one app, or an app with one source, would list
    # the same flags again under another label.
    db = Database(tmp_path / "m.sqlite3")
    s = settings(tmp_path)
    reports = DailyReports(s, db, LogNotifier(), PatternStats(db, lambda: 0), host="h")
    scopes = []
    reports._flags = lambda scope, *a, **kw: scopes.append(scope) or []
    now = datetime(2026, 12, 25, 0, 15).timestamp()
    reports.build_monitor(s.sources, [], "2026-12-24", now)
    assert scopes == ["monitor", "app:Shop", "relay", "shop-api", "shop-events", "gpu"]
    scopes.clear()
    reports.build_monitor([x for x in s.sources if x.app == "Shop"], [], "2026-12-24", now)
    assert scopes == ["app:Shop", "shop-api", "shop-events"]
    scopes.clear()
    reports.build_monitor(s.sources[:1], [], "2026-12-24", now)
    assert scopes == ["relay"]
