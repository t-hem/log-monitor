import pytest

from log_monitor.config import SourceConfig, load_settings
from log_monitor.config_edit import ConfigError, ConfigFile

CONFIG = """\
database: data/s.sqlite3  # kept next to the config
model:
  provider: openai_compatible
  timeout_seconds: 180

sources:
  # --- Relay ---
  - id: relay
    app: Relay
    journal: {unit: relay.service, scope: user}
    instructions: &notes |
      Shared notes.
    escalation: {target: "#general", mentions: [Carol], min_severity: medium}

  # --- Bridge ---
  - id: bridge
    app: Relay
    location: /l/bridge.log
    instructions: *notes
    escalation: {target: "#general", mentions: [Carol]}
"""


@pytest.fixture
def cf(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(CONFIG)
    return ConfigFile(p, tmp_path / "hist", clock=lambda: 1_800_000_000.0)


def raw(cf, sid):
    s = load_settings(cf.path)
    return next(x for x in s.sources + s.archived_sources if x.id == sid).model_dump(mode="json")


def test_unchanged_save_keeps_the_file_byte_for_byte(cf):
    for sid in ("relay", "bridge"):
        cf.update_source(sid, raw(cf, sid))
    assert cf.path.read_text() == CONFIG
    assert not cf.history_dir.exists()  # nothing changed: nothing written or copied
    d = raw(cf, "bridge")
    d["paused"] = True
    cf.update_source("bridge", d)
    assert len(list(cf.history_dir.glob("config-*.yaml"))) == 1  # a copy before each write


def test_archive_and_unarchive_in_place(cf):
    cf.archive("relay")
    s = load_settings(cf.path)
    assert [x.id for x in s.sources] == ["bridge"] and [x.id for x in s.archived_sources] == ["relay"]
    assert s.archived_sources[0].archived_at == "2027-01-15T02:00" or s.archived_sources[0].archived_at
    assert s.sources[0].instructions == "Shared notes.\n"  # the alias still resolves
    with pytest.raises(ConfigError, match="already archived"):
        cf.archive("relay")
    cf.unarchive("relay")
    assert cf.path.read_text() == CONFIG


def test_changes_are_validated_and_ids_stay_reserved(cf):
    d = raw(cf, "bridge")
    d["interval_seconds"] = 5
    with pytest.raises(ConfigError) as e:
        cf.update_source("bridge", d)
    assert e.value.fields[0]["path"] == "interval_seconds"
    cf.archive("bridge")
    with pytest.raises(ConfigError, match="duplicate"):
        cf.add_sources([{"id": "bridge", "location": "/l/other.log"}])
    with pytest.raises(ConfigError, match="can't be changed"):
        cf.update_source("relay", {**raw(cf, "relay"), "id": "relay2"})
    assert "bridge" in cf.path.read_text()


def test_edit_and_add_keep_the_files_style(cf):
    d = raw(cf, "bridge")
    d["escalation"]["mentions"] = ["Carol", "monitor-lead"]
    d["instructions"] = "Its own notes.\nTwo lines."
    cf.update_source("bridge", d)
    cf.add_sources([{"id": "job", "app": "Jobs", "location": "/l/job.log", "escalation": {"target": "#general", "mentions": ["erin"]}}])
    text = cf.path.read_text()
    assert "# --- Bridge ---" in text and "# kept next to the config" in text
    assert 'escalation: {target: "#general", mentions: [Carol, monitor-lead]}' in text
    assert "instructions: |\n      Its own notes.\n      Two lines.\n" in text
    assert "escalation: {target: '#general', mentions: [erin]}" in text
    s = load_settings(cf.path)
    assert s.sources[0].instructions == "Shared notes.\n"  # relay keeps the anchored text
    assert SourceConfig.model_validate(raw(cf, "job")).interval_seconds == 30  # defaults left out of the file
    assert "interval_seconds" not in text.split("id: job")[1]


def test_settings_sections(cf):
    cf.update_settings("model", {"provider": "openai_compatible", "timeout_seconds": 240})
    cf.update_settings("max_escalations_per_hour", {"value": 30})
    s = load_settings(cf.path)
    assert s.model.timeout_seconds == 240 and s.max_escalations_per_hour == 30
    # A whole section sent back (as the Settings page does) adds no defaults to the file.
    cf.update_settings("model", s.model.model_dump(mode="json"))
    assert "temperature" not in cf.path.read_text() and "timeout_seconds: 240" in cf.path.read_text()
    cf.update_settings("hosts", {"llm": {"target": "", "unavailable_alert_minutes": 15}, "laptop": {"target": "", "unavailable_alert_minutes": 120}})
    assert load_settings(cf.path).hosts["laptop"].unavailable_alert_minutes == 120
    assert "hosts:\n  llm: {}\n  laptop: {unavailable_alert_minutes: 120}" in cf.path.read_text()
    with pytest.raises(ConfigError):
        cf.update_settings("database", {"value": "/tmp/x"})
    with pytest.raises(ConfigError):
        cf.update_settings("model", {"provider": "nonsense"})


def test_regexes_with_flow_characters_are_quoted_in_one_line_lists(tmp_path):
    import yaml as _yaml

    from log_monitor.config_edit import ConfigFile

    p = tmp_path / "config.yaml"
    p.write_text("sources: []\n")
    pats = [r"the app exited with (?!0;)-?\d+; restarting", "[stuck].*paused", "a, b", "#x", "it's", "plain words"]
    ConfigFile(p).add_sources([{"id": "x", "location": "/x", "trigger_patterns": pats,
                                "escalation": {"target": "#general", "mentions": ["a"]}}])
    data = _yaml.safe_load(p.read_text())
    assert data["sources"][0]["trigger_patterns"] == pats
    assert data["sources"][0]["escalation"]["target"] == "#general"
    assert "plain words" in p.read_text() and "'plain words'" not in p.read_text()
