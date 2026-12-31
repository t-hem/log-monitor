import asyncio
import json

from log_monitor.analysis import OpenIncident
from log_monitor.config import SourceConfig
from log_monitor.model import ModelError, ModelReply
from log_monitor.stream import StreamSession
from log_monitor.tail import Line
from log_monitor.window import Window

NORMAL = json.dumps({"findings": [], "window_status": "normal"})


class Recorder:
    name = "fake"

    def __init__(self, answers=None, input_tokens=0):
        self.answers = list(answers or [])
        self.calls = []
        self.input_tokens = input_tokens

    async def complete(self, messages, schema, slot=None):
        self.calls.append(messages)
        a = self.answers.pop(0) if self.answers else NORMAL
        if isinstance(a, Exception):
            raise a
        return ModelReply(text=a, model="fake", latency_ms=1, input_tokens=self.input_tokens)


def window(texts, start=0, path="/l/app.log"):
    lines, off = [], start
    for t in texts:
        lines.append(Line("app", path, (1, 1), off, off + len(t) + 1, t))
        off += len(t) + 1
    return Window("app", lines, {(1, 1): (path, off)})


def run(c):
    return asyncio.run(c)


def src():
    return SourceConfig(id="app", location="/l/app.log", instructions="Notes from the owner.")


def test_turns_append_and_reminder_is_last():
    client = Recorder()
    s = StreamSession(client, src())
    run(s.analyse(window(["a", "b"]), [OpenIncident("k1", "summary one")]))
    run(s.analyse(window(["c"], start=100)))
    first, second = client.calls
    assert [m["role"] for m in second] == ["system", "user", "assistant", "user"]
    assert second[:3] == first[:2] + [{"role": "assistant", "content": NORMAL}]  # append-only prefix
    assert "L1 a\nL2 b" in first[1]["content"] and "Notes from the owner." in first[1]["content"]
    assert "L3 c" in second[-1]["content"]
    assert second[-1]["content"].rstrip().endswith("Reply with JSON only.")


def test_refs_from_earlier_turns_map_to_evidence_ids():
    finding = {"incident_key": "boom", "severity": "high", "category": "error", "observation": "o",
               "evidence_ids": ["L1", "L3"], "matches_open_incident": False, "suggested_action": "escalate"}
    client = Recorder([NORMAL, json.dumps({"findings": [finding, {**finding, "evidence_ids": ["L9"]}],
                                           "window_status": "problem"})])
    s = StreamSession(client, src())
    run(s.analyse(window(["first", "second"])))
    r = run(s.analyse(window(["third"], start=100)))
    assert [f.evidence_ids for f in r.findings] == [["app:app.log:0", "app:app.log:100"]]
    assert set(r.cited) == {"app:app.log:0", "app:app.log:100"}
    assert len(r.rejected) == 1


def test_big_window_is_split_into_whole_line_turns():
    client = Recorder()
    s = StreamSession(client, src(), chunk_tokens=500)  # ~1100 characters a turn
    texts = [f"line {i} " + "x" * 200 for i in range(12)]
    r = run(s.analyse(window(texts)))
    assert r.status == "ok" and r.chunks == len(client.calls) > 1
    seen = []
    for msgs in client.calls:
        body = msgs[-1]["content"].split("<<<LOG\n")[1].split("\nLOG>>>")[0]
        seen += [ln.split(" ", 1)[1] for ln in body.splitlines()]
    assert seen == texts  # every line once, none cut


def test_reset_repeats_last_chunk_and_starts_over():
    client = Recorder(input_tokens=0)
    s = StreamSession(client, src(), context_tokens=4096, chunk_tokens=500, reply_tokens=1000)
    for i in range(8):
        run(s.analyse(window([f"w{i} " + "y" * 900], start=i * 1000)))
    assert s.resets >= 1
    reset_call = next(m for m in client.calls[1:] if len(m) == 2)
    assert "EARLIER_LINES" in reset_call[1]["content"] and "Notes from the owner." in reset_call[1]["content"]


def test_model_error_leaves_conversation_unchanged():
    client = Recorder([ModelError("down")])
    s = StreamSession(client, src())
    r = run(s.analyse(window(["a"])))
    assert r.status == "model_error" and s.turns == [] and s.next_ref == 1
    run(s.analyse(window(["a"])))
    assert "L1 a" in client.calls[-1][-1]["content"]


def test_invalid_twice_is_not_added():
    client = Recorder(["nope", "still nope"])
    s = StreamSession(client, src())
    r = run(s.analyse(window(["a"])))
    assert r.status == "invalid_output" and s.turns == []


def test_journal_sources_are_told_how_systemd_marks_a_requested_restart():
    # A deploy that ships several changes restarts a unit several times in a
    # row; the prompt says that "Stopping ..." before "Stopped ..." is a
    # requested restart and only crash lines make a loop, once for all units.
    from log_monitor.analysis import SYSTEMD_RULES, source_notes
    from log_monitor.config import JournalConfig

    unit = SourceConfig(id="svc", journal=JournalConfig(unit="svc.service"), instructions="Owner notes.")
    notes = source_notes(unit)
    assert notes[0].endswith("Owner notes.") and SYSTEMD_RULES in notes
    assert '"Stopping <unit>..."' in SYSTEMD_RULES and "Scheduled restart job" in SYSTEMD_RULES
    assert SYSTEMD_RULES not in source_notes(src())  # a log file has no systemd lines
