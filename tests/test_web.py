import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from log_monitor.analysis import Finding
from log_monitor.web import WEB_ACTOR, App, make_handler

T = 1_800_000_000.0

CONFIG = """
database: data/test.sqlite3
reports: {dir: REPORTS}
sources:
  - id: tts
    app: Lumi
    location: /l/tts.log
    escalation: {target: "#general", mentions: [cabbage]}
  - id: relay
    app: Relay
    location: /l/relay.log
"""


@pytest.fixture
def server(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG.replace("REPORTS", str(tmp_path / "reports")))
    app = App(cfg, systemctl=lambda *a: "active\n", clock=lambda: T + 100)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(path, body=None, method=None):
        req = urllib.request.Request(base + path, method=method or ("POST" if body is not None else "GET"),
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    yield app, call
    httpd.shutdown()


def open_incident(app, key="tts_empty", severity="medium"):
    src = app.settings().sources[0]
    f = Finding(incident_key=key, severity=severity, category="error", observation="empty audio",
                evidence_ids=["tts:tts.log:1"], matches_open_incident=False, suggested_action="escalate")
    return app.incidents.record(src, f, [("tts:tts.log:1", "generated 0 ms audio")], T)


def test_incidents_current_and_resolved_with_who_resolved(server):
    app, call = server
    o = open_incident(app)
    status, cur = call("/api/incidents?view=current")
    assert status == 200 and [(i["id"], i["app"], i["sent_to"]) for i in cur["items"]] == [(o.incident_id, "Lumi", "#general")]
    status, inc = call(f"/api/incidents/{o.incident_id}", {"action": "resolve", "note": "fixed, restarted"})
    assert status == 200 and inc["state"] == "resolved" and inc["resolved_by"] == WEB_ACTOR
    assert inc["events"][-1]["actor"] == WEB_ACTOR
    assert call("/api/incidents?view=current")[1]["items"] == []
    res = call("/api/incidents?view=resolved")[1]["items"]
    assert res[0]["resolved_by"] == WEB_ACTOR and res[0]["resolution_note"] == "fixed, restarted"
    # A change the state does not allow is refused with the reason.
    status, err = call(f"/api/incidents/{o.incident_id}", {"action": "mute"})
    assert status == 409 and "resolved" in err["error"]["message"]
    status, inc = call(f"/api/incidents/{o.incident_id}", {"action": "reopen", "note": "wrong one"})
    assert status == 200 and inc["state"] == "open"


def test_errors_and_static_files(server):
    app, call = server
    assert call("/api/incidents/999")[0] == 404
    assert call("/api/incidents?view=everything")[0] == 400
    assert call("/api/incidents/1", {"action": "explode"})[0] in (400, 404)
    assert call("/api/reports/day?app=Lumi&day=yesterday")[0] == 400


def test_reports_list_and_missing_day(server):
    app, call = server
    status, meta = call("/api/reports")
    assert meta["apps"] == ["Lumi", "Relay", "Log Monitor"]
    status, day = call("/api/reports/day?app=Lumi&day=2020-01-01")
    assert status == 200 and day["text"] is None and not day["partial"]
