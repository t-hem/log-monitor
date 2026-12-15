import os

from log_monitor.db import Database
from log_monitor.tail import ORPHAN_GRACE_SECONDS, SourceTailer


def append(path, text):
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


def texts(lines):
    return [l.text for l in lines]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_start_at_end_skips_existing_then_follows(tmp_path):
    log = tmp_path / "a.log"
    append(log, "old 1\nold 2\n")
    t = SourceTailer("s", str(log), "end")
    assert t.poll() == []
    append(log, "new 1\nnew 2\n")
    assert texts(t.poll()) == ["new 1", "new 2"]


def test_start_at_end_does_not_emit_half_line_tail(tmp_path):
    log = tmp_path / "a.log"
    append(log, "old 1\nhalf wri")
    t = SourceTailer("s", str(log), "end")
    assert t.poll() == []
    append(log, "tten\nnext\n")
    assert texts(t.poll()) == ["half writ" + "ten", "next"]


def test_start_at_beginning_and_partial_lines(tmp_path):
    log = tmp_path / "a.log"
    append(log, "one\ntw")
    t = SourceTailer("s", str(log), "beginning")
    assert texts(t.poll()) == ["one"]
    append(log, "o\r\n")
    lines = t.poll()
    assert texts(lines) == ["two"]
    assert lines[0].offset == 4 and lines[0].end == 9
    assert lines[0].evidence_id == "s:a.log:4"


def test_rename_rotation_drains_old_file_first(tmp_path):
    log = tmp_path / "app.log"
    append(log, "")
    clock = Clock()
    t = SourceTailer("s", str(log), "end", clock=clock)
    t.poll()
    append(log, "a1\n")
    os.rename(log, tmp_path / "app.log.1")
    append(tmp_path / "app.log.1", "a2 late write\n")  # writer not reopened yet
    append(log, "b1\n")
    assert texts(t.poll()) == ["a1", "a2 late write", "b1"]
    append(tmp_path / "app.log.1", "a3\n")
    append(log, "b2\n")
    assert texts(t.poll()) == ["a3", "b2"]
    clock.t += ORPHAN_GRACE_SECONDS + 1
    append(tmp_path / "app.log.1", "a4 unterminated")
    assert texts(t.poll()) == ["a4 unterminated"]  # final drain, then closed
    assert t.tracked_paths == [str(log)]


def test_rotation_to_name_still_matching_glob_is_not_reread(tmp_path):
    log = tmp_path / "tts.log"
    append(log, "x\n")
    t = SourceTailer("s", str(tmp_path / "tts*.log"), "beginning")
    assert texts(t.poll()) == ["x"]
    os.rename(log, tmp_path / "tts-2026.log")
    append(log, "y\n")
    assert texts(t.poll()) == ["y"]


def test_copytruncate_rereads_from_start(tmp_path):
    log = tmp_path / "a.log"
    append(log, "one\ntwo\n")
    t = SourceTailer("s", str(log), "beginning")
    assert texts(t.poll()) == ["one", "two"]
    with open(log, "w"):
        pass
    append(log, "z\n")
    assert texts(t.poll()) == ["z"]


def test_directory_location_picks_up_new_files_from_start(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    append(d / "a.log", "existing\n")
    t = SourceTailer("s", str(d), "end")
    assert t.poll() == []
    append(d / "b.log", "b first\n")
    append(d / "a.log", "a more\n")
    assert sorted(texts(t.poll())) == ["a more", "b first"]


def test_missing_location_is_reported_then_found(tmp_path):
    log = tmp_path / "later.log"
    t = SourceTailer("s", str(log), "end")
    assert t.poll() == [] and t.missing
    append(log, "hello\n")
    assert texts(t.poll()) == ["hello"]  # appeared after start: read from the beginning
    assert not t.missing


def test_resume_from_checkpoint_rereads_only_unjudged_lines(tmp_path):
    log = tmp_path / "a.log"
    db = Database(tmp_path / "state.sqlite3")
    append(log, "one\ntwo\nthree\n")
    t = SourceTailer("s", str(log), "beginning")
    lines = t.poll()
    judged = lines[:2]
    offsets, _ = t.checkpoint({judged[-1].key: (str(log), judged[-1].end)})
    db.save_offsets(offsets)
    t.close()

    t2 = SourceTailer("s", str(log), "end", db.offsets_for("s"))
    assert texts(t2.poll()) == ["three"]


def test_start_offsets_saved_before_any_window(tmp_path):
    log = tmp_path / "a.log"
    db = Database(tmp_path / "state.sqlite3")
    append(log, "old\n")
    t = SourceTailer("s", str(log), "end")
    t.poll()
    db.save_offsets(t.checkpoint({})[0])
    t.close()
    append(log, "written while down\n")
    t2 = SourceTailer("s", str(log), "end", db.offsets_for("s"))
    assert texts(t2.poll()) == ["written while down"]


def test_stored_offset_ignored_when_file_was_replaced(tmp_path):
    log = tmp_path / "a.log"
    db = Database(tmp_path / "state.sqlite3")
    append(log, "aaaa\nbbbb\n")
    t = SourceTailer("s", str(log), "beginning")
    lines = t.poll()
    db.save_offsets(t.checkpoint({lines[-1].key: (str(log), lines[-1].end)})[0])
    t.close()
    # Same inode, different content of at least the same length: the head
    # hash no longer matches, so the file is read from the start.
    with open(log, "r+") as fh:
        fh.write("XXXX\nYYYY\nZZZZ\n")
    t2 = SourceTailer("s", str(log), "end", db.offsets_for("s"))
    assert texts(t2.poll()) == ["XXXX", "YYYY", "ZZZZ"]
