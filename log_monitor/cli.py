"""Command line: ``log-monitor run`` and ``log-monitor check-model``."""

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
    for f in r.findings:
        log.info("  [%s/%s] %s: %s", f.severity, f.category, f.incident_key, f.observation)
        for eid in f.evidence_ids:
            log.info("      %s | %s", eid, evidence[eid].text[:200])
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
    monitor = Monitor(settings, db, client, on_result=_print_result)
    log.info("watching %d sources with %s", len(monitor.sources), client.name)
    try:
        await monitor.run(stop)
    finally:
        await client.aclose()
        db.close()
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="log-monitor")
    parser.add_argument("-c", "--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="watch all sources")
    check = sub.add_parser("check-model", help="send one window to the configured model")
    check.add_argument("--log", type=Path, help="log file to send (default: a built-in sample)")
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
    return asyncio.run(_check_model(args.config, args.log))


if __name__ == "__main__":
    sys.exit(main())
