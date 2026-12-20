"""Following log files (SRC-1, SRC-4).

A ``SourceTailer`` follows every file a source's location matches: one file,
a glob, or a directory (its regular files, not recursive). Files are tracked
by (device, inode), not by name, so:

- a file renamed by rotation keeps its read position, and the lines written
  to it just before the rename are still read (it is drained before the new
  file, so lines stay in order);
- a file that rotates to a name the glob still matches is not read again;
- a file truncated in place (copytruncate) is read again from the start.

Positions are only made durable through ``checkpoint``, which the pipeline
calls after a window has been judged, so a crash re-reads lines that were
never judged instead of losing them. A hash of each file's first bytes is
stored with its position, so a reused inode is not mistaken for the old file.

The tailer is synchronous; the pipeline runs it with ``asyncio.to_thread``.
"""

from __future__ import annotations

import glob
import hashlib
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import BinaryIO

from log_monitor.db import StoredOffset

HEAD_BYTES = 256
READ_CHUNK = 1 << 20  # max bytes read per file per poll
ORPHAN_GRACE_SECONDS = 10.0  # keep draining a rotated-away file this long

FileKey = tuple[int, int]  # (st_dev, st_ino)


@dataclass(frozen=True)
class Line:
    source_id: str
    path: str
    key: FileKey
    offset: int  # byte offset where the line starts
    end: int  # byte offset just past its newline
    text: str

    @property
    def evidence_id(self) -> str:
        return f"{self.source_id}:{os.path.basename(self.path)}:{self.offset}"


@dataclass
class _File:
    key: FileKey
    path: str
    fh: BinaryIO
    pos: int  # bytes turned into lines so far
    committed: int | None = None  # last checkpointed offset
    orphaned_since: float | None = None
    order: int = 0  # discovery order, for stable reading order
    start: int = 0  # where reading began (offset saved before any line is judged)


def resolve_location(location: str) -> list[str]:
    """Paths a location currently matches (regular files only)."""
    loc = os.path.expanduser(location)
    if os.path.isdir(loc):
        candidates = [os.path.join(loc, n) for n in os.listdir(loc)]
    elif glob.has_magic(loc):
        candidates = glob.glob(loc)
    else:
        candidates = [loc]
    out = []
    for p in candidates:
        try:
            if stat.S_ISREG(os.stat(p).st_mode):
                out.append(p)
        except OSError:
            continue
    return sorted(out)


def _head_hash(fh: BinaryIO, length: int) -> str:
    data = os.pread(fh.fileno(), length, 0) if length else b""
    return hashlib.sha1(data).hexdigest()


def _start_after_last_newline(fh: BinaryIO, size: int) -> int:
    """Position just past the last complete line, so starting "at the end"
    never yields the tail of a half-written line as if it were whole."""
    pos = size
    step = 4096
    while pos > 0:
        lo = max(0, pos - step)
        chunk = os.pread(fh.fileno(), pos - lo, lo)
        idx = chunk.rfind(b"\n")
        if idx != -1:
            return lo + idx + 1
        pos = lo
    return 0


@dataclass
class SourceTailer:
    source_id: str
    location: str
    start_at: str = "end"
    stored: list[StoredOffset] = field(default_factory=list)
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        self._files: dict[FileKey, _File] = {}
        self._stored = {(o.dev, o.inode): o for o in self.stored}
        self._first_poll = True
        self._counter = 0
        self._forget: list[FileKey] = []
        self._lock = threading.Lock()
        self.missing = False  # location currently matches nothing (REL-3)

    # -- public ------------------------------------------------------------

    def poll(self) -> list[Line]:
        """Read every complete new line, rotated-away files first."""
        with self._lock:
            self._scan()
            self._first_poll = False
            lines: list[Line] = []
            ordered = sorted(
                self._files.values(),
                key=lambda f: (f.orphaned_since is None, f.order),
            )
            now = self.clock()
            for f in ordered:
                lines.extend(self._read(f, final=False))
                if f.orphaned_since is not None and now - f.orphaned_since >= ORPHAN_GRACE_SECONDS:
                    lines.extend(self._read(f, final=True))
                    f.fh.close()
                    del self._files[f.key]
                    self._forget.append(f.key)
            return lines

    def checkpoint(self, ends: dict[FileKey, tuple[str, int]]) -> tuple[list[StoredOffset], list[FileKey]]:
        """Offsets to persist once lines up to ``ends`` have been judged,
        plus files that are gone and whose stored offsets can be dropped.

        Files tracked but not in ``ends`` are included with their starting
        position the first time, so a restart resumes rather than re-skipping.
        """
        with self._lock:
            out: list[StoredOffset] = []
            for key, f in self._files.items():
                if key in ends:
                    new = max(ends[key][1], f.committed or 0)
                elif f.committed is None:
                    new = f.start
                else:
                    continue
                if new == f.committed:
                    continue
                head_len = min(HEAD_BYTES, new)
                try:
                    head = _head_hash(f.fh, head_len)
                except (OSError, ValueError):
                    continue
                f.committed = new
                out.append(StoredOffset(self.source_id, key[0], key[1], f.path, new, head_len, head))
            forget, self._forget = self._forget, []
            # A file closed in this same poll may still have judged lines in
            # ``ends``; dropping its row is still right because it is gone.
            return out, forget

    def commit(self, db, ends: dict[FileKey, tuple[str, int]]) -> None:
        """Checkpoint and persist (both tailers offer this)."""
        offsets, forget = self.checkpoint(ends)
        db.save_offsets(offsets)
        for dev, ino in forget:
            db.forget_offset(self.source_id, dev, ino)

    def close(self) -> None:
        with self._lock:
            for f in self._files.values():
                f.fh.close()
            self._files.clear()

    @property
    def tracked_paths(self) -> list[str]:
        with self._lock:
            return [f.path for f in self._files.values()]

    # -- internals ---------------------------------------------------------

    def _scan(self) -> None:
        current: dict[FileKey, str] = {}
        for p in resolve_location(self.location):
            try:
                st = os.stat(p)
            except OSError:
                continue
            current[(st.st_dev, st.st_ino)] = p
        self.missing = not current

        now = self.clock()
        for key, f in self._files.items():
            if key in current:
                f.path = current[key]
                f.orphaned_since = None
            elif f.orphaned_since is None:
                f.orphaned_since = now

        for key, path in current.items():
            f = self._files.get(key)
            if f is None:
                self._track(key, path)
            else:
                self._check_truncation(f)

    def _track(self, key: FileKey, path: str) -> None:
        try:
            fh = open(path, "rb")
        except OSError:
            return
        st = os.fstat(fh.fileno())
        if (st.st_dev, st.st_ino) != key:  # replaced between stat and open
            fh.close()
            return
        size = st.st_size
        start = 0
        stored = self._stored.pop(key, None)
        if stored is not None:
            # Known file: resume, unless its start no longer matches (inode
            # reused or rewritten), in which case it is a new file.
            if stored.offset <= size and _head_hash(fh, stored.head_len) == stored.head_hash:
                start = stored.offset
        elif self._first_poll and self.start_at == "end":
            start = _start_after_last_newline(fh, size)
        self._counter += 1
        f = _File(key=key, path=path, fh=fh, pos=start, order=self._counter, start=start)
        if stored is not None and start == stored.offset:
            f.committed = stored.offset
        self._files[key] = f

    def _check_truncation(self, f: _File) -> None:
        try:
            size = os.fstat(f.fh.fileno()).st_size
        except OSError:
            return
        if size < f.pos:
            f.pos = 0
            f.committed = None
            f.start = 0

    def _read(self, f: _File, *, final: bool) -> list[Line]:
        out: list[Line] = []
        while True:
            try:
                data = os.pread(f.fh.fileno(), READ_CHUNK, f.pos)
            except OSError:
                return out
            if not data:
                return out
            consumed = 0
            while True:
                nl = data.find(b"\n", consumed)
                if nl == -1:
                    break
                out.append(self._line(f, f.pos + consumed, f.pos + nl + 1, data[consumed:nl]))
                consumed = nl + 1
            rest = len(data) - consumed
            if rest and (final or (consumed == 0 and len(data) == READ_CHUNK)):
                # A file that is finished, or one line longer than a chunk:
                # emit what there is rather than waiting forever.
                out.append(self._line(f, f.pos + consumed, f.pos + len(data), data[consumed:]))
                consumed = len(data)
            f.pos += consumed
            if consumed == 0 or len(data) < READ_CHUNK:
                return out

    def _line(self, f: _File, start: int, end: int, raw: bytes) -> Line:
        text = raw.decode("utf-8", errors="replace").rstrip("\r")
        return Line(self.source_id, f.path, f.key, start, end, text)

