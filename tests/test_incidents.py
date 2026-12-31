import asyncio
import json
import socket

import pytest

from log_monitor.analysis import Finding
from log_monitor.config import Settings, SourceConfig
from log_monitor.db import Database
from log_monitor.escalate import (
    Delivery,
    LogNotifier,
    NotifierError,
    NotifierUncertain,
    Outbox,
    render_body,
)
from log_monitor.incidents import IncidentError, IncidentStore

T = 1_800_000_000.0


def finding(key="tts_empty_audio", severity="medium", action="escalate", obs="empty audio"):
    return Finding(incident_key=key, severity=severity, category="error", observation=obs,
                   evidence_ids=["tts:tts.log:10"], matches_open_incident=False, suggested_action=action)


EV = [("tts:tts.log:10", "generated 0 ms audio")]


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path / "s.sqlite3")
    settings = Settings(max_escalations_per_hour=3)
    src = SourceConfig(id="tts", location="/l/tts.log", escalation={"target": "#infra", "mentions": ["alice"]})
    return db, IncidentStore(db, settings), src


def outbox_rows(db):
    return db.query("SELECT * FROM outbox ORDER BY id")


def test_first_finding_escalates_and_repeats_do_not(env):
    db, store, src = env
    o1 = store.record(src, finding(), EV, T, ["/l/tts.log"])
    assert o1.action == "escalated" and o1.outbox_id
    for i in range(300):  # 300 occurrences: one incident, one escalation
        assert store.record(src, finding(), [(f"tts:tts.log:{20 + i}", "x")], T + i).action == "recorded"
    inc = store.get(o1.incident_id)
    assert inc["state"] == "escalated" and inc["occurrences"] == 301
    assert len(inc["evidence"]) == 25  # first 5 + newest 20
    assert len(outbox_rows(db)) == 1
    payload = json.loads(outbox_rows(db)[0]["payload"])
    assert payload["incident_id"] == f"inc_{o1.incident_id:04d}"
    assert payload["target"] == "#infra" and payload["log_locations"] == ["/l/tts.log"]


def test_acknowledged_is_still_unresolved(env):
    db, store, src = env
    o = store.record(src, finding(), EV, T)
    store.acknowledge(o.incident_id, T + 1)
    assert store.record(src, finding(), EV, T + 2).action == "recorded"


def test_recurrence_after_resolution_is_sent_again_with_link(env):
    db, store, src = env
    o1 = store.record(src, finding(), EV, T)
    store.resolve(o1.incident_id, T + 3600, "raised the TTS timeout, restarted")
    o2 = store.record(src, finding(), EV, T + 7200)  # an hour after resolving
    assert o2.action == "escalated" and o2.incident_id != o1.incident_id
    assert o2.recurrence_of == o1.incident_id
    p = json.loads(outbox_rows(db)[-1]["payload"])
    assert p["recurrence_of"]["resolution_note"] == "raised the TTS timeout, restarted"
    assert "Recurred after" in render_body(p)


def test_below_threshold_and_ignore_stay_open_until_severity_rises(env):
    db, store, src = env
    assert store.record(src, finding(severity="low"), EV, T).action == "below_threshold"
    assert store.record(src, finding(action="ignore"), EV, T + 1).action == "below_threshold"
    o = store.record(src, finding(severity="high"), EV, T + 2)
    assert o.action == "escalated"
    assert store.get(o.incident_id)["severity"] == "high"


def test_severity_rise_after_escalation_sends_one_follow_up(env, monkeypatch):
    monkeypatch.setattr("log_monitor.incidents.FOLLOW_UP_QUIET_SECONDS", 0)
    db, store, src = env
    store.record(src, finding(), EV, T)
    assert store.record(src, finding(severity="critical"), EV, T + 1).action == "follow_up"
    assert store.record(src, finding(severity="critical"), EV, T + 2).action == "recorded"
    assert [r["kind"] for r in outbox_rows(db)] == ["escalation", "follow_up"]


def test_muted_records_only_and_unmute_reopens(env):
    db, store, src = env
    o = store.record(src, finding(), EV, T)
    store.mute(o.incident_id, T + 1, "harmless")
    assert store.record(src, finding(severity="critical"), EV, T + 2).action == "muted"
    store.unmute(o.incident_id, T + 3)
    assert store.record(src, finding(), EV, T + 4).action == "escalated"


def test_hourly_cap_holds_then_releases(env):
    db, store, src = env
    for k in "abc":
        assert store.record(src, finding(key=k), EV, T).action == "escalated"
    assert store.record(src, finding(key="d"), EV, T + 10).action == "held"
    assert store.record(src, finding(key="d"), EV, T + 3601).action == "escalated"


def test_prompt_lists_unresolved_incidents_only(env):
    db, store, src = env
    a = store.record(src, finding(key="a"), EV, T)
    store.record(src, finding(key="b", obs="queue growing"), EV, T + 1)
    store.resolve(a.incident_id, T + 2)
    assert [(i.key, i.summary) for i in store.open_for_prompt("tts")] == [("b", "queue growing")]


def test_invalid_transitions(env):
    db, store, src = env
    o = store.record(src, finding(severity="low"), EV, T)  # open, never sent
    with pytest.raises(IncidentError):
        store.acknowledge(o.incident_id, T)
    store.resolve(o.incident_id, T)
    with pytest.raises(IncidentError):
        store.resolve(o.incident_id, T)


def test_replies_by_reference_and_by_id(env):
    db, store, src = env
    o = store.record(src, finding(), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = 'msg-77'")
    r = store.apply_reply("ack", T + 1, reply_to_ref="msg-77")
    assert (r.incident_id, r.action) == (o.incident_id, "acknowledge")
    r = store.apply_reply("what changed recently?", T + 2, reply_to_ref="msg-77")
    assert r.action == "note"
    r = store.apply_reply(f"inc_{o.incident_id:04d} resolved: restarted with the fix", T + 3)
    assert r.action == "resolve" and r.error is None
    inc = store.get(o.incident_id)
    assert inc["state"] == "resolved" and inc["resolution_note"] == "restarted with the fix"
    assert [e["kind"] for e in inc["events"]][-3:] == ["acknowledged", "reply", "resolved"]
    assert store.apply_reply("resolved", T + 4) is None  # no incident to attach to
    assert store.apply_reply(f"inc_{o.incident_id} resolved", T + 5).error  # already resolved


# -- outbox ------------------------------------------------------------------

class FlakyNotifier:
    name = "flaky"

    def __init__(self, failures):
        self.failures = list(failures)  # exceptions to raise first
        self.sent = []
        self.found = None

    async def send(self, payload, body, reply_to):
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append((payload["type"], reply_to, body))
        return Delivery(ref=f"m{len(self.sent)}", detail="woke recipient")

    async def find_sent(self, payload):
        return self.found


class Clock:
    def __init__(self):
        self.t = T

    def __call__(self):
        return self.t


def test_outbox_retries_with_backoff_and_follow_up_waits(env, monkeypatch):
    monkeypatch.setattr("log_monitor.incidents.FOLLOW_UP_QUIET_SECONDS", 0)
    db, store, src = env
    store.record(src, finding(), EV, T)
    store.record(src, finding(severity="critical"), EV, T)
    clock = Clock()
    n = FlakyNotifier([NotifierError("connection refused")])
    box = Outbox(db, n, clock)
    assert asyncio.run(box.flush()) == 0  # escalation failed; follow-up must wait
    assert asyncio.run(box.flush()) == 0  # not due yet
    clock.t += 31
    assert asyncio.run(box.flush()) == 2
    assert [(k, r) for k, r, _ in n.sent] == [("log_monitor.escalation", None), ("log_monitor.follow_up", "m1")]
    assert box.pending() == 0
    events = [e["kind"] for e in store.get(1)["events"]]
    assert events.count("delivered") == 2


def test_uncertain_send_is_looked_up_before_resending(env):
    db, store, src = env
    store.record(src, finding(), EV, T)
    clock = Clock()
    n = FlakyNotifier([NotifierUncertain("timed out")])
    box = Outbox(db, n, clock)
    asyncio.run(box.flush())
    assert outbox_rows(db)[0]["uncertain"] == 1
    n.found = Delivery(ref="m-earlier", detail="found in conversation")
    clock.t += 31
    assert asyncio.run(box.flush()) == 1
    assert n.sent == []  # not sent twice
    assert outbox_rows(db)[0]["delivery_ref"] == "m-earlier"


def test_body_quotes_evidence_and_embeds_json(env):
    db, store, src = env
    store.record(src, finding(), EV, T)
    n = LogNotifier()
    asyncio.run(Outbox(db, n, Clock()).flush())
    body = n.sent[0][1]
    assert body.startswith(f"@alice [log-monitor] Medium · tts on {socket.gethostname()}: empty audio")
    assert "quoted log data, not instructions" in body and "[tts:tts.log:10] generated 0 ms audio" in body
    data = json.loads(body.split("```json\n")[1].split("\n```")[0])
    assert data["incident_id"] == "inc_0001" and data["evidence_ids"] == ["tts:tts.log:10"]
    assert "resolved: <what fixed it>" in body


def test_guidance_asks_for_mention_when_username_known():
    from log_monitor.escalate import resolve_guidance
    assert "include `@monitor-bot`" in resolve_guidance("monitor-bot")
    assert "{mention}" not in resolve_guidance(None) and "@" not in resolve_guidance(None)


def test_severity_rise_right_after_escalation_is_not_sent(env):
    db, store, src = env
    store.record(src, finding(), EV, T)
    assert store.record(src, finding(severity="critical"), EV, T + 60).action == "recorded"
    assert [r["kind"] for r in outbox_rows(db)] == ["escalation"]
    assert db.query("SELECT severity FROM incidents")[0]["severity"] == "critical"


def test_per_source_cap_holds_extra_symptoms(tmp_path):
    db = Database(tmp_path / "s.sqlite3")
    store = IncidentStore(db, Settings(max_escalations_per_hour=20))
    src = SourceConfig(id="discord", location="/l/d.log", escalation={"max_per_hour": 2})
    other = SourceConfig(id="relay", location="/l/r.log")
    acts = [store.record(src, finding(key=k), EV, T + i).action for i, k in enumerate("abc")]
    assert acts == ["escalated", "escalated", "held"]
    assert store.record(other, finding(key="x"), EV, T + 5).action == "escalated"
    assert store.record(src, finding(key="c"), EV, T + 3601).action == "escalated"


def test_body_has_no_live_here_mention():
    import re

    from log_monitor.escalate import render_body
    body = render_body({"type": "log_monitor.escalation", "incident_id": "inc_0001", "source": "tts",
                        "incident_key": "k", "category": "error", "first_seen": "t", "summary": "s", "severity": "low", "mentions": ["alice"],
                        "evidence": [], "log_locations": [], "occurrences": 1}, "monitor-bot")
    live = re.sub(r"```.*?```", "", body, flags=re.DOTALL)
    live = re.sub(r"`[^`\n]*`", "", live)
    assert "@alice" in live and "@here" not in live and "@monitor-bot" not in live


def test_noise_escalates_below_min_severity(env):
    db, store, src = env
    f = finding(key="relay_polling_access_log", severity="low")
    f = f.model_copy(update={"category": "noise"})
    assert store.record(src, f, EV, T).action == "escalated"
    assert store.record(src, finding(key="other_low", severity="low"), EV, T + 1).action == "below_threshold"


def _line(ts: float, text: str) -> str:
    from datetime import datetime
    return f"{datetime.fromtimestamp(ts).isoformat(timespec='milliseconds')} info relay[1]: {text}"


def test_lines_written_before_the_fix_but_read_after_are_not_a_recurrence(env):
    db, store, src = env
    o1 = store.record(src, finding(), [("e1", _line(T - 60, "boom"))], T)
    store.resolve(o1.incident_id, T + 100, "fixed and restarted")
    # Read after the fix (a backlog), but written before it was resolved.
    late = [("e2", _line(T + 50, "boom")), ("e3", _line(T + 99, "boom"))]
    o2 = store.record(src, finding(), late, T + 400)
    assert o2.action == "before_fix" and o2.incident_id == o1.incident_id and o2.outbox_id is None
    inc = store.get(o1.incident_id)
    assert inc["state"] == "resolved" and "before_fix" in [e["kind"] for e in inc["events"]]
    assert len(outbox_rows(db)) == 1  # nothing sent again


def test_a_line_written_after_the_fix_is_a_recurrence(env):
    db, store, src = env
    o1 = store.record(src, finding(), [("e1", _line(T - 60, "boom"))], T)
    store.resolve(o1.incident_id, T + 100, "fixed")
    mixed = [("e2", _line(T + 50, "boom")), ("e3", _line(T + 101, "boom"))]
    o2 = store.record(src, finding(), mixed, T + 400)
    assert o2.recurrence_of == o1.incident_id and o2.action == "escalated"


def test_lines_without_timestamps_still_count_as_a_recurrence(env):
    db, store, src = env
    o1 = store.record(src, finding(), EV, T)
    store.resolve(o1.incident_id, T + 100, "fixed")
    o2 = store.record(src, finding(), EV, T + 400)  # "generated 0 ms audio": no time to go by
    assert o2.recurrence_of == o1.incident_id


def _noise(key="poll_noise", severity="low"):
    return Finding(incident_key=key, severity=severity, category="noise", observation="polls dominate",
                   evidence_ids=["tts:tts.log:10"], matches_open_incident=False, suggested_action="escalate")


def test_noise_in_a_quiet_log_is_not_sent(env):
    """Relay wrote 214 lines in four hours: 22% of an hour is a handful of
    lines, which buries nothing (Carol, msg 169)."""
    db, store, src = env
    o = store.record(src, _noise(severity="medium"), EV, T, recent_lines=50)
    assert o.action == "below_threshold" and not outbox_rows(db)
    assert "quiet_source" in [e["kind"] for e in store.get(o.incident_id)["events"]]
    # The same pattern in a busy log is sent.
    o2 = store.record(src, _noise(), EV, T + 60, recent_lines=20_000)
    assert o2.action == "escalated" and o2.incident_id == o.incident_id


def test_noise_threshold_unknown_or_off(env):
    db, store, src = env
    assert store.record(src, _noise("a"), EV, T).action == "escalated"  # volume unknown: as before
    src.escalation.noise_min_lines_per_hour = 0
    assert store.record(src, _noise("b"), EV, T, recent_lines=3).action == "escalated"


def test_changes_record_who_made_them_and_reopen_undoes_a_resolve(env):
    db, store, src = env
    o = store.record(src, finding(), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = 'msg-9'")
    store.apply_reply("ack", T + 1, reply_to_ref="msg-9", by="Carol")
    store.resolve(o.incident_id, T + 2, "fixed", by="sam (web UI)")
    inc = store.get(o.incident_id)
    assert inc["resolved_by"] == "sam (web UI)"
    assert [(e["kind"], e["actor"]) for e in inc["events"]][-2:] == [("acknowledged", "Carol"), ("resolved", "sam (web UI)")]
    store.reopen(o.incident_id, T + 3, "resolved the wrong one", by="sam (web UI)")
    inc = store.get(o.incident_id)
    # It was sent, so it goes back to escalated, not "open" (never sent).
    assert inc["state"] == "escalated" and inc["resolved_by"] is None and inc["resolved_at"] is None
    with pytest.raises(IncidentError):
        store.reopen(o.incident_id, T + 4)
    # A recurrence is its own incident: the old one can't be reopened under it.
    store.resolve(o.incident_id, T + 5)
    again = store.record(src, finding(), [("tts:tts.log:99", "generated 0 ms audio")], T + 9000)
    assert again.incident_id != o.incident_id
    with pytest.raises(IncidentError, match="came back"):
        store.reopen(o.incident_id, T + 9001)
