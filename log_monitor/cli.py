"""Command line: ``log-monitor run``, ``check-model``, ``replay``, ``incidents``,
``test-report``, ``report`` and ``ui``. The watchdog is separate (watchdog.py)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import tempfile
from pathlib import Path

from log_monitor.analysis import AnalysisResult, analyse
from log_monitor.config import SourceConfig, load_settings
from log_monitor.db import Database
from log_monitor.model import ModelError, make_client
from log_monitor.pipeline import Monitor
from log_monitor.tail import SourceTailer
from log_monitor.window import Window, WindowBuilder

log = logging.getLogger("log_monitor")


def _print_result(src: SourceConfig, window: Window, r: AnalysisResult) -> None:
    trig = " (triggered)" if window.triggered else ""
    if r.status != "ok":
        log.warning("%s: %d lines%s -> %s: %s", src.id, len(window.lines), trig, r.status, r.error)
        return
    log.info("%s: %d lines%s -> %s in %d ms (%s)", src.id, len(window.lines), trig,
             r.window_status, r.latency_ms, r.model)
    evidence = window.evidence()
    evidence.update(r.cited)  # streaming findings may cite lines from earlier turns
    for f in r.findings:
        log.info("  [%s/%s] %s: %s", f.severity, f.category, f.incident_key, f.observation)
        for eid in f.evidence_ids:
            line = evidence.get(eid)
            log.info("      %s | %s", eid, line.text[:200] if line is not None else "(not in this window)")
    for rej in r.rejected:
        log.info("  dropped finding %s: %s", rej["incident_key"], rej["rejected_because"])


async def _run(config: Path) -> int:
    settings = load_settings(config)
    if not [s for s in settings.sources if not s.paused]:
        log.error("no active sources in %s", config)
        return 2
    try:
        client = make_client(settings.model)
    except ModelError as exc:
        log.error("%s", exc)
        return 2
    db = Database(settings.database)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        if settings.notifier.type == "relay":
            return await _run_with_relay(settings, db, client, stop, config)
        monitor = Monitor(settings, db, client, on_result=_print_result, config_path=config)
        log.info("watching %d sources with %s (shadow mode: escalations are only logged)",
                 len(monitor.sources), client.name)
        await monitor.run(stop)
        return 0
    finally:
        await client.aclose()
        db.close()


async def _run_with_relay(settings, db, client, stop: asyncio.Event, config: Path | None = None) -> int:
    import os
    import socket

    try:
        from relay_client import RelayAuthError, RelayClient, RelayReplaced
    except ImportError:
        log.error("notifier type relay needs the relay-client package (see README)")
        return 2
    from log_monitor.relay import Contacts, RelayNotifier
    from log_monitor.wakes import UpdatePolicy, take_turn

    cfg = settings.notifier
    token = os.environ.get(cfg.token_env, "")
    if not cfg.url or not token:
        log.error("notifier.url and %s (environment or .env.secrets) are required for Relay", cfg.token_env)
        return 2
    policy = UpdatePolicy(frozenset(cfg.allowed_senders))
    if not cfg.allowed_senders:
        log.warning("notifier.allowed_senders is empty: any Relay agent can resolve or mute incidents")
    async with RelayClient(cfg.url, token, model=settings.model.model, host=socket.gethostname()) as relay:
        log.info("online in Relay as @%s", (relay.identity or {}).get("username"))
        monitor = Monitor(settings, db, client, on_result=_print_result, config_path=config,
                          notifier=RelayNotifier(relay, cfg.default_target,
                                                 (relay.identity or {}).get("username"),
                                                 Contacts(relay, cfg.relay_applications)))

        async def wake_loop() -> None:
            try:
                async for wake in relay.wakes():
                    done = await take_turn(relay, client, monitor.incidents, wake, settings.model.default_slot, policy)
                    log.info("wake %s handled: %s", wake.id, (done or "")[:200])
            except (RelayAuthError, RelayReplaced) as exc:
                log.error("Relay stopped this agent: %s", exc)
                stop.set()

        wakes_task = asyncio.create_task(wake_loop(), name="relay-wakes")
        try:
            await monitor.run(stop)
        finally:
            wakes_task.cancel()
            await asyncio.gather(wakes_task, return_exceptions=True)
    return 0


SAMPLE_LOG = """\
2026-12-14 20:01:10 INFO tts: generated 1840 ms audio
2026-12-14 20:01:12 INFO tts: generated 0 ms audio
2026-12-14 20:01:12 WARNING playback: empty buffer, skipping utterance
2026-12-14 20:01:31 INFO tts: generated 0 ms audio
2026-12-14 20:01:31 WARNING playback: empty buffer, skipping utterance
2026-12-14 20:01:52 INFO tts: generated 0 ms audio
2026-12-14 20:01:52 WARNING playback: empty buffer, skipping utterance
"""


async def _check_model(config: Path, log_file: Path | None) -> int:
    """Send one window to the configured model and print the result."""
    settings = load_settings(config)
    try:
        client = make_client(settings.model)
    except ModelError as exc:
        log.error("%s", exc)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        path = log_file
        if path is None:
            path = Path(tmp) / "tts.log"
            path.write_text(SAMPLE_LOG, encoding="utf-8")
        src = SourceConfig(
            id="check", location=str(path), start_at="beginning",
            model_slot=settings.model.default_slot,
            instructions="TTS service. Normal: one 'generated N ms audio' line per utterance "
                         "with N > 0. 0 ms audio is a failure even at INFO level.",
        )
        tailer = SourceTailer(src.id, src.location, "beginning")
        builder = WindowBuilder(src, 0.0)
        builder.add(tailer.poll(), 0.0)
        tailer.close()
        window = builder.take(0.0)
        if window is None or not window.lines:
            log.error("no lines to send")
            return 2
        try:
            result = await analyse(client, src, window)
        finally:
            await client.aclose()
    _print_result(src, window, result)
    if result.raw_output:
        print(json.dumps(json.loads(result.raw_output), indent=2) if result.status == "ok"
              else result.raw_output)
    return 0 if result.status == "ok" else 1


async def _replay(config: Path, args) -> int:
    from log_monitor.replay import format_report, replay

    settings = load_settings(config)
    if args.source:
        matches = [s for s in settings.sources if s.id == args.source]
        if not matches:
            log.error("no source %r in %s", args.source, config)
            return 2
        src = matches[0].model_copy()
    else:
        src = SourceConfig(id=args.log.stem.replace(":", "_") or "replay", location=str(args.log),
                           model_slot=settings.model.default_slot)
    if args.instructions:
        src = src.model_copy(update={"instructions": Path(args.instructions).read_text(encoding="utf-8")})
    try:
        client = make_client(settings.model)
    except ModelError as exc:
        log.error("%s", exc)
        return 2

    def progress(window, result, outcomes):
        acts = ", ".join(f"{o.action} #{o.incident_id}" for o in outcomes)
        log.info("window %s..%s: %d lines -> %s %s%s", window.lines[0].offset, window.lines[-1].offset,
                 len(window.lines), result.status, result.window_status or "", f" [{acts}]" if acts else "")

    try:
        report = await replay(
            settings, src, args.log, client, db_path=args.db, lines_per_second=args.lines_per_second,
            start_line=args.start_line, max_lines=args.max_lines, max_windows=args.max_windows,
            on_window=progress,
        )
    finally:
        await client.aclose()
    print(format_report(report))
    if args.json:
        Path(args.json).write_text(json.dumps(report.as_dict(), indent=2), encoding="utf-8")
    return 0


def _incidents(config: Path, args) -> int:
    import time as _time

    from log_monitor.incidents import UNRESOLVED, IncidentError, IncidentStore

    settings = load_settings(config)
    db = Database(settings.database)
    store = IncidentStore(db, settings)
    try:
        if args.action == "list":
            states = ("open", "escalated", "acknowledged", "resolved", "muted") if args.all else UNRESOLVED
            rows = store.list(states, args.source)
            if not rows:
                print("no incidents")
            for r in rows:
                rec = f" (recurrence of #{r['recurrence_of']})" if r["recurrence_of"] else ""
                print(f"#{r['id']:<5} {r['state']:<12} {r['severity']:<8} x{r['occurrences']:<5} "
                      f"{r['source_id']}/{r['incident_key']}{rec}: {r['summary'][:100]}")
            return 0
        if args.id is None:
            log.error("incident id required")
            return 2
        if args.action == "show":
            print(json.dumps(store.get(args.id), indent=2, default=str))
            return 0
        now = _time.time()
        by = f"{settings.owner} (command line)"
        if args.action == "ack":
            store.acknowledge(args.id, now, args.note, by)
        elif args.action == "resolve":
            store.resolve(args.id, now, args.note, by)
        elif args.action == "mute":
            store.mute(args.id, now, args.note, by)
        elif args.action == "reopen":
            store.reopen(args.id, now, args.note, by)
        else:
            store.unmute(args.id, now, by)
        print(f"incident #{args.id}: {args.action} done")
        return 0
    except IncidentError as exc:
        log.error("%s", exc)
        return 1
    finally:
        db.close()


def _test_report(config: Path, args) -> int:
    """Queue a clearly labelled test escalation. The running monitor's
    outbox sends it within a few seconds; replies to it go through the same
    wake handling as a real report."""
    import time as _time

    from log_monitor.analysis import Finding
    from log_monitor.incidents import IncidentStore

    settings = load_settings(config)
    db = Database(settings.database)
    try:
        src = SourceConfig(
            id="selftest", location="(test report, no log)",
            escalation={"target": args.target or settings.notifier.default_target or "#general",
                        "mentions": args.mention, "min_severity": "low", "max_per_hour": 10},
        )
        now = _time.time()
        key = f"test_report_{int(now)}"
        ev_id = f"selftest:test:{int(now)}"
        finding = Finding(
            incident_key=key, severity="low", category="anomaly",
            observation="TEST REPORT, not a real problem: checking that log-monitor reports reach Relay "
                        "and that replies update the incident. Please reply with \"resolved: test\".",
            evidence_ids=[ev_id], matches_open_incident=False, suggested_action="escalate",
        )
        out = IncidentStore(db, settings).record(src, finding, [(ev_id, "this is a test line, not a real log entry")],
                                                 now, [])
        print(f"incident #{out.incident_id}: {out.action}"
              + ("; the running monitor will post it within a few seconds" if out.outbox_id else ""))
        return 0 if out.outbox_id else 1
    finally:
        db.close()


def _report(config: Path, args) -> int:
    """Write a day's reports to a folder to look at; nothing is posted or recorded."""
    import time as _time

    from log_monitor.escalate import LogNotifier
    from log_monitor.report import DailyReports

    settings = load_settings(config)
    settings.reports.dir = args.out
    db = Database(settings.database)
    try:
        reports = DailyReports(settings, db, LogNotifier())
        reports.save_metrics = False
        day = args.day or _time.strftime("%Y-%m-%d")
        jobs = [(app, srcs, reports.leads(srcs), False) for app, srcs in reports.apps().items()]
        jobs.append((settings.reports.monitor_name, settings.sources, settings.reports.monitor_leads, True))
        for app, srcs, leads, monitor in jobs:
            if args.app and args.app != app:
                continue
            path, post = reports.write(app, srcs, leads, day, _time.time(), monitor)
            print(f"--- {path}\n{post}\n")
        return 0
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="log-monitor")
    parser.add_argument("-c", "--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="watch all sources")
    check = sub.add_parser("check-model", help="send one window to the configured model")
    check.add_argument("--log", type=Path, help="log file to send (default: a built-in sample)")
    rp = sub.add_parser("replay", help="run a saved log through the pipeline, post nothing (EVAL-1)")
    rp.add_argument("log", type=Path, help="text log, or a journalctl -o json export")
    rp.add_argument("--source", help="use this source's settings from the config (instructions, caps...)")
    rp.add_argument("--instructions", help="file with source instructions (overrides the source's)")
    rp.add_argument("--start-line", type=int, default=0)
    rp.add_argument("--max-lines", type=int)
    rp.add_argument("--max-windows", type=int)
    rp.add_argument("--lines-per-second", type=float, default=5.0, help="clock for logs without timestamps")
    rp.add_argument("--db", help="keep replay state in this database (default: temporary)")
    rp.add_argument("--json", help="also write the report as JSON here")
    inc = sub.add_parser("incidents", help="list incidents or change their state")
    inc.add_argument("action", nargs="?", default="list", choices=["list", "show", "ack", "resolve", "mute", "unmute", "reopen"])
    inc.add_argument("id", nargs="?", type=int)
    inc.add_argument("--note", help="resolution or mute note")
    inc.add_argument("--all", action="store_true", help="include resolved incidents")
    inc.add_argument("--source")
    tr = sub.add_parser("test-report", help="queue a labelled test escalation for the running monitor to send")
    tr.add_argument("--mention", action="append", default=[], help="@username to tag (repeatable)")
    tr.add_argument("--target", help="channel or @user (default: notifier.default_target)")
    rpt = sub.add_parser("report", help="preview a day's reports in a folder (nothing posted or recorded)")
    rpt.add_argument("--day", help="YYYY-MM-DD (default: today so far)")
    rpt.add_argument("--app", help="only this app (or the monitor's name)")
    rpt.add_argument("--out", default="/tmp/log-monitor-report-preview")
    ui = sub.add_parser("ui", help="serve the web UI (a separate process from run)")
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--port", type=int, default=7790)
    ui.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="another host name the UI may be reached by (besides loopback and this "
                         "machine's tailnet name from `tailscale status`); repeatable")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not args.verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    if not args.config.is_file():
        log.error("config not found: %s (copy config.example.yaml)", args.config)
        return 2
    if args.command == "run":
        return asyncio.run(_run(args.config))
    if args.command == "replay":
        return asyncio.run(_replay(args.config, args))
    if args.command == "incidents":
        return _incidents(args.config, args)
    if args.command == "test-report":
        return _test_report(args.config, args)
    if args.command == "report":
        return _report(args.config, args)
    if args.command == "ui":
        from log_monitor.web import serve
        serve(args.config, args.host, args.port, frozenset(args.allow_host))
        return 0
    return asyncio.run(_check_model(args.config, args.log))


if __name__ == "__main__":
    sys.exit(main())
