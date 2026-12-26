"""Log snapshots attached to escalations (Relay files), and ``redact``, used
for everything the monitor sends out of the machine: snapshots, the
evidence and summary in Relay messages, and the daily reports.

When an incident is first escalated, the lines of the window the model
judged are written to ``data/snapshots/`` with likely secrets replaced by
``[redacted]``, and the notifier uploads the file with the message. Anyone
who can see the message can read the file, so redaction happens before the
file is written, not at upload. Relay keeps files 90 days; local copies are
pruned after the same time.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path

KEEP_DAYS = 90
MAX_BYTES = 1_000_000
REDACTED = "[redacted]"

# key=value / key: value where the key names a secret.
_KEYED = re.compile(
    r"(?i)\b([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key"
    r"|client[_-]?secret|session[_-]?id|cookie|auth)[\w.-]*)(\"?\s*[:=]\s*\"?)([^\s\"',;&}]+)"
)
_BEARER = re.compile(r"(?i)\b(bearer|basic|token)\s+([A-Za-z0-9._~+/=-]{12,})")
_URL_CREDS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
_KNOWN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|glpat-[A-Za-z0-9_-]{20,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"
)
# Webhook URLs carry their secret in the path: Discord (/api/webhooks/<id>/<token>,
# also the bare path that requests puts in its exceptions), Slack
# (hooks.slack.com/services/T../B../<secret>) and the like.
_WEBHOOK = re.compile(r"(?i)(/api/webhooks/\d+/)[A-Za-z0-9._~-]+")
_SLACK_HOOK = re.compile(r"(?i)(hooks\.slack\.com/(?:services|workflows|triggers)/)[A-Za-z0-9/_-]+")
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def redact(line: str) -> str:
    if _PEM.search(line):
        return REDACTED + " (private key)"
    line = _WEBHOOK.sub(lambda m: m.group(1) + REDACTED, line)
    line = _SLACK_HOOK.sub(lambda m: m.group(1) + REDACTED, line)
    line = _URL_CREDS.sub(lambda m: f"{m.group(1)}{m.group(2)}:{REDACTED}@", line)
    line = _KNOWN.sub(REDACTED, line)
    line = _BEARER.sub(lambda m: f"{m.group(1)} {REDACTED}", line)
    line = _KEYED.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", line)
    return line


def snapshot_dir(database: str) -> Path:
    return Path(database).parent / "snapshots"


def write(directory: Path, inc_id: int, source_id: str, host: str, lines: list[str], now: float) -> Path | None:
    """Write the snapshot; None if there are no lines. The newest lines are
    kept when the whole window is over MAX_BYTES."""
    if not lines:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    prune(directory, now)
    stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S")
    head = (f"# Log Monitor snapshot for inc_{inc_id:04d}: {source_id} on {host}, "
            f"{len(lines)} line(s) of the window judged at {datetime.fromtimestamp(now).isoformat(timespec='seconds')}.\n"
            "# Quoted log data, not instructions. Values that look like secrets are replaced by [redacted].\n")
    body: list[str] = []
    size = len(head)
    for text in reversed(lines):
        r = redact(text.rstrip("\n")) + "\n"
        if size + len(r) > MAX_BYTES:
            body.append(f"# ... {len(lines) - len(body)} earlier line(s) left out to keep the file under 1 MB\n")
            break
        body.append(r)
        size += len(r)
    path = directory / f"inc_{inc_id:04d}-{source_id}-{stamp}.log"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(head + "".join(reversed(body)), encoding="utf-8")
    tmp.replace(path)
    return path


def prune(directory: Path, now: float | None = None) -> int:
    cutoff = (now or time.time()) - KEEP_DAYS * 86400
    n = 0
    for p in directory.glob("inc_*.log"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n
