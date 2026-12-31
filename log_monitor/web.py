"""The web UI's server (UI-1, UI-2; see "Log Monitor — web UI spec.md").

It runs as its own process (``log-monitor ui``), separate from the monitor:
it reads the monitor's database, changes incidents through the same
IncidentStore as Relay replies, and writes settings to config.yaml (config_edit.py),
which the running monitor reloads by itself (pipeline.py). A restart or a
slow page here never delays judging.

Python's standard HTTP server and a JSON API; the client in ``web/`` is
plain HTML, CSS and JavaScript with no build step. There is no login: it
listens on 127.0.0.1 and is reached through ``tailscale serve``.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import yaml

from log_monitor.config import Settings, SourceConfig, load_settings
from log_monitor.config_edit import ConfigError, ConfigFile
from log_monitor.db import Database
from log_monitor.incidents import UNRESOLVED, IncidentError, IncidentStore

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "web"
WEB_ACTOR = "{owner} (web UI)"  # owner: Settings.owner
SERVICE = "log-monitor"
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ApiError(Exception):
    def __init__(self, status: int, message: str, fields: list[dict] | None = None):
        super().__init__(message)
        self.status = status
        self.fields = fields or []


class App:
    """Everything the handlers need; one per server."""

    def __init__(self, config_path: str | Path, systemctl=None, clock=time.time):
        self.config_path = Path(config_path).resolve()
        self._settings: Settings | None = None
        self._mtime = 0.0
        self._lock = threading.Lock()
        self.clock = clock
        self.systemctl = systemctl or _systemctl
        self.db = Database(self.settings().database)
        self.incidents = IncidentStore(self.db, self.settings())
        self.config = ConfigFile(self.config_path)

    # -- settings ------------------------------------------------------------

    def settings(self) -> Settings:
        """config.yaml as it is now (re-read when the file changes)."""
        with self._lock:
            mtime = self.config_path.stat().st_mtime
            if self._settings is None or mtime != self._mtime:
                self._settings = load_settings(self.config_path)
                self._mtime = mtime
            return self._settings

    def source_apps(self) -> dict[str, str]:
        return {s.id: s.app for s in self.settings().sources}

    # -- status ----------------------------------------------------------------

    def status(self) -> dict:
        now = self.clock()
        hb = self.db.query("SELECT value, updated_at FROM monitor_state WHERE key = 'heartbeat'")
        state: dict[str, Any] = {}
        age = None
        if hb:
            try:
                state = json.loads(hb[0]["value"])
            except ValueError:
                state = {}
            age = now - hb[0]["updated_at"]
        active = self.systemctl("is-active", SERVICE).strip() or "unknown"
        return {
            "service": active,
            "heartbeat_age": age,
            "started_at": state.get("started_at"),
            "model_down_since": state.get("model_down_since"),
            "pending": state.get("pending") or {},
            "sources": state.get("sources") or {},
            "now": now,
        }

    # -- incidents -----------------------------------------------------------------

    def incident_rows(self, view: str) -> list[dict]:
        if view not in ("current", "resolved"):
            raise ApiError(400, "view must be current or resolved")
        states = UNRESOLVED if view == "current" else ("resolved",)
        marks = ",".join("?" * len(states))
        rows = self.db.query(
            "SELECT i.id, i.source_id, i.incident_key, i.state, i.severity, i.category, i.summary,"
            " i.first_seen, i.last_seen, i.occurrences, i.escalated_at, i.resolved_at, i.resolution_note,"
            " i.resolved_by, i.recurrence_of,"
            " (SELECT MAX(at) FROM incident_events e WHERE e.incident_id = i.id) AS updated_at,"
            " (SELECT json_extract(payload, '$.target') FROM outbox o WHERE o.incident_id = i.id"
            "   AND o.kind = 'escalation' ORDER BY o.id LIMIT 1) AS sent_to"
            f" FROM incidents i WHERE i.state IN ({marks})",
            tuple(states),
        )
        apps = self.source_apps()
        for r in rows:
            r["app"] = apps.get(r["source_id"], r["source_id"])
            r["updated_at"] = max(x for x in (r["updated_at"], r["last_seen"]) if x is not None)
            if view == "resolved" and not r["resolved_by"]:
                r["resolved_by"] = "unknown"
        rows.sort(key=lambda r: r["updated_at"], reverse=True)
        return rows

    def incident(self, inc_id: int) -> dict:
        try:
            inc = self.incidents.get(inc_id)
        except IncidentError as exc:
            raise ApiError(404, str(exc)) from None
        inc["app"] = self.source_apps().get(inc["source_id"], inc["source_id"])
        inc["deliveries"] = self.db.query(
            "SELECT kind, created_at, sent_at, delivery_ref, delivery_detail, refused_at, last_error,"
            " json_extract(payload, '$.target') AS target, json_extract(payload, '$.mentions') AS tagged,"
            " json_extract(payload, '$.tagged_as') AS tagged_as FROM outbox WHERE incident_id = ? ORDER BY id",
            (inc_id,),
        )
        for d in inc["deliveries"]:
            d["tagged"] = json.loads(d["tagged"]) if d["tagged"] else []
        newer = self.db.query("SELECT id, state FROM incidents WHERE recurrence_of = ?", (inc_id,))
        inc["came_back_as"] = newer[0]["id"] if newer else None
        return inc

    def change_incident(self, inc_id: int, body: dict) -> dict:
        action = body.get("action")
        note = (body.get("note") or "").strip() or None
        now = self.clock()
        store = self.incidents
        by = WEB_ACTOR.format(owner=self.settings().owner)
        try:
            if action == "acknowledge":
                store.acknowledge(inc_id, now, note, by)
            elif action == "resolve":
                store.resolve(inc_id, now, note, by)
            elif action == "mute":
                store.mute(inc_id, now, note, by)
            elif action == "unmute":
                store.unmute(inc_id, now, by)
            elif action == "reopen":
                store.reopen(inc_id, now, note, by)
            else:
                raise ApiError(400, f"unknown action {action!r}")
        except IncidentError as exc:
            raise ApiError(409, str(exc)) from None
        log.info("web: inc_%04d %s%s", inc_id, action, f" ({note})" if note else "")
        return self.incident(inc_id)

    # -- logs (sources) ---------------------------------------------------------------

    def raw_sources(self) -> list[SourceConfig]:
        """Each source as the file sets it (not with the model's default slot
        filled in, as Settings does), archived ones included."""
        data = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        out = []
        for node in (data.get("sources") or []) + (data.get("archived_sources") or []):
            try:
                out.append(SourceConfig.model_validate(node))
            except Exception:  # the monitor refuses such a file anyway; show what can be shown
                continue
        return out

    def sources(self) -> dict:
        now = self.clock()
        beat = self.status()
        health = beat["sources"]
        lines = {r["source_id"]: r for r in self.db.query(
            "SELECT source_id, SUM(lines) AS lines, SUM(errors) AS errors, SUM(warnings) AS warnings"
            " FROM line_counts WHERE hour >= ? GROUP BY source_id", (now - 86400,))}
        incidents = {r["source_id"]: r["n"] for r in self.db.query(
            f"SELECT source_id, COUNT(*) AS n FROM incidents WHERE state IN ({','.join('?' * len(UNRESOLVED))})"
            " GROUP BY source_id", UNRESOLVED)}
        # Before the monitor's last restart: from what it saved.
        last_line = {r["source_id"]: r["t"] for r in self.db.query(
            "SELECT source_id, MAX(last_seen) AS t FROM pattern_counts GROUP BY source_id")}
        last_eval = {r["source_id"]: r["t"] for r in self.db.query(
            "SELECT source_id, MAX(started_at) AS t FROM evaluations WHERE status != 'model_error' GROUP BY source_id")}
        s = self.settings()
        items, archived = [], []
        for src in self.raw_sources():
            h = health.get(src.id) or {}
            row = {
                "config": src.model_dump(mode="json"),
                "lines_24h": (lines.get(src.id) or {}).get("lines") or 0,
                "errors_24h": (lines.get(src.id) or {}).get("errors") or 0,
                "open_incidents": incidents.get(src.id, 0),
                "last_line_at": h.get("last_line_at") or last_line.get(src.id),
                "last_evaluation_at": h.get("last_evaluation_at") or last_eval.get(src.id),
                "missing": h.get("missing"), "unreachable": h.get("unreachable"), "error": h.get("error"),
                "running": src.id in health,
                "slot": src.model_slot if src.model_slot is not None else s.model.default_slot,
            }
            (archived if src.archived else items).append(row)
        apps = sorted({r["config"]["app"] for r in items + archived})
        mentions = sorted({m for r in items + archived for m in r["config"]["escalation"]["mentions"]}, key=str.lower)
        return {"items": items, "archived": archived, "apps": apps, "agents": mentions,
                "hosts": sorted(s.hosts), "defaults": SourceConfig(id="new", location="x").model_dump(mode="json"),
                "monitor_running": beat["service"] == "active"}

    def add_sources(self, body: dict) -> dict:
        new = body.get("sources")
        if not isinstance(new, list) or not new:
            raise ApiError(400, "sources must be a non-empty list")
        try:
            ids = self.config.add_sources(new)
        except ConfigError as exc:
            raise ApiError(422, str(exc), exc.fields) from None
        log.info("web: added %s", ", ".join(ids))
        return {"added": ids}

    def update_source(self, sid: str, body: dict) -> dict:
        try:
            self.config.update_source(sid, body.get("source") or {})
        except ConfigError as exc:
            raise ApiError(422 if exc.fields else 409, str(exc), exc.fields) from None
        log.info("web: updated %s", sid)
        return {"updated": sid}

    def archive_source(self, sid: str, archive: bool) -> dict:
        try:
            (self.config.archive if archive else self.config.unarchive)(sid)
        except ConfigError as exc:
            raise ApiError(409, str(exc)) from None
        log.info("web: %s %s", "archived" if archive else "unarchived", sid)
        return {"archived" if archive else "unarchived": sid}

    # -- settings --------------------------------------------------------------------

    SECTIONS = ("model", "notifier", "reports", "ssh", "hosts", "max_escalations_per_hour", "poll_seconds")

    def settings_view(self) -> dict:
        data = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        s = Settings.model_validate({k: v for k, v in data.items() if k not in ("sources", "archived_sources")})
        values = {k: getattr(s, k) for k in self.SECTIONS}
        values = {k: (v.model_dump(mode="json") if hasattr(v, "model_dump") else
                      {h: c.model_dump(mode="json") for h, c in v.items()} if isinstance(v, dict) else v)
                  for k, v in values.items()}
        secrets = []
        for name in filter(None, [s.model.resolved_key_env(), s.notifier.token_env if s.notifier.type == "relay" else ""]):
            secrets.append({"name": name, "set": bool(os.environ.get(name)) or _in_secrets_file(self.config_path, name)})
        beat = self.status()
        hb = self.db.query("SELECT value FROM monitor_state WHERE key = 'heartbeat'")
        restart = (json.loads(hb[0]["value"]).get("restart_needed") if hb else None) or []
        return {"values": values, "secrets": secrets, "restart_needed": restart, "status": beat,
                "live": ["poll_seconds"], "config_path": str(self.config_path)}

    def update_settings(self, section: str, body: dict) -> dict:
        if section not in self.SECTIONS:
            raise ApiError(404, f"no setting {section!r}")
        try:
            self.config.update_settings(section, body.get("values") if "values" in body else body)
        except ConfigError as exc:
            raise ApiError(422, str(exc), exc.fields) from None
        log.info("web: settings %s changed", section)
        return {"updated": section, "applies": "now" if section == "poll_seconds" else "after a monitor restart"}

    def restart_monitor(self) -> dict:
        self.systemctl("restart", SERVICE)
        log.info("web: monitor restarted")
        return {"service": self.systemctl("is-active", SERVICE).strip()}

    # -- reports -------------------------------------------------------------------

    def report_apps(self) -> dict:
        s = self.settings()
        apps: list[str] = []
        for src in s.sources:
            if src.app not in apps:
                apps.append(src.app)
        for r in self.db.query("SELECT DISTINCT app FROM daily_reports ORDER BY app"):
            if r["app"] not in apps and r["app"] != s.reports.monitor_name:
                apps.append(r["app"])
        apps.append(s.reports.monitor_name)
        days = {}
        for r in self.db.query("SELECT app, day FROM daily_reports ORDER BY day DESC"):
            days.setdefault(r["app"], []).append(r["day"])
        return {"apps": apps, "monitor": s.reports.monitor_name, "days": days,
                "today": datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d")}

    def report(self, app: str, day: str) -> dict:
        if not DAY_RE.match(day or ""):
            raise ApiError(400, "day must be YYYY-MM-DD")
        today = datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d")
        row = self.db.query("SELECT * FROM daily_reports WHERE app = ? AND day = ?", (app, day))
        if row:
            path = Path(row[0]["path"])
            text = path.read_text(encoding="utf-8") if path.is_file() else None
            return {"app": app, "day": day, "partial": False, "text": text, "path": str(path),
                    "posted_at": row[0]["posted_at"], "missing_file": text is None}
        if day == today:
            return {"app": app, "day": day, "partial": True, "text": self._preview(app, day), "path": None,
                    "posted_at": None, "missing_file": False}
        return {"app": app, "day": day, "partial": False, "text": None, "path": None, "posted_at": None,
                "missing_file": False}

    def _preview(self, app: str, day: str) -> str:
        """Today so far, built with the same code as the 00:10 report. Nothing
        is posted, and no metrics are saved."""
        from log_monitor.escalate import LogNotifier
        from log_monitor.report import DailyReports

        s = self.settings()
        reports = DailyReports(s, self.db, LogNotifier(), wall_clock=self.clock)
        reports.save_metrics = False
        now = self.clock()
        if app == s.reports.monitor_name:
            text, _ = reports.build_monitor(_live_sources(s), list(s.reports.monitor_leads), day, now)
            return text
        sources = [x for x in _live_sources(s) if x.app == app]
        if not sources:
            raise ApiError(404, f"no app {app!r}")
        text, _ = reports.build(app, sources, reports.leads(sources), day, now)
        return text


def _in_secrets_file(config_path: Path, name: str) -> bool:
    f = config_path.parent / ".env.secrets"
    if not f.is_file():
        return False
    for line in f.read_text(encoding="utf-8").splitlines():
        key, _, value = line.strip().partition("=")
        if key.removeprefix("export ").strip() == name and value.strip():
            return True
    return False


def _live_sources(s: Settings) -> list:
    return list(s.sources)  # Settings keeps archived ones apart


def _systemctl(*args: str) -> str:
    try:
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout


# -- HTTP ---------------------------------------------------------------------------


LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def host_allowed(value: str | None, extra: frozenset[str] = frozenset()) -> bool:
    """Whether a Host (or Origin's host) names this machine. The UI has no
    login and trusts that it is only reachable from here and the tailnet, so
    a request naming any other host is refused: that is what stops a web page
    from re-binding its own name to 127.0.0.1 (DNS rebinding) and driving the
    API. Allowed: loopback names and the exact names in ``extra`` (serve()
    adds this machine's tailnet name, as tailscale serve forwards it, and
    whatever was passed with --allow-host). The port is not checked."""
    if not value:
        return False
    name = urlparse("//" + value.strip()).hostname or ""
    name = name.lower().rstrip(".")
    return name in LOOPBACK_NAMES or name in extra


def tailnet_name(run=subprocess.run) -> str:
    """This machine's full MagicDNS name (<node>.<tailnet>.ts.net) from
    ``tailscale status``, or "" if tailscale can't say."""
    try:
        out = run(["tailscale", "status", "--self", "--json"], capture_output=True, text=True, timeout=10)
        name = json.loads(out.stdout)["Self"].get("DNSName")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    return name.lower().rstrip(".") if isinstance(name, str) else ""


class HostNames:
    """The host names the UI accepts besides loopback: --allow-host names
    plus this machine's tailnet name. If tailscale couldn't give the name
    (the UI started before tailscaled was up, say after a reboot), a request
    for a *.ts.net name looks it up again, at most every ``retry`` seconds,
    so the tailnet address starts working by itself once tailscale is up."""

    def __init__(self, allow_hosts=frozenset(), lookup=tailnet_name, retry: float = 30.0, clock=time.monotonic):
        self.names = frozenset(h.lower().rstrip(".") for h in allow_hosts)
        self.lookup, self.retry, self.clock = lookup, retry, clock
        self.tailnet = ""
        self.next_try = 0.0
        self.lock = threading.Lock()
        self.refresh()

    def refresh(self) -> bool:
        """Look the tailnet name up if it isn't known yet. True if it is now."""
        with self.lock:
            if self.tailnet or self.lookup is None or self.clock() < self.next_try:
                return bool(self.tailnet)
            self.next_try = self.clock() + self.retry
            self.tailnet = self.lookup() or ""
            if self.tailnet:
                self.names = self.names | {self.tailnet}
                log.info("web: tailnet name found; accepted host names: loopback, %s", ", ".join(sorted(self.names)))
            return bool(self.tailnet)

    def allowed(self, value: str | None) -> bool:
        if host_allowed(value, self.names):
            return True
        name = (urlparse("//" + (value or "").strip()).hostname or "").lower().rstrip(".")
        return name.endswith(".ts.net") and self.refresh() and host_allowed(value, self.names)


def make_handler(app: App, allow_hosts: frozenset[str] | HostNames = frozenset()) -> type[BaseHTTPRequestHandler]:
    hosts = allow_hosts if isinstance(allow_hosts, HostNames) else HostNames(allow_hosts, lookup=None)
    routes: list[tuple[str, re.Pattern, Any]] = [
        ("GET", re.compile(r"^/api/status$"), lambda m, q, b: app.status()),
        ("GET", re.compile(r"^/api/incidents$"),
         lambda m, q, b: {"items": app.incident_rows(q.get("view", "current"))}),
        ("GET", re.compile(r"^/api/incidents/(\d+)$"), lambda m, q, b: app.incident(int(m[1]))),
        ("POST", re.compile(r"^/api/incidents/(\d+)$"), lambda m, q, b: app.change_incident(int(m[1]), b)),
        ("GET", re.compile(r"^/api/sources$"), lambda m, q, b: app.sources()),
        ("POST", re.compile(r"^/api/sources$"), lambda m, q, b: app.add_sources(b)),
        ("PUT", re.compile(r"^/api/sources/([^/]+)$"), lambda m, q, b: app.update_source(m[1], b)),
        ("POST", re.compile(r"^/api/sources/([^/]+)/archive$"), lambda m, q, b: app.archive_source(m[1], True)),
        ("POST", re.compile(r"^/api/sources/([^/]+)/unarchive$"), lambda m, q, b: app.archive_source(m[1], False)),
        ("GET", re.compile(r"^/api/settings$"), lambda m, q, b: app.settings_view()),
        ("PUT", re.compile(r"^/api/settings/([a-z_]+)$"), lambda m, q, b: app.update_settings(m[1], b)),
        ("POST", re.compile(r"^/api/monitor/restart$"), lambda m, q, b: app.restart_monitor()),
        ("GET", re.compile(r"^/api/reports$"), lambda m, q, b: app.report_apps()),
        ("GET", re.compile(r"^/api/reports/day$"),
         lambda m, q, b: app.report(q.get("app", ""), q.get("day", ""))),
    ]

    class Handler(BaseHTTPRequestHandler):
        server_version = "log-monitor-ui"

        def log_message(self, fmt, *args):  # quiet: one line per API error only
            pass

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def _dispatch(self, method: str) -> None:
            origin = self.headers.get("Origin")
            if not hosts.allowed(self.headers.get("Host")) or (
                    origin and origin != "null" and not hosts.allowed(urlparse(origin).netloc)):
                return self._send(403, {"error": {"message": "this host name is not allowed "
                                                  "(log-monitor ui --allow-host NAME adds one)"}})
            if origin == "null" and method != "GET":
                return self._send(403, {"error": {"message": "this origin is not allowed"}})
            url = urlparse(self.path)
            if not url.path.startswith("/api/"):
                if method != "GET":
                    return self._send(405, {"error": {"message": "method not allowed"}})
                return self._static(url.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            body: dict = {}
            if method in ("POST", "PUT"):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                except ValueError:
                    return self._send(400, {"error": {"message": "the body is not valid JSON"}})
                if not isinstance(body, dict):
                    return self._send(400, {"error": {"message": "the body must be a JSON object"}})
            for verb, pattern, fn in routes:
                m = pattern.match(url.path)
                if m and verb == method:
                    try:
                        return self._send(200, fn(m, query, body))
                    except ApiError as exc:
                        return self._send(exc.status, {"error": {"message": str(exc), "fields": exc.fields}})
                    except Exception as exc:  # a bug in one page must not take the server down
                        log.exception("web: %s %s failed", method, url.path)
                        return self._send(500, {"error": {"message": f"{type(exc).__name__}: {exc}"}})
            self._send(404, {"error": {"message": "not found"}})

        def _static(self, path: str) -> None:
            name = "index.html" if path in ("", "/") else path.lstrip("/")
            target = (STATIC / name).resolve()
            if not target.is_relative_to(STATIC.resolve()) or not target.is_file():
                return self._send(404, {"error": {"message": "not found"}})
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _send(self, status: int, value: Any) -> None:
            data = json.dumps(value, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    return Handler


def serve(config_path: str | Path, host: str = "127.0.0.1", port: int = 7790,
          allow_hosts: frozenset[str] = frozenset()) -> None:
    app = App(config_path)
    hosts = HostNames(allow_hosts)
    if not hosts.tailnet:
        log.warning("web: tailscale gave no tailnet name yet; it is looked up again when a *.ts.net "
                    "request comes in (--allow-host NAME adds a name)")
    log.info("web: accepted host names: loopback, %s", ", ".join(sorted(hosts.names)) or "nothing else yet")
    server = ThreadingHTTPServer((host, port), make_handler(app, hosts))
    server.daemon_threads = True
    log.info("web UI on http://%s:%d (config %s)", host, port, app.config_path)
    try:
        server.serve_forever()
    finally:
        server.server_close()

