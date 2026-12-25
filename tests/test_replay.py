import asyncio
import json
import re
from datetime import datetime

from log_monitor.config import Settings, SourceConfig
from log_monitor.model import ModelReply
from log_monitor.replay import read_log, replay
from log_monitor.timestamps import parse_ts


class KeywordModel:
    """Flags every line containing '0 ms audio' as one incident."""
    name = "fake:keyword"

    def __init__(self):
        self.windows = []

    async def complete(self, messages, schema, slot=None):
        body = messages[-1]["content"].split("<<<LOG\n")[1].split("\nLOG>>>")[0]
        self.windows.append(body.splitlines())
        ids = [m.group(1) for m in re.finditer(r"^(L\d+) .*\b0 ms audio", body, re.M)]
        findings = [{
            "incident_key": "tts_empty_audio", "severity": "high", "category": "error",
            "observation": f"{len(ids)} empty audio lines", "evidence_ids": ids,
            "matches_open_incident": False, "suggested_action": "escalate",
        }] if ids else []
        return ModelReply(text=json.dumps({"findings": findings, "window_status": "problem" if ids else "normal"}),
                          model="fake", latency_ms=3)

    async def aclose(self):
        pass


def ts(s):
    return datetime.fromisoformat(s).timestamp()


def test_parse_ts_formats():
    assert parse_ts("2026-12-15 09:49:50,153 INFO runtime x") == ts("2026-12-15T09:49:50") + 0.153
    assert parse_ts("[2026-12-15T09:49:50.5Z] x") == ts("2026-12-15T09:49:50") + 0.5
    assert parse_ts("no time here") is None
    assert parse_ts("x" * 80 + "2026-12-15 09:49:50") is None  # only near the start


def test_read_log_inherits_and_synthesises_time(tmp_path):
    p = tmp_path / "app.log"
    p.write_text("no ts yet\nnor here\n2026-12-15 10:00:00,000 ERROR boom\n  frame 1\n")
    items = read_log(p, "app", lines_per_second=2)
    times = [t for t, _ in items]
    base = ts("2026-12-15T10:00:00")
    assert times == [base, base, base, base + 0.5]  # leading lines take the first real time; frames advance
    plain = tmp_path / "plain.log"
    plain.write_text("a\nb\nc\n")
    assert [t for t, _ in read_log(plain, "p", lines_per_second=2)] == [0.0, 0.5, 1.0]
    assert items[3][1].evidence_id == f"app:app.log:{len('no ts yet\nnor here\n2026-12-15 10:00:00,000 ERROR boom\n')}"


def test_read_log_journal_export(tmp_path):
    p = tmp_path / "sb.json"
    e = {"__CURSOR": "s=1;i=5", "__REALTIME_TIMESTAMP": str(int(ts("2026-12-20T08:24:06") * 1e6)),
         "__SEQNUM": "33232416", "PRIORITY": "3", "SYSLOG_IDENTIFIER": "switchboard-daemon.sh",
         "_PID": "7", "_SYSTEMD_USER_UNIT": "switchboard.service", "MESSAGE": "claim failed"}
    p.write_text(json.dumps(e) + "\n")
    (t, line), = read_log(p, "sb")
    assert line.evidence_id == "sb:switchboard.service:33232416"
    assert line.text.endswith(" err switchboard-daemon.sh[7]: claim failed")


def test_replay_one_escalation_for_many_repeats(tmp_path):
    p = tmp_path / "tts.log"
    rows = []
    for i in range(240):  # 20 minutes, a line every 5 s; failures from minute 10
        t = datetime.fromtimestamp(ts("2026-12-15T10:00:00") + 5 * i).isoformat(sep=" ")
        ms = 0 if i >= 120 else 1500
        rows.append(f"{t},000 INFO tts: generated {ms} ms audio")
    p.write_text("\n".join(rows) + "\n")
    src = SourceConfig(id="tts", location=str(p), interval_seconds=30)
    model = KeywordModel()
    report = asyncio.run(replay(Settings(), src, p, model))
    d = report.as_dict()
    assert d["windows"] == len(model.windows) and 35 <= d["windows"] <= 45  # ~20 min / 30 s
    assert all(len(w) <= 7 for w in model.windows)  # ~6 lines per 30 s window
    assert len(d["escalations"]) == 1
    esc = d["escalations"][0]
    assert esc["first_seen"].startswith("2026-12-15T") and esc["severity"] == "high"
    assert d["incidents"][0]["occurrences"] == d["windows"] - 20  # every failing window, one incident
    assert d["citation_validity"] == 1.0 and d["schema_failure_rate"] == 0
    assert abs(d["span_hours"] - 239 * 5 / 3600) < 1e-3


def test_replay_max_windows(tmp_path):
    p = tmp_path / "a.log"
    p.write_text("".join(f"2026-12-15 10:{m:02d}:00,000 line {m}\n" for m in range(30)))
    report = asyncio.run(replay(Settings(), SourceConfig(id="a", location=str(p)), p, KeywordModel(),
                                max_windows=3))
    assert report.windows == 3


def test_untimestamped_run_never_passes_next_real_time(tmp_path):
    p = tmp_path / "mixed.log"
    p.write_text("2026-12-15 10:00:00,000 a\n" + "x\n" * 10 + "2026-12-15 10:00:01,000 b\n")
    times = [t for t, _ in read_log(p, "m", lines_per_second=5)]
    base = ts("2026-12-15T10:00:00")
    assert times[1] == base + 0.2 and times[5] == base + 1.0 and times[10] == base + 1.0
    assert times == sorted(times)
