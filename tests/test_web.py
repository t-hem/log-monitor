import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from log_monitor.analysis import Finding
from log_monitor.web import App, make_handler

T = 1_800_000_000.0

CONFIG = """
database: data/test.sqlite3
owner: sam
reports: {dir: REPORTS}
sources:
  - id: tts
    app: Shop
    location: /l/tts.log
    escalation: {target: "#general", mentions: [alice]}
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
    assert status == 200 and [(i["id"], i["app"], i["sent_to"]) for i in cur["items"]] == [(o.incident_id, "Shop", "#general")]
    status, inc = call(f"/api/incidents/{o.incident_id}", {"action": "resolve", "note": "fixed, restarted"})
    assert status == 200 and inc["state"] == "resolved" and inc["resolved_by"] == "sam (web UI)"
    assert inc["events"][-1]["actor"] == "sam (web UI)"
    assert call("/api/incidents?view=current")[1]["items"] == []
    res = call("/api/incidents?view=resolved")[1]["items"]
    assert res[0]["resolved_by"] == "sam (web UI)" and res[0]["resolution_note"] == "fixed, restarted"
    # A change the state does not allow is refused with the reason.
    status, err = call(f"/api/incidents/{o.incident_id}", {"action": "mute"})
    assert status == 409 and "resolved" in err["error"]["message"]
    status, inc = call(f"/api/incidents/{o.incident_id}", {"action": "reopen", "note": "wrong one"})
    assert status == 200 and inc["state"] == "escalated"


def test_errors_and_static_files(server):
    app, call = server
    assert call("/api/incidents/999")[0] == 404
    assert call("/api/incidents?view=everything")[0] == 400
    assert call("/api/incidents/1", {"action": "explode"})[0] in (400, 404)
    assert call("/api/reports/day?app=Shop&day=yesterday")[0] == 400


def test_reports_list_and_missing_day(server):
    app, call = server
    status, meta = call("/api/reports")
    assert meta["apps"] == ["Shop", "Relay", "Log Monitor"]
    status, day = call("/api/reports/day?app=Shop&day=2020-01-01")
    assert status == 200 and day["text"] is None and not day["partial"]


def test_logs_add_edit_archive_through_the_api(server):
    app, call = server
    status, data = call("/api/sources")
    assert [r["config"]["id"] for r in data["items"]] == ["tts", "relay"] and data["agents"] == ["alice"]
    status, out = call("/api/sources", {"sources": [
        {"id": "jobs", "app": "Jobs", "location": "/l/jobs.log", "escalation": {"target": "#general", "mentions": ["erin"]}},
        {"id": "units", "journal": {"unit": "units.service", "scope": "user"}}]})
    assert status == 200 and out["added"] == ["jobs", "units"]
    assert [s.id for s in app.settings().sources] == ["tts", "relay", "jobs", "units"]
    # Invalid values come back field by field, and nothing is written.
    status, err = call("/api/sources", {"sources": [{"id": "bad:id", "location": "/x"}]})
    assert status == 422 and err["error"]["fields"][0]["path"] == "id"
    cfg = next(r["config"] for r in call("/api/sources")[1]["items"] if r["config"]["id"] == "jobs")
    cfg["escalation"]["mentions"] = ["erin", "monitor-lead"]
    assert call("/api/sources/jobs", {"source": cfg}, "PUT")[0] == 200
    assert app.settings().sources[2].escalation.mentions == ["erin", "monitor-lead"]
    assert call("/api/sources/jobs/archive", {})[0] == 200
    data = call("/api/sources")[1]
    assert [r["config"]["id"] for r in data["archived"]] == ["jobs"] and data["archived"][0]["config"]["archived_at"]
    assert "jobs" not in [s.id for s in app.settings().sources]
    assert call("/api/sources/jobs/archive", {})[0] == 409
    assert call("/api/sources/jobs/unarchive", {})[0] == 200
    assert "jobs" in [s.id for s in app.settings().sources]


def test_settings_page_api(server):
    app, call = server
    status, data = call("/api/settings")
    assert status == 200 and data["values"]["max_escalations_per_hour"] == 20
    assert "database" not in data["values"] and "sources" not in data["values"]
    status, out = call("/api/settings/max_escalations_per_hour", {"values": {"value": 25}}, "PUT")
    assert status == 200 and app.settings().max_escalations_per_hour == 25
    assert call("/api/settings/database", {"values": {"value": "/tmp/x"}}, "PUT")[0] == 404
    status, err = call("/api/settings/reports", {"values": {"at": "25:99"}}, "PUT")
    assert status == 422


# -- host check (DNS rebinding) ----------------------------------------------------


def test_requests_naming_another_host_are_refused(server):
    import subprocess
    from log_monitor.web import host_allowed, tailnet_name
    app, call = server
    assert call("/api/sources")[0] == 200  # Host: 127.0.0.1:<port>
    mine = frozenset({"box.example-tailnet.ts.net"})
    assert host_allowed("box.example-tailnet.ts.net:8447", mine)
    assert host_allowed("BOX.example-tailnet.ts.net.", mine)
    assert not host_allowed("box.other-tailnet.ts.net", mine)  # only this tailnet's exact name
    assert not host_allowed("box.example-tailnet.ts.net")  # not allowed unless serve() found it
    assert host_allowed("localhost:7790") and host_allowed("[::1]:7790")
    assert not host_allowed("evil.example.com:7790")
    assert not host_allowed("box.example-tailnet.ts.net.evil.com", mine)
    assert not host_allowed("") and not host_allowed(None)

    def fake(out):
        return lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out)
    assert tailnet_name(fake('{"Self": {"DNSName": "Box.example-tailnet.ts.net."}}')) == "box.example-tailnet.ts.net"
    assert tailnet_name(fake("not json")) == ""

    def missing(*a, **k):
        raise FileNotFoundError("tailscale")
    assert tailnet_name(missing) == ""


def test_rebound_host_or_foreign_origin_cannot_reach_the_api(tmp_path):
    import http.client
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG.replace("REPORTS", str(tmp_path / "reports")))
    app = App(cfg, systemctl=lambda *a: "active\n", clock=lambda: T + 100)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def status(method, path, headers):
        c = http.client.HTTPConnection("127.0.0.1", port)
        c.request(method, path, body=b"{}" if method == "POST" else None,
                  headers={"Content-Type": "application/json", **headers})
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    try:
        assert status("GET", "/api/sources", {"Host": "attacker.example:7790"}) == 403
        assert status("GET", "/", {"Host": "attacker.example:7790"}) == 403
        assert status("POST", "/api/monitor/restart", {"Host": "attacker.example:7790"}) == 403
        assert status("POST", "/api/monitor/restart",
                      {"Host": f"127.0.0.1:{port}", "Origin": "http://attacker.example"}) == 403
        assert status("POST", "/api/monitor/restart", {"Host": f"127.0.0.1:{port}", "Origin": "null"}) == 403
        assert status("GET", "/api/sources",
                      {"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"}) == 200
    finally:
        httpd.shutdown()


def test_tailnet_name_is_looked_up_again_until_tailscale_answers():
    from log_monitor.web import HostNames, tailnet_name
    import subprocess
    null = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout='{"Self": {"DNSName": null}}')
    assert tailnet_name(null) == ""  # not the host name "none"
    answers = ["", "box.example-tailnet.ts.net."]
    calls = []
    now = [0.0]

    def lookup():
        calls.append(now[0])
        return answers.pop(0).rstrip(".") if answers else "box.example-tailnet.ts.net"
    hosts = HostNames(lookup=lookup, retry=30, clock=lambda: now[0])
    assert calls == [0.0] and not hosts.allowed("box.example-tailnet.ts.net:8447")  # tailscale not up yet
    assert not hosts.allowed("evil.example.com") and calls == [0.0]  # only *.ts.net names trigger a lookup
    now[0] = 31
    assert hosts.allowed("box.example-tailnet.ts.net:8447") and calls == [0.0, 31]
    assert not hosts.allowed("box.other-tailnet.ts.net") and calls == [0.0, 31]  # known now: no more lookups
