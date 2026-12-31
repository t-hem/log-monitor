"""Relay features adopted at d16b8be: application contacts, acknowledgement
statuses, file attachments (log snapshots and report files)."""

import asyncio
from datetime import datetime

from log_monitor.analysis import Finding
from log_monitor.config import Settings, SourceConfig
from log_monitor.db import Database
from log_monitor.escalate import Outbox
from log_monitor.incidents import IncidentStore
from log_monitor.patterns import PatternStats
from log_monitor.relay import Contacts, RelayNotifier
from log_monitor.report import DailyReports
from log_monitor.snapshot import redact
from log_monitor.wakes import UpdatePolicy, take_turn
from tests.test_incidents import EV, Clock, T, finding
from tests.test_relay import FakeRelay, ScriptedLLM, ToolResult, Wake, msg, run

SELF = "agt_00000003"


def contact(username=None, state=None):
    return ToolResult("contact", data={"state": state or ("set" if username else "not_set"),
                                       "username": username, "participant_id": "agt_c" if username else None})


class UploadingRelay(FakeRelay):
    identity = {"id": SELF, "username": "monitor-bot"}

    def __init__(self, results, upload_error=None):
        super().__init__(results)
        self.uploads = []
        self.upload_error = upload_error

    async def upload(self, path, name=None):
        if self.upload_error:
            raise self.upload_error
        self.uploads.append(path)
        return {"file_id": f"file_{len(self.uploads)}"}


def shop_source():
    return SourceConfig(id="shop", location="/l", app="Shop",
                        escalation={"target": "#general", "mentions": ["alice", "dave", "shop-api"]})


def store_for(tmp_path, **notifier):
    db = Database(tmp_path / "s.sqlite3")
    settings = Settings.model_validate({"database": str(tmp_path / "s.sqlite3"), "notifier": notifier})
    return db, IncidentStore(db, settings)


# -- whom to tag -------------------------------------------------------------------


def test_contact_is_tagged_and_cached_else_configured_agents(tmp_path):
    db, store = store_for(tmp_path)
    store.record(shop_source(), finding(key="a"), EV, T)
    store.record(shop_source(), finding(key="b"), EV, T)
    relay = UploadingRelay([contact("shop-architect"), ToolResult("Message ID: 1"), ToolResult("Message ID: 2")])
    box = Outbox(db, RelayNotifier(relay, "", "monitor-bot", Contacts(relay)), Clock())
    assert run(box.flush()) == 2
    names = [c[0] for c in relay.calls]
    assert names == ["get_application_contact", "post_to_channel", "post_to_channel"]  # looked up once
    assert relay.calls[0][1] == {"application": "Shop"}
    body = relay.calls[1][1]["message"]
    assert body.startswith("@shop-architect [log-monitor]") and "Shop's contact in Relay" in body
    sent = db.query("SELECT payload FROM outbox WHERE id = 1")[0]["payload"]
    assert '"tagged_as": "contact"' in sent and '"shop-architect"' in sent

    # No contact: the configured agents, as before.
    db2, store2 = store_for(tmp_path / "b")
    store2.record(shop_source(), finding(), EV, T)
    relay2 = UploadingRelay([contact(None), ToolResult("Message ID: 3")])
    run(Outbox(db2, RelayNotifier(relay2, "", "monitor-bot", Contacts(relay2)), Clock()).flush())
    assert relay2.calls[1][1]["message"].startswith("@alice @dave @shop-api [log-monitor]")


def test_app_names_map_to_relay_names_and_relay_trouble_falls_back(tmp_path):
    relay = UploadingRelay([ToolResult("Relay can't be reached right now.", failure="unreachable")])
    c = Contacts(relay, {"GPU-Box": "GPU-Box Admin"})
    assert run(c.mentions("GPU-Box", ["@llm-box"])) == (["llm-box"], "configured")
    assert relay.calls[0][1] == {"application": "GPU-Box Admin"}
    relay = UploadingRelay([contact("ghost", state="unavailable")])
    assert run(Contacts(relay).lookup("X")) is None


def test_model_names_responsible_agent_only_from_the_sources_list(tmp_path):
    db, store = store_for(tmp_path)
    f = finding(key="a").model_copy(update={"responsible_agent": "@Dave"})
    store.record(shop_source(), f, EV, T)
    made_up = finding(key="b").model_copy(update={"responsible_agent": "someone-else"})
    store.record(shop_source(), made_up, EV, T)
    relay = UploadingRelay([ToolResult("Message ID: 1"), contact(None), ToolResult("Message ID: 2")])
    run(Outbox(db, RelayNotifier(relay, "", "monitor-bot", Contacts(relay)), Clock()).flush())
    first = relay.calls[0][1]["message"]
    assert first.startswith("@dave [log-monitor]") and "your part of Shop" in first
    assert relay.calls[2][1]["message"].startswith("@alice @dave @shop-api")
    # One configured agent: there is nothing to choose, so it is not "responsible".
    one = SourceConfig(id="sb", location="/s", escalation={"mentions": ["erin"]})
    assert store.record(one, f.model_copy(update={"incident_key": "c"}), EV, T).action == "escalated"
    assert '"responsible": null' in db.query("SELECT payload FROM outbox ORDER BY id DESC LIMIT 1")[0]["payload"]


def test_finding_without_responsible_agent_still_parses():
    f = Finding(incident_key="x", severity="low", category="error", observation="o", evidence_ids=["a"],
                matches_open_incident=False, suggested_action="watch")
    assert f.responsible_agent == ""


# -- snapshots ---------------------------------------------------------------------


def test_snapshot_is_redacted_attached_and_sent_without_it_when_refused(tmp_path):
    db, store = store_for(tmp_path)
    lines = ["GET /x?api_key=abc123secret 200", "Authorization: Bearer abcdefghijklmnop1234",
             "connect postgres://app:hunter2@db/x", "plain line", "TOKEN=xyz"]
    store.record(shop_source(), finding(), EV, T, snapshot_lines=lines)
    snaps = list((tmp_path / "snapshots").glob("inc_0001-shop-*.log"))
    assert len(snaps) == 1
    text = snaps[0].read_text()
    for secret in ("abc123secret", "abcdefghijklmnop1234", "hunter2", "xyz"):
        assert secret not in text
    assert "plain line" in text and "[redacted]" in text

    relay = UploadingRelay([contact(None), ToolResult("Message ID: 5")])
    run(Outbox(db, RelayNotifier(relay, "", "monitor-bot", Contacts(relay)), Clock()).flush())
    args = relay.calls[1][1]
    assert args["files"] == ["file_1"] and "Attached: the lines the model judged" in args["message"]
    assert db.query("SELECT delivery_detail FROM outbox")[0]["delivery_detail"].startswith("1 file(s) attached")

    # Storage full: the message still goes, without the file.
    db2, store2 = store_for(tmp_path / "b")
    store2.record(shop_source(), finding(), EV, T, snapshot_lines=["x"])
    relay2 = UploadingRelay([contact(None), ToolResult("Message ID: 6")], upload_error=RuntimeError("storage is full"))
    assert run(Outbox(db2, RelayNotifier(relay2, "", "monitor-bot", Contacts(relay2)), Clock()).flush()) == 1
    assert "files" not in relay2.calls[1][1] and "Attached" not in relay2.calls[1][1]["message"]
    assert "not attached: storage is full" in db2.query("SELECT delivery_detail FROM outbox")[0]["delivery_detail"]


def test_snapshots_can_be_turned_off(tmp_path):
    _db, store = store_for(tmp_path, attach_snapshots=False)
    store.record(shop_source(), finding(), EV, T, snapshot_lines=["x"])
    assert not (tmp_path / "snapshots").exists()


def test_redact_leaves_ordinary_lines_alone():
    line = "2026-12-25 INFO tts: generated 1840 ms audio for utterance 42"
    assert redact(line) == line
    assert "[redacted]" in redact("password: hunter2")
    assert "sk-" not in redact("key sk-abcdefghijklmnopqrstuvwx used")


# -- acknowledgement statuses ------------------------------------------------------


def own(mid, acks):
    return {**msg(mid, sender=SELF, username="monitor-bot"), "acknowledgements": acks}


def ack(status, who="alice", pid="agt_00000002", at=1.0):
    return {"participant_id": pid, "username": who, "status": status, "at": at}


def test_statuses_on_our_escalation_update_the_incident_once(tmp_path):
    db, store = store_for(tmp_path)
    store.record(shop_source(), finding(), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = '301'")
    llm = ScriptedLLM([])  # no model turn and no receipt for our own message
    relay = UploadingRelay([])
    out = run(take_turn(relay, llm, store, Wake("w", [own(301, [ack("investigating")])]), 1, clock=lambda: T + 5))
    assert "set status investigating" in out and store.get(1)["state"] == "acknowledged"
    assert relay.calls == []
    # The same wake again (restart) changes nothing; a later status does.
    run(take_turn(relay, llm, store, Wake("w", [own(301, [ack("investigating")])]), 1, clock=lambda: T + 6))
    assert len([e for e in store.get(1)["events"] if e["kind"] == "acknowledged"]) == 1
    run(take_turn(relay, llm, store, Wake("w", [own(301, [ack("resolved", at=2.0)])]), 1, clock=lambda: T + 7))
    inc = store.get(1)
    assert inc["state"] == "resolved" and inc["resolved_by"] == "alice"
    # Changed back by the same agent: reopened.
    run(take_turn(relay, llm, store, Wake("w", [own(301, [ack("in_progress", at=3.0)])]), 1, clock=lambda: T + 8))
    assert store.get(1)["state"] == "acknowledged"


def test_false_positive_mutes_and_policy_applies(tmp_path):
    db, store = store_for(tmp_path)
    store.record(shop_source(), finding(key="a"), EV, T)
    store.record(shop_source(), finding(key="b"), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = CAST(id + 300 AS TEXT)")
    wake = Wake("w", [own(301, [ack("false_positive")]), own(302, [ack("expected", who="x", pid="agt_x")])])
    policy = UpdatePolicy(frozenset({"agt_00000002"}))
    run(take_turn(UploadingRelay([]), ScriptedLLM([]), store, wake, 1, policy, clock=lambda: T + 5))
    assert store.get(1)["state"] == "muted"
    assert store.get(2)["state"] == "escalated"
    assert "may not mute" in store.get(2)["events"][-1]["detail"]


def test_plain_reply_receipt_carries_resolved_status(tmp_path):
    db, store = store_for(tmp_path)
    store.record(shop_source(), finding(), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = '301'")
    text = "[152 · 17:10 · @alice]\n> resolved: restarted tts\n"
    relay = UploadingRelay([ToolResult("ok")])
    run(take_turn(relay, ScriptedLLM([]), store, Wake(text, [msg(152, reply_to=301)]), 1, clock=lambda: T + 5))
    assert relay.calls == [("ack_message", {"message_id": 152, "status": "resolved"})]


# -- daily reports -----------------------------------------------------------------


def test_report_tags_contact_and_attaches_the_file(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    day_ts = datetime(2026, 12, 24, 12, 0).timestamp()
    stats = PatternStats(db, lambda: day_ts)
    stats.add("shop", ["tts done"] * 5, day_ts)
    stats.cover("shop", day_ts, False)
    stats.flush(day_ts)
    s = Settings.model_validate({"reports": {"dir": str(tmp_path / "r"), "monitor_leads": ["monitor-lead"]},
                                 "sources": [shop_source().model_dump()]})
    relay = UploadingRelay([contact("shop-architect"), contact(None),
                            ToolResult("Message ID: 1"), ToolResult("Message ID: 2")])
    reports = DailyReports(s, db, RelayNotifier(relay, "", "monitor-bot", Contacts(relay)), stats, host="h")
    asyncio.run(reports.tick(datetime(2026, 12, 25, 0, 15).timestamp()))
    posts = [a for n, a in relay.calls if n == "post_to_channel"]
    shop = next(a for a in posts if "Shop daily" in a["message"])
    assert shop["message"].startswith("@shop-architect — Shop daily log report")
    assert shop["files"] and "reply_to" not in shop and "The full report is attached." in shop["message"]
    mon = next(a for a in posts if "Log Monitor daily" in a["message"])
    assert mon["message"].startswith("@monitor-lead — ")  # no contact for Log Monitor: monitor_leads
    assert all(u.endswith(".md") for u in relay.uploads)


# -- redaction of everything sent ----------------------------------------------------

HOOK = "https://discord.com/api/webhooks/123456789012345678/AbCdEf-ghIJ_klmn0123456789"
BARE = "Max retries exceeded with url: /api/webhooks/123456789012345678/AbCdEf-ghIJ_klmn0123456789 (Caused by"


def test_webhook_urls_are_redacted():
    for line in (HOOK, BARE, "post to https://hooks.slack.com/services/T000/B000/XXXXsecretXXXX failed"):
        out = redact(line)
        assert "AbCdEf-ghIJ_klmn0123456789" not in out and "XXXXsecretXXXX" not in out and "[redacted]" in out
    assert "/api/webhooks/123456789012345678/[redacted]" in redact(BARE)


def test_message_evidence_summary_and_incident_show_are_redacted(tmp_path):
    from log_monitor.escalate import render_body
    from log_monitor.wakes import run_local_tool

    db, store = store_for(tmp_path)
    store.record(shop_source(), finding(obs=f"discord post failed: {BARE}"), [("shop:l:1", BARE)], T)
    import json as _json
    payload = _json.loads(db.query("SELECT payload FROM outbox")[0]["payload"])
    body = render_body(payload)
    assert "AbCdEf-ghIJ_klmn0123456789" not in body and body.count("[redacted]") >= 3
    shown = run(run_local_tool(store, "incident_show", {"incident_id": "inc_0001"}, T))
    listed = run(run_local_tool(store, "incident_list", {}, T))
    assert "AbCdEf-ghIJ_klmn0123456789" not in shown + listed


def test_report_samples_are_redacted(tmp_path):
    db = Database(tmp_path / "m.sqlite3")
    day_ts = datetime(2026, 12, 24, 12, 0).timestamp()
    stats = PatternStats(db, lambda: day_ts)
    stats.add("shop", [f"ERROR {BARE}"] * 3 + ["ok"] * 5, day_ts)
    stats.cover("shop", day_ts, False)
    stats.flush(day_ts)
    s = Settings.model_validate({"reports": {"dir": str(tmp_path / "r")}, "sources": [shop_source().model_dump()]})
    from log_monitor.escalate import LogNotifier
    paths = asyncio.run(DailyReports(s, db, LogNotifier(), stats).tick(datetime(2026, 12, 25, 0, 15).timestamp()))
    text = "".join(p.read_text() for p in paths)
    assert "api/webhooks" in text and "AbCdEf-ghIJ_klmn0123456789" not in text


def test_fixed_but_not_live_is_left_to_the_model():
    from log_monitor.incidents import parse_reply
    held = [
        "@monitor-bot Fixed in 66dae501, so please hold the incident open until the next attempt.",
        "fixed in bd7206e1 but it needs a runtime restart",
        "resolved: pushed, not yet live",
        "Fixed; keep it open until the service restart",
    ]
    for text in held:
        assert parse_reply(text)[0] == "note", text
    assert parse_reply("@monitor-bot resolved: restarted after the fix, errors gone") == (
        "resolve", "restarted after the fix, errors gone")
    assert parse_reply("fixed: the runtime was restarted at 22:30")[0] == "resolve"


def test_error_levels_journal_words_and_error_patterns():
    from log_monitor.patterns import compile_errors, level_of
    # Speech about critical hits is not an error; journald's priority is.
    assert level_of("2026-12-26 21:00:01,000 INFO runtime [llm output]: what a crit! Nice crit") == "other"
    assert level_of("2026-12-20T10:01:02.123 err relay[12]: database is locked") == "error"
    assert level_of("2026-12-20T10:01:02.123 crit relay[12]: out of memory") == "error"
    assert level_of("ERROR something broke") == "error"
    line = "2026-12-26 21:24:00,000 INFO runtime [processor error] TimeoutError: no reply"
    assert level_of(line) == "other"
    assert level_of(line, compile_errors([r"\[processor error\]"])) == "error"


def test_error_patterns_must_be_valid_regexes():
    import pytest
    from log_monitor.config import SourceConfig
    with pytest.raises(ValueError, match="invalid regex"):
        SourceConfig(id="x", location="/tmp/x.log", error_patterns=["[unclosed"])


def test_muted_incidents_reach_the_model_with_their_reason(tmp_path):
    from log_monitor.stream import _incident_line
    db, store = store_for(tmp_path)
    o = store.record(shop_source(), finding(key="flamethrower_loop"), EV, T)
    store.mute(o.incident_id, T + 1, "ordinary fight: finishing a 7% foe", by="Dave")
    [inc] = store.open_for_prompt(shop_source().id)
    assert inc.state == "muted" and inc.mute_reason == "Dave: ordinary fight: finishing a 7% foe"
    assert "Muted as harmless: Dave: ordinary fight" in _incident_line(inc)


def test_drop_findings_rules_drop_in_code_with_an_unless(tmp_path):
    import pytest
    from pydantic import ValidationError

    from log_monitor.analysis import AnalysisResult
    from log_monitor.pipeline import process_findings
    from log_monitor.tail import Line
    from log_monitor.window import Window

    db, store = store_for(tmp_path)
    src = SourceConfig(id="tts", location="/l/tts.log", drop_findings=[
        {"key": "_mismatch$", "unless": r"\bdecision d-\d+ (?:records|was recorded)\b"}])
    line = Line(source_id="tts", path="/l/tts.log", key=(1, 1), offset=10, end=31, text="generated 0 ms audio")
    window = Window(source_id="tts", lines=[line], ends={})
    fact = finding(key="hydro_pump_pp_mismatch", obs="Narration says five PP left, but Hydro Pump has 5 PP in Gen 3")
    real = finding(key="potion_pick_mismatch", obs="Decision d-0034 records item:13:0, while she says she will run")
    other = finding(key="tts_empty_audio")
    result = AnalysisResult(status="ok", model="m", latency_ms=1, findings=[fact, real, other])
    outcomes = process_findings(store, src, window, result, T)
    keys = {store.get(o.incident_id)["incident_key"] for o in outcomes}
    assert keys == {"potion_pick_mismatch", "tts_empty_audio"}

    with pytest.raises(ValidationError):
        SourceConfig(id="x", location="/l", drop_findings=[{"unless": "a"}])
    with pytest.raises(ValidationError):
        SourceConfig(id="x", location="/l", drop_findings=[{"key": "("}])


def test_drop_findings_rule_with_severity_keeps_the_finding_at_that_severity(tmp_path):
    from log_monitor.analysis import AnalysisResult
    from log_monitor.pipeline import process_findings
    from log_monitor.tail import Line
    from log_monitor.window import Window

    db, store = store_for(tmp_path)
    src = SourceConfig(id="tts", location="/l/tts.log", escalation={"target": "#g", "min_severity": "medium"},
                       drop_findings=[{"key": "^spoken_pick_contradiction", "severity": "low"}])
    line = Line(source_id="tts", path="/l/tts.log", key=(1, 1), offset=10, end=31, text="generated 0 ms audio")
    window = Window(source_id="tts", lines=[line], ends={})
    f = finding(key="spoken_pick_contradiction_d0063", severity="medium")
    [o] = process_findings(store, src, window, AnalysisResult(status="ok", model="m", latency_ms=1, findings=[f]), T)
    inc = store.get(o.incident_id)
    assert inc["severity"] == "low" and inc["escalated_at"] is None


def test_reply_note_keeps_incident_ids_inside_it():
    from log_monitor.incidents import parse_reply
    assert parse_reply("@monitor-bot resolved: inc_0443 this covers both inc_0441 and inc_0443, the same drop") == (
        "resolve", "this covers both inc_0441 and inc_0443, the same drop")
    assert parse_reply("resolved: inc_0042 restarted") == ("resolve", "restarted")
    assert parse_reply("resolved: inc_0540. Build Bot rc.12 is live.") == (
        "resolve", "Build Bot rc.12 is live.")
    assert parse_reply("mute: inc_0548; it's the catch helper") == ("mute", "it's the catch helper")
    assert parse_reply("resolved: ;inc_0042 restarted") == ("resolve", "restarted")
    assert parse_reply("inc_0042. fixed, restarted tts") == ("resolve", "restarted tts")
    # Dashes count as separators in all three places (one shared list).
    assert parse_reply("resolved: inc_0042 – restarted") == ("resolve", "restarted")
    assert parse_reply("inc_0042 – fixed, restarted") == ("resolve", "restarted")
    assert parse_reply("resolved — inc_0042 — restarted") == ("resolve", "restarted")


def test_refused_plain_reply_is_explained_not_acked(tmp_path):
    db, store = store_for(tmp_path)
    store.record(shop_source(), finding(), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = '301'")
    text = "[152 · 17:10 · @alice]\n> resolved: restarted tts\n"
    relay = UploadingRelay([])
    llm = ScriptedLLM([{"role": "assistant", "content": "told them"}])
    policy = UpdatePolicy(frozenset({"sam"}))
    run(take_turn(relay, llm, store, Wake(text, [msg(152, reply_to=301)]), 1, policy, clock=lambda: T + 5))
    assert store.get(1)["state"] == "escalated"
    assert ("ack_message", {"message_id": 152, "status": "ack"}) not in relay.calls
    user = llm.seen[0][0][1]["content"]
    assert "Refused in code" in user and "may not resolve" in user
    assert "Already applied in code" not in user


def test_drop_findings_rule_with_count_as_counts_instead_of_opening_an_incident(tmp_path):
    import pytest
    from pydantic import ValidationError

    from log_monitor.analysis import AnalysisResult
    from log_monitor.patterns import day_of
    from log_monitor.pipeline import process_findings
    from log_monitor.tail import Line
    from log_monitor.window import Window

    db, store = store_for(tmp_path)
    src = SourceConfig(id="tts", location="/l/tts.log", drop_findings=[
        {"key": "^spoken_pick_contradiction", "count_as": "spoken_pick_contradiction"}])
    line = Line(source_id="tts", path="/l/tts.log", key=(1, 1), offset=10, end=31, text="generated 0 ms audio")
    window = Window(source_id="tts", lines=[line], ends={})
    for n, d in enumerate(("d0004", "d0005")):
        f = finding(key=f"spoken_pick_contradiction_{d}", obs=f"decision {d} records fight:0, she says fight:1")
        assert process_findings(store, src, window, AnalysisResult(status="ok", model="m", latency_ms=1,
                                                                   findings=[f]), T + n) == []
    assert db.query("SELECT COUNT(*) AS n FROM incidents")[0]["n"] == 0
    [row] = db.query("SELECT * FROM finding_counts")
    assert (row["source_id"], row["day"], row["label"], row["count"]) == ("tts", day_of(T), "spoken_pick_contradiction", 2)
    assert "d0005" in row["last_summary"]

    with pytest.raises(ValidationError):
        SourceConfig(id="x", location="/l", drop_findings=[{"key": "a", "severity": "low", "count_as": "a"}])


def test_stale_low_and_unacknowledged_medium_incidents_are_closed(tmp_path):
    from log_monitor.incidents import STALE_ACTOR

    db, store = store_for(tmp_path)
    src = SourceConfig(id="tts", location="/l/tts.log", escalation={"target": "#g", "min_severity": "medium"})
    h = 3600
    ids = {}
    for key, sev, seen in [("old_low", "low", T - 25 * h), ("new_low", "low", T - 1 * h),
                           ("old_medium", "medium", T - 73 * h), ("young_medium", "medium", T - 30 * h),
                           ("acked_medium", "medium", T - 100 * h), ("old_high", "high", T - 200 * h),
                           ("muted_low", "low", T - 100 * h)]:
        ids[key] = store.record(src, finding(key=key, severity=sev), EV, seen).incident_id
    store.acknowledge(ids["acked_medium"], T - 99 * h, None, "alice")
    store.mute(ids["muted_low"], T - 99 * h, "harmless", "alice")
    # An escalation still waiting in the outbox (Relay down) reached nobody: it stays open.
    pending = store.record(src, finding(key="unsent_medium", severity="medium"), EV, T - 80 * h).incident_id
    with db.tx() as c:
        c.execute("UPDATE outbox SET sent_at = ? WHERE incident_id != ?", (T - 70 * h, pending))

    closed = store.close_stale(T, 24, 72)
    assert sorted(closed) == sorted([ids["old_low"], ids["old_medium"]])
    assert store.get(pending)["state"] == "escalated"
    inc = store.get(ids["old_medium"])
    assert inc["state"] == "resolved" and inc["resolved_by"] == STALE_ACTOR and "72 h" in inc["resolution_note"]
    assert {store.get(i)["state"] for k, i in ids.items() if k not in ("old_low", "old_medium")} == {
        "open", "escalated", "acknowledged", "muted"}
    assert store.close_stale(T, 0, 0) == []  # 0 turns a level off

    # Coming back after the auto-close opens a recurrence linked to it, even
    # when its lines were written during the quiet gap and read only now
    # (a stale close fixed nothing, so they aren't "before the fix").
    gap_line = [("tts:tts.log:11", "2027-01-15T00:00:00 generated 0 ms audio")]
    o = store.record(src, finding(key="old_medium", severity="medium"), gap_line, T + 60)
    assert o.action == "escalated" and store.get(o.incident_id)["recurrence_of"] == ids["old_medium"]
    o = store.record(src, finding(key="old_low", severity="low"), EV, T + 60)
    assert store.get(o.incident_id)["recurrence_of"] == ids["old_low"]
