import shlex
import sys
from pathlib import Path

from log_monitor.journal import JournalTailer
from log_monitor.remote import RemoteHost
from tests.test_journal import Journal, entry, texts

FAKE_SSH = str(Path(__file__).with_name("fake_ssh.py"))


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def remote_tailer(j: Journal, clock, cursor=None, start_at="end", **kw):
    host = RemoteHost("tom-llm-machine", ssh=[sys.executable, FAKE_SSH, str(j.path)], clock=clock,
                      backoff_start=30, backoff_max=300, **kw)
    t = JournalTailer("rb", "relay-bridge.service", "user", start_at, cursor, remote=host)
    return t, host


def down(j, on=True):
    p = Path(str(j.path) + ".down")
    p.touch() if on else p.unlink()


def test_command_has_keepalives_and_quotes_the_cursor():
    h = RemoteHost("llm", "tom@llm", identity_file="~/.ssh/k")
    cmd = h.command(["journalctl", "--after-cursor=s=1;i=2"])
    assert cmd[0] == "ssh" and "BatchMode=yes" in cmd and "ServerAliveInterval=15" in cmd
    assert "-i" in cmd and cmd[cmd.index("-i") + 1].endswith("/.ssh/k")
    assert cmd[-3:-1] == ["tom@llm", "--"]
    assert shlex.split(cmd[-1]) == ["journalctl", "--after-cursor=s=1;i=2"]


def test_remote_follow_resumes_after_outage_without_loss_or_repeats(tmp_path):
    j = Journal(tmp_path)
    clock = Clock()
    j.add(entry(1, "before start"))
    t, host = remote_tailer(j, clock)
    assert t.poll() == [] and not t.missing
    j.add(entry(2, "a"))
    assert texts(t.poll()) == ["a"]

    down(j)
    j.add(entry(3, "written while down"), entry(4, "also while down"))
    assert t.poll() == [] and t.missing and t.unreachable
    assert host.down_since == 1000.0 and "No route" in t.error
    calls = len(j.calls())
    # Inside the backoff no attempt is made at all.
    clock.t += 10
    assert t.poll() == [] and t.missing and len(j.calls()) == calls
    assert "retry in 20s" in t.error

    down(j, False)
    clock.t += 30
    assert texts(t.poll()) == ["written while down", "also while down"]
    assert not t.missing and not t.unreachable and host.down_since is None
    assert t.poll() == []


def test_backoff_doubles_and_is_shared_by_the_hosts_sources(tmp_path):
    j = Journal(tmp_path)
    clock = Clock()
    t1, host = remote_tailer(j, clock, start_at="beginning")
    t2 = JournalTailer("other", "muse.service", "user", "beginning", None, remote=host)
    down(j)
    t1.poll()
    assert host.blocked() == 30
    t2.poll()  # blocked by t1's failure: no ssh run
    assert t2.unreachable and len(open(str(j.path) + ".ssh_calls").readlines()) == 1
    clock.t += 30
    t1.poll()
    assert host.blocked() == 60
    for _ in range(5):
        clock.t += 600
        t1.poll()
    assert host.blocked() == 300


def test_link_dropping_mid_read_keeps_what_arrived_and_resumes_after_it(tmp_path):
    j = Journal(tmp_path)
    clock = Clock()
    t, host = remote_tailer(j, clock, start_at="beginning")
    j.add(*[entry(i, f"m{i}") for i in range(1, 6)])
    Path(str(j.path) + ".drop_after").write_text("2")
    assert texts(t.poll()) == ["m1", "m2"]
    assert t.unreachable and host.failures == 1
    clock.t += 30
    assert texts(t.poll()) == ["m3", "m4", "m5"]


def test_unknown_unit_is_the_source_problem_not_the_host(tmp_path):
    j = Journal(tmp_path)
    t, host = remote_tailer(j, Clock(), cursor="s=gone;i=1")
    j.add(entry(1, "x"))
    t.poll()  # bad cursor falls back to a time read; fine
    assert host.failures == 0 and not t.unreachable


def test_hung_ssh_is_killed_and_counts_as_unreachable(tmp_path):
    hang = tmp_path / "hang.py"
    hang.write_text("import time; time.sleep(30)")
    host = RemoteHost("laptop", ssh=[sys.executable, str(hang)], clock=Clock())
    t = JournalTailer("m", "muse.service", "user", "beginning", None, remote=host, timeout=0.5)
    assert t.poll() == [] and t.unreachable and "no answer within" in t.error



def test_remote_reads_are_spaced_out(tmp_path):
    j = Journal(tmp_path)
    mono = Clock(0.0)
    host = RemoteHost("llm", ssh=[sys.executable, FAKE_SSH, str(j.path)], clock=Clock())
    t = JournalTailer("rb", "relay-bridge.service", "user", "beginning", None, remote=host,
                      min_interval=10, monotonic=mono)
    j.add(entry(1, "a"))
    assert texts(t.poll()) == ["a"]
    j.add(entry(2, "b"))
    mono.t = 5
    assert t.poll() == []  # too soon: no ssh run
    mono.t = 10
    assert texts(t.poll()) == ["b"]
    assert len(open(str(j.path) + ".ssh_calls").readlines()) == 2
