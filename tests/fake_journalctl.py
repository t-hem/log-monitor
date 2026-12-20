"""Stand-in for journalctl in tests: serves JSON entries from a JSONL file.

Usage: fake_journalctl.py FIXTURE [journalctl args...]. Understands
--after-cursor, --since=@ts and -n; records each call's args in FIXTURE.calls.
"""
import json
import sys

fixture, args = sys.argv[1], sys.argv[2:]
with open(fixture + ".calls", "a") as fh:
    fh.write(json.dumps(args) + "\n")
entries = [json.loads(l) for l in open(fixture) if l.strip()]
after = since = n = None
for i, a in enumerate(args):
    if a.startswith("--after-cursor="):
        after = a.split("=", 1)[1]
    elif a.startswith("--since=@"):
        since = float(a.split("@", 1)[1])
    elif a == "-n":
        n = int(args[i + 1])
if after is not None:
    idx = [e["__CURSOR"] for e in entries].index(after) if after in [e["__CURSOR"] for e in entries] else None
    if idx is None:
        print("Failed to seek to cursor: Invalid argument", file=sys.stderr)
        sys.exit(1)
    entries = entries[idx + 1:]
if since is not None:
    entries = [e for e in entries if int(e["__REALTIME_TIMESTAMP"]) / 1e6 >= since]
if n is not None:
    entries = entries[-n:] if n else []
for e in entries:
    print(json.dumps(e))
