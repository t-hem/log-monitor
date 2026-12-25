"""Stand-in for ssh in tests: runs the remote journalctl as fake_journalctl.

Usage: fake_ssh.py FIXTURE [ssh options...] TARGET -- "REMOTE COMMAND".
FIXTURE.down present: fail like an unreachable host (exit 255).
FIXTURE.drop_after=N: print N entries, then fail like a dropped link.
Each call's ssh arguments are appended to FIXTURE.ssh_calls.
"""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

fixture, args = sys.argv[1], sys.argv[2:]
with open(fixture + ".ssh_calls", "a") as fh:
    fh.write(json.dumps(args) + "\n")
if os.path.exists(fixture + ".down"):
    print("ssh: connect to host remote port 22: No route to host", file=sys.stderr)
    sys.exit(255)
remote = shlex.split(args[args.index("--") + 1])
assert remote[0] == "journalctl", remote
fake = str(Path(__file__).with_name("fake_journalctl.py"))
out = subprocess.run([sys.executable, fake, fixture, *remote[1:]], capture_output=True, text=True)
drop = Path(fixture + ".drop_after")
if drop.exists():
    n = int(drop.read_text())
    drop.unlink()
    sys.stdout.write("".join(out.stdout.splitlines(keepends=True)[:n]))
    print("Connection to remote closed by remote host.", file=sys.stderr)
    sys.exit(255)
sys.stdout.write(out.stdout)
sys.stderr.write(out.stderr)
sys.exit(out.returncode)
