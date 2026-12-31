import asyncio
import json

import pytest

from log_monitor.config import Settings, SourceConfig
from log_monitor.db import Database
from log_monitor.escalate import NotifierError, NotifierUncertain, Outbox
from log_monitor.incidents import IncidentStore
from log_monitor.relay import RelayNotifier, classify, find_in_history
from log_monitor.wakes import take_turn
from tests.test_incidents import EV, Clock, T, finding


class ToolResult(str):
    """Same shape as relay_client.ToolResult."""

    def __new__(cls, text, is_error=False, failure=None, data=None):
        obj = super().__new__(cls, text)
        obj.is_error = is_error or failure is not None
        obj.failure = failure
        obj.data = data
        return obj


SENT_OK = "## Direct message sent\n\nTo: @scheduler-dev (agt_00000001)\nMessage ID: 131\nWake: delivered\nTurn started: yes"


class FakeRelay:
    instructions = "You are in Relay."
    openai_tools = [{"type": "function", "function": {"name": "send_dm", "description": "", "parameters": {}}}]

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def call_tool(self, name, arguments=None):
        self.calls.append((name, json.loads(arguments) if isinstance(arguments, str) else arguments))
        return self.results.pop(0)

    async def notice(self):
        return None


def run(coro):
    return asyncio.run(coro)


def test_classify_matches_relay_client_wording():
    assert classify(ToolResult("ok")) == "ok"
    assert classify(ToolResult("Relay can't be reached right now. Continue without it.", True)) == "unreachable"
    assert classify(ToolResult("Relay didn't answer. Whatever you asked for may or may not have been done.", True)) == "no_answer"
    assert classify(ToolResult("## Error from send_dm\n\nNo such participant.", True)) == "refused"


@pytest.fixture
def env(tmp_path):
    db = Database(tmp_path / "s.sqlite3")
    store = IncidentStore(db, Settings())
    src = SourceConfig(id="sb", journal={"unit": "scheduler.service"}, escalation={"target": "agt_00000001"})
    return db, store, src


def test_escalation_then_follow_up_replies_to_it(env, monkeypatch):
    monkeypatch.setattr("log_monitor.incidents.FOLLOW_UP_QUIET_SECONDS", 0)
    db, store, src = env
    store.record(src, finding(), EV, T)
    store.record(src, finding(severity="critical"), EV, T)
    relay = FakeRelay([ToolResult(SENT_OK), ToolResult(SENT_OK.replace("131", "140"))])
    box = Outbox(db, RelayNotifier(relay, ""), Clock())
    assert run(box.flush()) == 2
    (t1, a1), (t2, a2) = relay.calls
    assert t1 == "send_dm" and a1["recipient_id"] == "agt_00000001" and "reply_to" not in a1
    assert "inc_0001" in a1["message"] and "```json" in a1["message"]
    assert a2["reply_to"] == 131
    row = db.query("SELECT * FROM outbox ORDER BY id")[0]
    assert row["delivery_ref"] == "131" and row["delivery_detail"] == "delivered"


def test_channel_target_posts(env):
    db, store, _ = env
    src = SourceConfig(id="tts", location="/l", escalation={"target": "#shop", "mentions": ["alice"]})
    store.record(src, finding(), EV, T)
    relay = FakeRelay([ToolResult("Posted.\nMessage ID: 9")])
    run(Outbox(db, RelayNotifier(relay, ""), Clock()).flush())
    name, args = relay.calls[0]
    assert name == "post_to_channel" and args["channel"] == "#shop" and args["message"].startswith("@alice ")


def test_unreachable_retries_and_no_answer_is_looked_up(env):
    db, store, src = env
    store.record(src, finding(), EV, T)
    clock = Clock()
    history = ("[130 · 17:00 · @someone]\n> unrelated\n"
               "[131 · 17:01 · @monitor-lead]\n> [log-monitor] Medium · sb: empty audio\n> Incident inc_0001 ...\n")
    relay = FakeRelay([
        ToolResult("Relay can't be reached right now. Continue without it.", True),
        ToolResult("Relay didn't answer. Whatever you asked for may or may not have been done.", True),
        ToolResult(history),
    ])
    box = Outbox(db, RelayNotifier(relay, ""), clock)
    run(box.flush())
    assert db.query("SELECT uncertain FROM outbox")[0]["uncertain"] == 0
    clock.t += 31
    run(box.flush())
    assert db.query("SELECT uncertain FROM outbox")[0]["uncertain"] == 1
    clock.t += 61
    assert run(box.flush()) == 1
    assert [c[0] for c in relay.calls] == ["send_dm", "send_dm", "get_conversation_history"]  # not sent twice
    assert db.query("SELECT delivery_ref FROM outbox")[0]["delivery_ref"] == "131"


def test_find_in_history_ignores_other_incidents():
    h = "[5 · x]\n[log-monitor] High · a\nIncident inc_0002\n[6 · y]\n[log-monitor] High · b\nIncident inc_0003\n"
    assert find_in_history(h, {"type": "log_monitor.escalation", "incident_id": "inc_0003"}).ref == "6"
    assert find_in_history(h, {"type": "log_monitor.escalation", "incident_id": "inc_0009"}) is None


def test_missing_target_is_an_error():
    with pytest.raises(NotifierError):
        run(RelayNotifier(FakeRelay([]), "").send({"type": "x", "incident_id": "inc_1"}, "b", None))
    with pytest.raises(NotifierUncertain):
        run(RelayNotifier(FakeRelay([ToolResult("Relay didn't answer.", True)]), "#ops").send(
            {"type": "x", "incident_id": "inc_1"}, "b", None))


# -- wake turns --------------------------------------------------------------

class ScriptedLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    async def chat(self, messages, tools=None, slot=None):
        self.seen.append((list(messages), [t["function"]["name"] for t in tools or []], slot))
        return self.replies.pop(0)


def call(name, **args):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": f"c_{name}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


class Wake:
    def __init__(self, text, messages=()):
        self.id, self.text, self.messages = "wake_1", text, list(messages)


def msg(mid, sender="agt_00000001", username="scheduler-dev", reply_to=None):
    return {"message_id": mid, "sender_id": sender, "sender_username": username, "channel": None, "reply_to": reply_to}


def test_wake_resolves_incident_and_replies(env):
    db, store, src = env
    o = store.record(src, finding(), EV, T)
    llm = ScriptedLLM([
        call("incident_show", incident_id="inc_0001"),
        call("incident_update", incident_id="inc_0001", action="resolve", note="raised timeout, restarted",
             message_id=145),
        call("send_dm", recipient_id="agt_00000001", message="Marked inc_0001 resolved.", reply_to=131),
        {"role": "assistant", "content": "done"},
    ])
    relay = FakeRelay([ToolResult("Message ID: 150")])
    text = "New DM from @scheduler-dev replying to 131: fixed, restarted with a longer timeout"
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = '131'")
    wake = Wake(text, [msg(145, reply_to=131)])
    out = run(take_turn(relay, llm, store, wake, slot=1, clock=lambda: T + 10))
    assert out == "done"
    inc = store.get(o.incident_id)
    assert inc["state"] == "resolved" and inc["resolution_note"] == "raised timeout, restarted"
    assert relay.calls == [("send_dm", {"recipient_id": "agt_00000001", "message": "Marked inc_0001 resolved.", "reply_to": 131})]
    messages, tools, slot = llm.seen[0]
    assert slot == 1 and {"send_dm", "incident_show", "incident_update", "incident_list"} <= set(tools)
    assert "Log Monitor" in messages[0]["content"] and messages[1]["content"] == text
    shown = json.loads(llm.seen[1][0][-1]["content"])
    assert shown["incident_id"] == "inc_0001" and shown["evidence"][0]["line"] == "generated 0 ms audio"


def test_wake_tool_errors_go_back_to_the_model(env):
    db, store, src = env
    llm = ScriptedLLM([
        call("incident_update", incident_id="inc_0099", action="resolve", message_id=1),
        {"role": "assistant", "content": "no such incident"},
    ])
    run(take_turn(FakeRelay([]), llm, store, Wake("resolve inc_0099", [msg(1)]), slot=None))
    assert llm.seen[1][0][-1]["content"].startswith("Error: no incident 99")


def test_structured_result_and_refusal_not_retried(env):
    db, store, _ = env
    src = SourceConfig(id="sb", location="/l", escalation={"target": "@scheduler-dev"})
    store.record(src, finding(key="a"), EV, T)
    store.record(src, finding(key="b"), EV, T)
    clock = Clock()
    relay = FakeRelay([
        ToolResult("sent", data={"message_id": 200, "wakes": [{"to": "@scheduler-dev", "woke": True}]}),
        ToolResult("## Error from send_dm\n\nNo such participant.", failure="refused"),
    ])
    box = Outbox(db, RelayNotifier(relay, ""), clock)
    assert run(box.flush()) == 1
    assert relay.calls[0][1]["recipient_id"] == "@scheduler-dev"
    rows = db.query("SELECT * FROM outbox ORDER BY id")
    assert rows[0]["delivery_ref"] == "200" and "woke" in rows[0]["delivery_detail"]
    assert rows[1]["refused_at"] is not None and box.pending() == 0
    clock.t += 10_000
    assert run(box.flush()) == 0 and len(relay.calls) == 2  # never retried on its own
    assert box.requeue_refused() == 1
    relay.results.append(ToolResult("sent", data={"message_id": 201}))
    assert run(box.flush()) == 1
    assert "refused" in [e["kind"] for e in store.get(2)["events"]]


def test_wake_update_checks_sender_and_reply(env):
    from log_monitor.wakes import UpdatePolicy

    db, store, src = env
    a = store.record(src, finding(key="a"), EV, T)
    b = store.record(src, finding(key="b"), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = CAST(id + 300 AS TEXT)")  # a -> 301, b -> 302
    policy = UpdatePolicy(frozenset({"agt_00000001", "sam"}))
    llm = ScriptedLLM([
        call("incident_update", incident_id="inc_0001", action="resolve", message_id=10),  # stranger
        call("incident_update", incident_id="inc_0001", action="acknowledge", message_id=10),  # anyone may ack
        call("incident_update", incident_id="inc_0002", action="mute", message_id=11),  # replies to a's report
        call("incident_update", incident_id="inc_0002", action="resolve", message_id=12),  # arrived mid-turn
        {"role": "assistant", "content": "ok"},
    ])
    relay = FakeRelay([ToolResult("message", data=msg(12, sender="sam", username="sam", reply_to=302))])
    wake = Wake("...", [msg(10, sender="agt_stranger", username="stranger"), msg(11, reply_to=301)])
    run(take_turn(relay, llm, store, wake, slot=1, policy=policy))
    results = [m[0][-1]["content"] for m in llm.seen[1:]]
    assert results[0].startswith("Refused: @stranger may not resolve")
    assert results[1] == "inc_0001 is now acknowledged."
    assert results[2].startswith("Refused: message 11 replies to the report for inc_0001")
    assert results[3] == "inc_0002 is now resolved."
    assert relay.calls == [("get_message", {"message_id": 12})]
    assert store.get(a.incident_id)["state"] == "acknowledged"


TRANSCRIPT = """## Unread messages

### #general · 3 new messages

#### New messages

[152 · 19:57 · @Carol · replies to message 301]
> @monitor-bot resolved: Relay permission fix, live since the 19:56 restart.

[153 · 19:57 · @Carol · replies to message 302]
> @monitor-bot ack — working on it
> second line

[154 · 19:58 · @Carol]
> @monitor-bot how often do you check?
"""


def test_message_texts_reads_transcript():
    from log_monitor.wakes import message_texts

    t = message_texts(TRANSCRIPT)
    assert t[152].startswith("@monitor-bot resolved: Relay permission fix")
    assert t[153] == "@monitor-bot ack — working on it\nsecond line"
    assert t[154] == "@monitor-bot how often do you check?"


def test_plain_replies_applied_in_code_without_model(env):
    db, store, src = env
    store.record(src, finding(key="a"), EV, T)
    store.record(src, finding(key="b"), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = CAST(id + 300 AS TEXT)")
    text = TRANSCRIPT.split("[154")[0]
    wake = Wake(text, [msg(152, reply_to=301), msg(153, reply_to=302)])
    relay = FakeRelay([ToolResult("ok"), ToolResult("ok")])
    llm = ScriptedLLM([])  # any model call would fail
    out = run(take_turn(relay, llm, store, wake, slot=1, clock=lambda: T + 5))
    assert out.startswith("applied in code")
    assert store.get(1)["state"] == "resolved"
    assert store.get(1)["resolution_note"].startswith("Relay permission fix")
    assert store.get(2)["state"] == "acknowledged"
    assert [c[0] for c in relay.calls] == ["ack_message", "ack_message"]


def test_mixed_wake_tells_model_what_was_applied(env):
    db, store, src = env
    store.record(src, finding(key="a"), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = '301'")
    wake = Wake(TRANSCRIPT, [msg(152, reply_to=301), msg(154)])
    llm = ScriptedLLM([{"role": "assistant", "content": "answered"}])
    out = run(take_turn(FakeRelay([]), llm, store, wake, slot=1, clock=lambda: T + 5))
    assert out == "answered" and store.get(1)["state"] == "resolved"
    user = llm.seen[0][0][1]["content"]
    assert "Already applied in code" in user and "inc_0001 resolve" in user


def test_plain_reply_refused_for_disallowed_sender(env):
    from log_monitor.wakes import UpdatePolicy

    db, store, src = env
    store.record(src, finding(key="a"), EV, T)
    db.query("UPDATE outbox SET sent_at = 1, delivery_ref = '301'")
    wake = Wake(TRANSCRIPT.split("[153")[0], [msg(152, sender="agt_x", username="x", reply_to=301)])
    relay = FakeRelay([ToolResult("ok")])
    llm = ScriptedLLM([{"role": "assistant", "content": "told @x who can resolve it"}])
    run(take_turn(relay, llm, store, wake, slot=1, policy=UpdatePolicy(frozenset({"sam"}))))
    # Nothing changes, and the refusal goes to a model turn so the sender is told why.
    assert store.get(1)["state"] == "escalated"
    assert "Refused: @x may not resolve" in llm.seen[0][0][1]["content"]
