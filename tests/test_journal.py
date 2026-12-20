import json
import sys
from pathlib import Path

from log_monitor import journal
from log_monitor.config import SourceConfig
from log_monitor.db import Database
from log_monitor.journal import JournalTailer, cursor_time, format_entry

FAKE = str(Path(__file__).with_name("fake_journalctl.py"))
SEQID = "c534a30b90314e50acce482a036191bc"
T0 = 1_797_776_000.0


def entry(seq, msg, prio=6, ident="switchboard-daemon.sh", pid=42, seqid=SEQID, t=None):
    t = T0 + seq if t is None else t
    us = int(t * 1e6)
    return {
        "__CURSOR": f"s={seqid};i={seq:x};b=boot;m=1;t={us:x};x=0",
        "__REALTIME_TIMESTAMP": str(us), "__SEQNUM": str(seq), "__SEQNUM_ID": seqid,
        "PRIORITY": str(prio), "SYSLOG_IDENTIFIER": ident, "_PID": str(pid), "MESSAGE": msg,
    }


class Journal:
    def __init__(self, tmp_path):
        self.path = tmp_path / "journal.jsonl"
        self.path.write_text("")

    def add(self, *entries):
        with open(self.path, "a") as fh:
            for e in entries:
                fh.write(json.dumps(e) + "\n")

    def calls(self):
        p = Path(str(self.path) + ".calls")
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def tailer(self, start_at="end", cursor=None, clock=lambda: T0 + 100, **kw):
        return JournalTailer("sb", "switchboard.service", "user", start_at, cursor,
                             command=[sys.executable, FAKE, str(self.path)], clock=clock, **kw)


def texts(lines):
    return [l.text.split(": ", 1)[1] for l in lines]


def test_format_entry():
    e = entry(7, "first\nsecond", prio=3)
    assert format_entry(e).endswith(" err switchboard-daemon.sh[42]: first\\nsecond")
    assert format_entry({**e, "MESSAGE": list(b"bin")}).endswith(": bin")
    assert cursor_time(e["__CURSOR"]) == T0 + 7


def test_start_at_end_then_follow_with_ids_and_args(tmp_path):
    j = Journal(tmp_path)
    j.add(entry(1, "old"), entry(2, "older"))
    t = j.tailer()
    assert t.poll() == []
    j.add(entry(3, "Started switchboard.service", ident="systemd", pid=1), entry(4, "boom", prio=3))
    lines = t.poll()
    assert texts(lines) == ["Started switchboard.service", "boom"]
    assert lines[1].evidence_id == "sb:switchboard.service:4"
    assert " err " in lines[1].text
    last = j.calls()[-1]
    assert "--user" in last and ["-u", "switchboard.service"] == last[last.index("-u"):last.index("-u") + 2]
    assert f"--after-cursor={entry(2, '')['__CURSOR']}" in last


def test_start_at_beginning_reads_history(tmp_path):
    j = Journal(tmp_path)
    j.add(entry(1, "a"), entry(2, "b"))
    assert texts(j.tailer(start_at="beginning").poll()) == ["a", "b"]


def test_empty_journal_at_end_uses_since_then_cursor(tmp_path):
    j = Journal(tmp_path)
    t = j.tailer(clock=lambda: T0 + 10)
    assert t.poll() == [] and not t.missing
    assert any(a.startswith("--since=@") for a in j.calls()[-1])
    j.add(entry(5, "too old", t=T0 + 5), entry(11, "new", t=T0 + 11))
    assert texts(t.poll()) == ["new"]


def test_resume_from_committed_cursor(tmp_path):
    j = Journal(tmp_path)
    db = Database(tmp_path / "s.sqlite3")
    j.add(entry(1, "a"), entry(2, "b"), entry(3, "c"))
    t = j.tailer(start_at="beginning")
    lines = t.poll()
    t.commit(db, {lines[1].key: (lines[1].path, lines[1].end)})  # judged a, b
    t2 = j.tailer(cursor=db.journal_cursor("sb"))
    assert texts(t2.poll()) == ["c"]


def test_primed_start_cursor_saved_before_any_window(tmp_path):
    j = Journal(tmp_path)
    db = Database(tmp_path / "s.sqlite3")
    j.add(entry(1, "old"))
    t = j.tailer()
    t.poll()
    t.commit(db, {})
    j.add(entry(2, "while down"))
    assert texts(j.tailer(cursor=db.journal_cursor("sb")).poll()) == ["while down"]


def test_stale_cursor_falls_back_to_its_timestamp(tmp_path):
    j = Journal(tmp_path)
    j.add(entry(50, "after vacuum", t=T0 + 50), entry(60, "later", t=T0 + 60))
    stale = entry(55, "")["__CURSOR"]  # not in the journal any more; t = T0+55
    t = j.tailer(cursor=stale)
    assert texts(t.poll()) == ["later"]
    assert not t.missing


def test_journalctl_failure_marks_missing(tmp_path):
    t = JournalTailer("sb", "x.service", command=["/nonexistent/journalctl"])
    assert t.poll() == [] and t.missing and t.error


def test_backlog_is_read_in_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "MAX_ENTRIES_PER_POLL", 3)
    j = Journal(tmp_path)
    j.add(*[entry(i, f"m{i}") for i in range(1, 8)])
    t = j.tailer(start_at="beginning")
    assert texts(t.poll()) == ["m1", "m2", "m3"]
    assert texts(t.poll()) == ["m4", "m5", "m6"]
    assert texts(t.poll()) == ["m7"]


def test_config_requires_exactly_one_location():
    SourceConfig(id="sb", journal={"unit": "switchboard.service"})
    for bad in ({}, {"location": "/x", "journal": {"unit": "u"}}):
        try:
            SourceConfig(id="sb", **bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")
