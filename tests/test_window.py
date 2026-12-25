from log_monitor.config import SourceConfig
from log_monitor.tail import Line
from log_monitor.window import TRIGGER_SETTLE_SECONDS, WindowBuilder, cap_lines


def mk(texts, path="/l/a.log", key=(1, 1), start=0, sid="s"):
    out, off = [], start
    for t in texts:
        end = off + len(t) + 1
        out.append(Line(sid, path, key, off, end, t))
        off = end
    return out


def src(**kw):
    return SourceConfig(id="s", location="/l/a.log", **kw)


def test_interval_and_empty_skip():
    b = WindowBuilder(src(interval_seconds=30), now=0)
    assert not b.due(100)  # nothing read: never due
    b.add(mk(["hello"]), 1)
    assert not b.due(29)
    assert b.due(30)
    w = b.take(30)
    assert [l.text for l in w.lines] == ["hello"] and not w.triggered
    assert b.take(31) is None


def test_trigger_evaluates_early_after_settle():
    b = WindowBuilder(src(interval_seconds=60), now=0)
    b.add(mk(["ok", "Traceback (most recent call last):", '  File "x.py"', "ValueError: x"]), 5)
    assert not b.due(5)
    assert b.due(5 + TRIGGER_SETTLE_SECONDS)
    assert b.take(8).triggered


def test_ignored_lines_count_as_read_but_not_shown():
    b = WindowBuilder(src(ignore_patterns=["DEBUG"]), now=0)
    lines = mk(["DEBUG a", "DEBUG b"])
    b.add(lines, 0)
    w = b.take(30)
    assert w.lines == [] and w.ignored == 2
    assert w.ends[(1, 1)] == ("/l/a.log", lines[-1].end)


def test_cap_keeps_triggers_with_context_and_newest():
    lines = mk([f"line {i}" for i in range(100)])
    lines[10] = Line("s", "/l/a.log", (1, 1), lines[10].offset, lines[10].end, "FATAL boom")
    trig = {((1, 1), lines[10].offset)}
    kept, dropped = cap_lines(lines, trig, max_lines=20, max_chars=10**6)
    texts = [l.text for l in kept]
    assert dropped == 80 and len(kept) == 20
    assert "FATAL boom" in texts and "line 11" in texts and "line 20" in texts  # trigger + 10 after
    assert texts[-1] == "line 99"
    assert texts == sorted(texts, key=lambda t: kept[texts.index(t)].offset)  # original order


def test_evidence_ids_unique_across_rotation_in_one_window():
    old = mk(["a"], key=(1, 1))
    new = mk(["b"], key=(1, 2))  # same name, same offset, different inode
    b = WindowBuilder(src(), now=0)
    b.add(old + new, 0)
    ev = b.take(30).evidence()
    assert set(ev) == {"s:a.log@1:0", "s:a.log@2:0"}


def test_merge_keeps_everything_within_cap():
    s = src(max_window_lines=3)
    b = WindowBuilder(s, now=0)
    b.add(mk(["a", "b"]), 0)
    w1 = b.take(30)
    b.add(mk(["c", "d"], start=4), 31)
    w2 = b.take(60)
    m = w1.merge(w2, s)
    assert [l.text for l in m.lines] == ["b", "c", "d"] and m.dropped == 1
    assert m.ends[(1, 1)][1] == w2.ends[(1, 1)][1]


def test_repeats_collapse_to_first_last_and_count():
    texts = []
    for i in range(124):
        texts += [f"2026-11-07 16:06:{i % 60:02d},{i:03d} ERROR Exception on /api/tts-timing/status [GET]",
                  "Traceback (most recent call last):", '  File "app.py", line 1511, in wsgi_app',
                  "sqlite3.ProgrammingError: Cannot operate on a closed database."]
    texts += ["queue depth is 1", "queue depth is 4"]
    b = WindowBuilder(src(), now=0)
    b.add(mk(texts), 0)
    w = b.take(30)
    shown = [l.text for l in w.lines]
    assert len(shown) == 4 * 3 + 2  # each repeated pattern shown 3 times
    assert "queue depth is 1" in shown and "queue depth is 4" in shown  # small numbers are kept apart
    r = {x.sample.split(" ERROR ")[-1]: x for x in w.repeats.values()}
    assert r["Exception on /api/tts-timing/status [GET]"].count == 124
    assert any(x.sample.startswith("sqlite3.ProgrammingError") and x.count == 124 for x in w.repeats.values())


def test_repeat_counts_survive_merge():
    s = src()
    b = WindowBuilder(s, now=0)
    b.add(mk([f"2026-12-15 10:00:{i:02d},000 boom" for i in range(10)]), 0)
    w1 = b.take(30)
    b.add(mk([f"2026-12-15 10:01:{i:02d},000 boom" for i in range(7)], start=1000), 31)
    w2 = b.take(60)
    m = w1.merge(w2, s)
    (rep,) = m.repeats.values()
    assert rep.count == 17 and len(m.lines) == 3


def test_lines_differing_by_id_are_not_collapsed():
    texts = [f"2026-12-15 05:31:{i:02d},259 INFO runtime [event] tts_playback completed utterance_id={i:08x}-774a-4cab-af60-acef5c8a141f"
             for i in range(20)]
    b = WindowBuilder(src(), now=0)
    b.add(mk(texts), 0)
    w = b.take(30)
    assert len(w.lines) == 20 and not w.repeats


def test_window_waits_for_end_of_traceback():
    b = WindowBuilder(src(), now=0)
    b.add(mk(["2026-11-09 16:37:39,001 ERROR Exception on /api/tables/errors [GET]",
              "Traceback (most recent call last):", '  File "flask/app.py", line 1511, in wsgi_app',
              "    response = self.full_dispatch_request()"]), 0)
    assert not b.due(3)  # trigger settled, but the traceback is unfinished
    b.add(mk(["sqlite3.ProgrammingError: Cannot operate on a closed database."], start=100), 3.5)
    assert b.due(3.5)


def test_unfinished_traceback_is_not_held_forever():
    b = WindowBuilder(src(), now=0)
    b.add(mk(["Traceback (most recent call last):", '  File "x.py", line 1, in f']), 0)
    assert not b.due(2.5)
    assert b.due(7.6)
