#!/usr/bin/env python3
"""Watchdog for log-monitor: a dead monitor can't report its own death.

Runs on its own every few minutes (deploy/log-monitor-watchdog.timer), with
the system Python and the standard library only: it imports nothing from
the monitor, so a broken deploy or virtualenv doesn't take it down too.

It checks that the service is running and not restarting in a loop, that
the monitor's heartbeat is fresh, that windows are still being judged, that
Relay messages aren't stuck, that yesterday's daily reports went out, and
that the other machines read over ssh are reachable (an outage past the
host's ``unavailable_alert_minutes`` is posted once, then its recovery).
Problems are posted to Relay (as the monitor's own agent, through Relay's
HTTP endpoint) tagging whoever looks after the monitor; each problem is
repeated at most every few hours while it lasts, and a recovery is posted
once it clears. If Relay itself can't be reached, the problem goes to the
journal and the run exits with an error.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

HEARTBEAT_STALE = 180  # seconds
MODEL_DOWN = 15 * 60
STALL = 30 * 60
OUTBOX_STUCK = 30 * 60
REPEAT_EVERY = 6 * 3600
NO_REPEAT = ("unreachable:",)
RESTARTS_PER_RUN = 3  # more restarts than this between two runs = restart loop
REPORT_GRACE = 60 * 60  # after reports.at


def read_secrets(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def systemctl(*args: str) -> str:
    try:
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=20)
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return f"error: {exc}"


def query(db: sqlite3.Connection, sql: str, args=()) -> list[sqlite3.Row]:
    try:
        return db.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []  # table not there yet (older monitor) or db busy: treated as no data


def check(db: sqlite3.Connection | None, now: float, service_state: str, restarts: int | None,
          last_restarts: int | None, report_at: str) -> dict[str, str]:
    """Problems now, keyed so the same problem is recognised next run."""
    problems: dict[str, str] = {}
    if service_state != "active":
        problems["service"] = f"log-monitor.service is {service_state or 'unknown'}"
    if restarts is not None and last_restarts is not None and restarts - last_restarts > RESTARTS_PER_RUN:
        problems["restart_loop"] = f"log-monitor.service restarted {restarts - last_restarts} times since the last check"
    if db is None:
        problems["database"] = "the monitor's database can't be opened"
        return problems
    if service_state != "active":
        return problems  # the rest would only repeat that it is down

    hb = query(db, "SELECT value, updated_at FROM monitor_state WHERE key = 'heartbeat'")
    if not hb:
        problems["heartbeat"] = "the monitor has never written a heartbeat"
        return problems
    age = now - hb[0]["updated_at"]
    if age > HEARTBEAT_STALE:
        problems["heartbeat"] = f"no heartbeat for {age / 60:.0f} minutes (the process may be hung)"
        return problems
    try:
        state = json.loads(hb[0]["value"])
    except json.JSONDecodeError:
        state = {}
    down = state.get("model_down_since")
    if down and now - down > MODEL_DOWN:
        problems["model"] = f"the model has been unavailable for {(now - down) / 60:.0f} minutes"
    started = state.get("started_at") or now
    down_hosts: dict[str, list[tuple[str, float]]] = {}
    for sid, h in (state.get("sources") or {}).items():
        if h.get("missing") and h.get("unreachable") and h.get("host"):
            limit = h.get("unavailable_alert_minutes")
            since = h.get("missing_since") or now
            if limit and now - since >= limit * 60:
                down_hosts.setdefault(h["host"], []).append((sid, since))
        if h.get("missing"):
            continue  # the monitor reports unreadable sources itself (daily report)
        if "waiting_since" in h:
            # Lines the monitor read but has not judged yet, and since when.
            # A quiet source whose first new line arrived just before this
            # check is not stalled.
            waiting = h["waiting_since"]
            if waiting and now - waiting > STALL:
                problems[f"stalled:{sid}"] = (f"{sid} has lines read {(now - waiting) / 60:.0f} minutes ago"
                                              " that have not been judged yet")
            continue
        # Heartbeats from before waiting_since was added.
        last_line, last_eval = h.get("last_line_at"), h.get("last_evaluation_at")
        if last_line and now - last_line < STALL and now - started > STALL:
            if not last_eval or now - last_eval > STALL:
                when = (f"its last window was judged {(now - last_eval) / 60:.0f} minutes ago" if last_eval
                        else f"none have been judged since the monitor started {(now - started) / 60:.0f} minutes ago")
                problems[f"stalled:{sid}"] = f"{sid} has new lines, but {when}"

    for host, srcs in sorted(down_hosts.items()):
        since = min(t for _, t in srcs)
        problems[f"unreachable:{host}"] = (
            f"{host} has been unreachable over ssh since {datetime.fromtimestamp(since):%H:%M}"
            f" ({(now - since) / 60:.0f} minutes); not reading: {', '.join(sorted(s for s, _ in srcs))}."
            " Its journal keeps the lines, and they will be read when it is back")

    stuck = query(db, "SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM outbox"
                      " WHERE sent_at IS NULL AND refused_at IS NULL AND created_at < ?", (now - OUTBOX_STUCK,))
    if stuck and stuck[0]["n"]:
        problems["outbox"] = (f"{stuck[0]['n']} Relay message(s) unsent, the oldest from "
                              f"{datetime.fromtimestamp(stuck[0]['oldest']):%H:%M}")

    t = datetime.fromtimestamp(now)
    h, m = (int(x) for x in report_at.split(":"))
    due = t.replace(hour=h, minute=m, second=0, microsecond=0).timestamp() + REPORT_GRACE
    if now >= due:
        day = (t - timedelta(days=1)).strftime("%Y-%m-%d")
        rows = query(db, "SELECT app, posted_at, last_error FROM daily_reports WHERE day = ?", (day,))
        start = datetime.strptime(day, "%Y-%m-%d").timestamp()
        end = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).timestamp()
        ran = query(db, "SELECT 1 AS x FROM coverage_minutes WHERE minute >= ? AND minute < ? LIMIT 1",
                    (int(start // 60), int(end // 60)))
        if not rows and not ran:
            pass  # the monitor wasn't running that day, so no reports are due (as in report.py)
        elif not rows:
            problems["reports"] = f"no daily reports were written for {day}"
        else:
            unposted = [r["app"] for r in rows if not r["posted_at"]]
            if unposted:
                err = next((r["last_error"] for r in rows if not r["posted_at"] and r["last_error"]), "")
                problems["reports"] = (f"daily reports for {day} not posted: {', '.join(unposted)}"
                                       + (f" ({err[:200]})" if err else ""))
    return problems


def post(url: str, token: str, channel: str, message: str) -> None:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "post_to_channel", "arguments": {"channel": channel, "message": message}}})
    req = urllib.request.Request(url.rstrip("/") + "/mcp", data=body.encode(), method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        text = resp.read().decode("utf-8", "replace")
    if text.lstrip().startswith("data:"):  # an event-stream answer
        text = "".join(line[5:] for line in text.splitlines() if line.startswith("data:"))
    result = json.loads(text)
    if result.get("error") or (result.get("result") or {}).get("isError"):
        raise RuntimeError(f"Relay refused the post: {text[:300]}")


def decide(problems: dict[str, str], state: dict, now: float) -> tuple[list[str], list[str], dict]:
    """(problems to announce, keys that recovered, new alert state)."""
    alerts: dict[str, float] = dict(state.get("alerts") or {})
    # An unreachable machine is said once per outage (then "recovered"): an
    # offline laptop is normal and needs no reminder every few hours.
    announce = [k for k in problems
                if ((k not in alerts) if k.startswith(NO_REPEAT) else now - alerts.get(k, 0) >= REPEAT_EVERY)]
    recovered = [k for k in alerts if k not in problems]
    new = {k: (now if k in announce else alerts[k]) for k in problems if k in announce or k in alerts}
    return announce, recovered, new


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", type=Path, default=Path(__file__).resolve().parent.parent,
                    help="log-monitor checkout (holds data/ and .env.secrets)")
    ap.add_argument("--db", default="data/log-monitor.sqlite3")
    ap.add_argument("--relay-url", default="http://127.0.0.1:7788")
    ap.add_argument("--token-env", default="RELAY_TOKEN")
    ap.add_argument("--channel", default="#general")
    ap.add_argument("--mention", action="append", default=[],
                    help="@username to tag (repeatable; default: the comma-separated "
                         "LOG_MONITOR_WATCHDOG_MENTION environment variable)")
    ap.add_argument("--report-at", default="00:10")
    ap.add_argument("--dry-run", action="store_true", help="print instead of posting")
    args = ap.parse_args(argv)
    mentions = args.mention or [m.strip().lstrip("@") for m in os.environ.get("LOG_MONITOR_WATCHDOG_MENTION", "").split(",") if m.strip()]
    now = time.time()
    state_path = args.dir / "data" / "watchdog-state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}

    service_state = systemctl("is-active", "log-monitor.service")
    nr = systemctl("show", "-p", "NRestarts", "--value", "log-monitor.service")
    restarts = int(nr) if nr.isdigit() else None
    db_path = Path(args.db) if os.path.isabs(args.db) else args.dir / args.db
    db = None
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.Error:
        db = None
    problems = check(db, now, service_state, restarts, state.get("restarts"), args.report_at)
    announce, recovered, alerts = decide(problems, state, now)

    lines = []
    host = socket.gethostname()
    if announce:
        lines += [f"- {problems[k]}" for k in announce]
    if recovered:
        lines += [f"- recovered: {(state.get('alerts_text') or {}).get(k, k)}" for k in recovered]
    ok = True
    if lines:
        head = "".join(f"@{m} " for m in mentions) + f"— log-monitor watchdog on {host}"
        message = head + "\n" + "\n".join(lines)
        if args.dry_run:
            print(message)
        else:
            token = os.environ.get(args.token_env) or read_secrets(args.dir / ".env.secrets").get(args.token_env, "")
            try:
                if not token:
                    raise RuntimeError(f"{args.token_env} not set")
                post(args.relay_url, token, args.channel, message)
            except Exception as exc:  # noqa: BLE001 - anything here means the alert didn't go out
                print(f"watchdog could not post to Relay ({exc}); problems:\n{message}", file=sys.stderr)
                ok = False
    if ok:
        state = {"alerts": alerts, "restarts": restarts,
                 "alerts_text": {k: problems.get(k, (state.get("alerts_text") or {}).get(k, k)) for k in alerts},
                 "checked_at": now}
    else:
        state["restarts"] = restarts
    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=1), encoding="utf-8")
    if problems and not lines:
        print("still failing (already reported): " + "; ".join(problems.values()))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
