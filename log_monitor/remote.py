"""Reading journals on other machines over SSH (SRC-6).

A remote journal source runs the same ``journalctl -o json --after-cursor``
command as a local one, through ``ssh``. Each poll is one short command, not
a long-lived stream, so recovering from a dropped connection needs nothing
special: the next poll that gets through starts after the last cursor read,
and the journal on the remote machine kept everything written meanwhile.
Nothing is lost and nothing is read twice (the cursor is only made durable
once the lines are judged, as for local sources).

What this module adds:

- the ssh command line, with keepalives and a connect timeout, so a dead
  link fails in seconds instead of hanging a poll (plus a hard timeout per
  poll in the tailer, in case ssh itself hangs);
- ``RemoteHost``: one per machine, shared by all its sources. A connection
  failure (ssh exit status 255) backs every source on that machine off
  exponentially, so an offline laptop costs one quick attempt per backoff
  period, not one per source per poll. A failure of journalctl itself
  (unknown unit, permission) is the source's own problem and does not back
  the host off;
- ``down_since`` for the watchdog's "host unreachable" alert.

Remote command words are quoted for the remote shell; cursors contain ``;``.

Access: the monitor only ever sends ``journalctl`` reads, but over Tailscale
SSH (as on Tom's machines) the connection is authorised by the tailnet
policy as a whole user, so an ``authorized_keys`` forced command can't limit
it to reads.
"""

from __future__ import annotations

import os
import shlex
import threading
import time
from collections.abc import Callable, Sequence

SSH_FAILED = 255  # ssh's own exit status: could not connect, or the link dropped


class RemoteHost:
    def __init__(
        self,
        name: str,
        target: str = "",
        *,
        connect_timeout: int = 10,
        keepalive_interval: int = 15,
        keepalive_count: int = 3,
        identity_file: str = "",
        backoff_start: float = 30.0,
        backoff_max: float = 300.0,
        ssh: Sequence[str] = ("ssh",),
        clock: Callable[[], float] = time.time,
    ):
        self.name = name
        self.target = target or name
        self.connect_timeout = connect_timeout
        self.keepalive_interval = keepalive_interval
        self.keepalive_count = keepalive_count
        self.identity_file = os.path.expanduser(identity_file) if identity_file else ""
        self.backoff_start = backoff_start
        self.backoff_max = backoff_max
        self.ssh = list(ssh)
        self.clock = clock
        self._lock = threading.Lock()
        self.failures = 0
        self.next_try = 0.0
        self.down_since: float | None = None
        self.last_error: str | None = None

    def command(self, remote_args: Sequence[str]) -> list[str]:
        opts = [
            "-o", "BatchMode=yes",  # never prompt for a password or host key
            "-o", f"ConnectTimeout={self.connect_timeout}",
            "-o", f"ServerAliveInterval={self.keepalive_interval}",
            "-o", f"ServerAliveCountMax={self.keepalive_count}",
            "-o", "LogLevel=ERROR",
        ]
        if self.identity_file:
            opts += ["-i", self.identity_file, "-o", "IdentitiesOnly=yes"]
        return [*self.ssh, *opts, self.target, "--", shlex.join(remote_args)]

    def blocked(self) -> float:
        """Seconds until the next attempt is allowed (0 = go ahead)."""
        with self._lock:
            return max(0.0, self.next_try - self.clock())

    def ok(self) -> bool:
        """Record a successful connection. True if the host was down."""
        with self._lock:
            was_down = self.down_since is not None
            self.failures = 0
            self.next_try = 0.0
            self.down_since = None
            self.last_error = None
            return was_down

    def failed(self, error: str) -> float:
        """Record a connection failure; returns the backoff in seconds."""
        with self._lock:
            now = self.clock()
            if self.down_since is None:
                self.down_since = now
            self.failures += 1
            delay = min(self.backoff_max, self.backoff_start * 2 ** (self.failures - 1))
            self.next_try = now + delay
            self.last_error = error.strip()[:300] or "ssh failed"
            return delay

