"""Settings: sources and the model, loaded from a YAML file.

Secrets never live in the config file (SAF-4). The model's API key is read
from the environment variable named by ``model.api_key_env``, which may also
be set in a ``.env.secrets`` file next to the config.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

DEFAULT_TRIGGERS = ["Traceback", "FATAL"]  # regexes


class JournalConfig(BaseModel):
    unit: str  # e.g. my-app.service
    scope: Literal["user", "system"] = "user"  # system units need journal read access


Severity = Literal["low", "medium", "high", "critical"]
SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class EscalationConfig(BaseModel):
    # Relay target: "#channel" to post, or "@username" / participant id to DM.
    # Empty = the notifier's default target. Relay decides whether to wake
    # the recipient (every DM asks for a wake; in a channel an @mention does).
    target: str = ""
    mentions: list[str] = Field(default_factory=list)  # @usernames to wake in a channel post
    # Findings below this stay as open incidents (visible, counted) but are
    # not sent unless a later finding for the same incident reaches it.
    min_severity: Severity = "medium"
    # New incidents sent per hour from this source. One outage often shows as
    # several symptoms; past this they stay open (in the prompt, counted) and
    # are sent on a later occurrence once the hour allows.
    max_per_hour: int = Field(3, ge=1)
    # Noise is only reported if the source wrote at least this many lines in
    # the last hour: a pattern can't bury anything in a log that writes a
    # handful of lines an hour, whatever its share. 0 turns the check off.
    noise_min_lines_per_hour: int = Field(300, ge=0)


class DropRule(BaseModel):
    """Findings the model keeps making for a source that its owners have
    said are never problems (DROP-1): dropped in code before they reach an
    incident. Regexes, case-insensitive: ``key`` on the incident key,
    ``summary`` on the finding's observation (the incident summary); both
    given must match. ``unless``, also on the observation, keeps a finding
    that would otherwise be dropped. With ``severity`` set, a matching
    finding is kept at that severity instead of dropped: e.g. low, so it is
    counted in the daily report without an alert. With ``count_as`` set, a
    matching finding never becomes an incident but is counted per day under
    that label in the daily report ("Counted, not reported")."""

    key: str = ""
    summary: str = ""
    unless: str = ""
    severity: Literal["", "low", "medium", "high", "critical"] = ""
    count_as: str = ""

    @model_validator(mode="after")
    def _valid(self) -> DropRule:
        if not (self.key or self.summary):
            raise ValueError("a drop_findings rule needs key or summary")
        if self.count_as and self.severity:
            raise ValueError("a drop_findings rule takes severity or count_as, not both")
        for p in (self.key, self.summary, self.unless):
            try:
                re.compile(p)
            except re.error as exc:
                raise ValueError(f"invalid regex {p!r}: {exc}") from None
        return self

    def matches(self, incident_key: str, summary: str) -> bool:
        f = re.IGNORECASE
        if self.key and not re.search(self.key, incident_key, f):
            return False
        if self.summary and not re.search(self.summary, summary, f):
            return False
        return not (self.unless and re.search(self.unless, summary, f))


class SourceConfig(BaseModel):
    id: str
    location: str = ""  # file, glob or directory
    journal: JournalConfig | None = None  # or a systemd unit instead (SRC-5)
    interval_seconds: int = Field(30, ge=15, le=60)
    trigger_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_TRIGGERS))
    ignore_patterns: list[str] = Field(default_factory=list)
    # Extra regexes for lines counted as errors in the reports, beyond the
    # usual level words (ERROR, CRITICAL, Traceback ...): e.g. a failure line
    # an app logs at INFO. Reports only; the model judges every line anyway.
    error_patterns: list[str] = Field(default_factory=list)
    instructions: str = ""
    # Findings never to turn into incidents, checked in code (DropRule).
    drop_findings: list[DropRule] = Field(default_factory=list)
    # Where to begin a file seen for the first time when the source starts:
    # "end" skips what is already there, "beginning" reads it all. Files that
    # appear later (new or rotated) are always read from the beginning.
    start_at: Literal["end", "beginning"] = "end"
    paused: bool = False
    # Backlog safety limit. Normal windows are far smaller and are sent whole,
    # split into turns of model.chunk_tokens. Only a backlog (after the monitor
    # or the model was down) can pass this: then trigger lines, the lines after
    # them and the newest lines are judged, and the rest is counted as dropped
    # (shown in the daily reports), so catching up takes minutes, not an hour
    # that blocks every other source on the slot. 300k characters is about ten
    # 12k-token turns.
    max_window_lines: int = Field(5_000, ge=1)
    max_window_chars: int = Field(300_000, ge=200)
    # The app this source belongs to: sources with the same app share one
    # daily log report. Defaults to the source id.
    app: str = ""
    escalation: EscalationConfig = Field(default_factory=EscalationConfig)
    # llama.cpp slot to pin this source's calls to (id_slot), so its prompt
    # cache stays warm: e.g. slot 0 for one app's dense logs, slot 1 for the rest.
    # Sources on different slots are evaluated in parallel; None = any slot.
    model_slot: int | None = Field(None, ge=0)
    # Another machine to read this journal on, over ssh (remote.py); a name
    # from ``hosts`` or any ssh destination. Empty = this machine. Journal
    # sources only.
    host: str = ""
    # No longer tracked (archived from the web UI): the monitor and the
    # reports ignore it, and everything stored about it stays in the
    # database. Settings moves archived sources to archived_sources.
    archived: bool = False
    archived_at: str = ""  # when, ISO local time

    @model_validator(mode="after")
    def _one_location(self) -> SourceConfig:
        if bool(self.location) == bool(self.journal):
            raise ValueError(f"source {self.id!r}: set exactly one of location or journal")
        if self.host and self.journal is None:
            raise ValueError(f"source {self.id!r}: host is only supported for journal sources")
        return self

    @model_validator(mode="after")
    def _default_app(self) -> SourceConfig:
        if not self.app:
            self.app = self.id
        return self

    @field_validator("trigger_patterns", "ignore_patterns", "error_patterns")
    @classmethod
    def _valid_regexes(cls, v: list[str]) -> list[str]:
        for p in v:
            try:
                re.compile(p)
            except re.error as exc:
                raise ValueError(f"invalid regex {p!r}: {exc}") from None
        return v

    @field_validator("id")
    @classmethod
    def _id_has_no_colon(cls, v: str) -> str:
        if not v or ":" in v:
            raise ValueError("source id must be non-empty and contain no ':' (it is part of evidence ids)")
        return v


class ModelConfig(BaseModel):
    """Any OpenAI-compatible chat endpoint. ``provider`` only picks defaults
    and provider-specific extras; the wire format is the same."""

    provider: Literal["openrouter", "openai_compatible"] = "openrouter"
    base_url: str = ""
    model: str = ""
    api_key_env: str = ""
    temperature: float = 0.0
    # Reasoning models spend part of this on hidden thinking before the JSON.
    max_tokens: int = 16384
    timeout_seconds: float = 60.0
    # Ask the server to constrain output to the JSON schema. Turn off for a
    # model or server that rejects response_format; validation still applies.
    structured_output: bool = True
    # Extra request fields passed as-is, e.g. for llama.cpp
    # {"chat_template_kwargs": {"enable_thinking": false}} or for OpenRouter
    # {"reasoning": {"max_tokens": 1024}}.
    extra_body: dict = Field(default_factory=dict)
    # llama.cpp slot for sources that set no model_slot of their own.
    default_slot: int | None = Field(None, ge=0)
    # Each source keeps one conversation with the model (stream.py): every
    # chunk of new lines is a turn, and the conversation starts over (with
    # the last chunk repeated for context) before it would pass this size.
    context_tokens: int = Field(65_536, ge=4096)
    # Most new-line tokens per turn; whole lines only.
    chunk_tokens: int = Field(12_000, ge=500)

    def resolved_base_url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        if self.provider == "openrouter":
            return "https://openrouter.ai/api/v1"
        return "http://127.0.0.1:8080/v1"  # llama.cpp server default

    def resolved_key_env(self) -> str:
        if self.api_key_env:
            return self.api_key_env
        return "OPENROUTER_API_KEY" if self.provider == "openrouter" else ""


class NotifierConfig(BaseModel):
    # "log": shadow mode, escalations are written to the monitor's log and
    # database only. "relay": sent through Relay (needs the relay-client
    # package), and replies are handled as wakes.
    type: Literal["log", "relay"] = "log"
    url: str = ""  # Relay base URL
    token_env: str = "RELAY_TOKEN"  # environment / .env.secrets variable holding the agent token
    default_target: str = ""  # used when a source sets no escalation.target
    # Relay sender IDs (agt_..., or the name Relay's web page sends as, which
    # has no login) allowed to resolve, mute or unmute incidents from a reply.
    # Anyone may acknowledge. Empty = anyone may do everything.
    allowed_senders: list[str] = Field(default_factory=list)
    # Who is tagged (relay.py): the agent the model names as clearly
    # responsible (from the source's escalation.mentions), else the app's
    # contact in Relay (get_application_contact), else escalation.mentions.
    # An app whose name in Relay differs from its name here maps it here,
    # e.g. {"Build-Server": "Build-Server Admin"}.
    relay_applications: dict[str, str] = Field(default_factory=dict)
    # Attach a redacted snapshot of the lines around an escalation, and the
    # report file to its daily post. Posted without the file if Relay
    # refuses the upload (storage full).
    attach_snapshots: bool = True
    attach_reports: bool = True

    def relay_application(self, app: str) -> str:
        return self.relay_applications.get(app, app)


class ReportConfig(BaseModel):
    """Daily log report (report.py): one file per app per day, and a post
    with its path tagging the app's leads."""

    enabled: bool = True
    dir: str = "~/log-reports"  # <dir>/<app>/<app>-<YYYY-MM-DD>.md
    channel: str = "#daily-log-report"
    at: str = "00:10"  # local time to write yesterday's report
    # A pattern is flagged as likely noise when it is at least this share of
    # a source's lines and at least this many lines that day.
    noise_share: float = Field(0.10, gt=0, le=1)
    noise_min_count: int = Field(1000, ge=1)
    # "Repetitive" lines in the summary: lines whose pattern came up at
    # least this many times that day.
    repeat_min_count: int = Field(100, ge=2)
    # The monitor's own report (latency, tokens, cache, backlog, coverage,
    # deliveries for every source) and who it tags.
    monitor_name: str = "Log Monitor"
    monitor_leads: list[str] = Field(default_factory=list)

    @field_validator("at")
    @classmethod
    def _hh_mm(cls, v: str) -> str:
        h, _, m = v.partition(":")
        if not (h.isdigit() and m.isdigit() and 0 <= int(h) < 24 and 0 <= int(m) < 60):
            raise ValueError("reports.at must be HH:MM")
        return v


class StaleConfig(BaseModel):
    """Incidents closed automatically once they stop happening (resolved,
    with a note; a later finding opens a recurrence linked to it). Only
    unacknowledged low and medium ones: high and critical, acknowledged and
    muted incidents stay until someone closes them. 0 turns a level off."""

    low_hours: float = Field(24, ge=0)      # not seen for this long
    medium_hours: float = Field(72, ge=0)


class SshConfig(BaseModel):
    """How remote journal sources connect (remote.py)."""

    connect_timeout: int = Field(10, ge=1)
    # Keepalives: a link that stops answering is dropped after
    # interval x count seconds instead of hanging.
    keepalive_interval: int = Field(15, ge=1)
    keepalive_count: int = Field(3, ge=1)
    # A key of the monitor's own. Empty = ssh's defaults (with Tailscale
    # SSH no key is used at all).
    identity_file: str = ""
    # Least seconds between two reads of one remote journal (one ssh
    # connection each). Trigger lines reach the model this much later at most.
    poll_seconds: float = Field(10.0, ge=1)
    # Hard limit on one poll, in case ssh itself hangs.
    poll_timeout_seconds: float = Field(120.0, ge=10)
    # After a failed connection every source on that host waits, doubling
    # from backoff_start up to backoff_max seconds.
    backoff_start: float = Field(30.0, ge=1)
    backoff_max: float = Field(300.0, ge=1)


class HostConfig(BaseModel):
    target: str = ""  # ssh destination (user@host, an ssh config alias); default: the host's name
    # The watchdog posts once a host has been unreachable this long, and
    # again when it is back. 0 = never (the daily report still shows it).
    unavailable_alert_minutes: int = Field(15, ge=0)


class Settings(BaseModel):
    database: str = "data/log-monitor.sqlite3"
    # Who uses the web UI and the command line: their incident changes are
    # recorded as "<owner> (web UI)" and "<owner> (command line)".
    owner: str = "owner"
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)
    # INC-3: safety valve across all sources. Not dedupe: held-back
    # findings stay on their incidents and are sent on a later occurrence.
    max_escalations_per_hour: int = Field(20, ge=1)
    model: ModelConfig = Field(default_factory=ModelConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    # Sources marked archived (filled in from sources when loading). Their
    # ids stay reserved; unarchiving resumes one where it stopped.
    archived_sources: list[SourceConfig] = Field(default_factory=list)
    reports: ReportConfig = Field(default_factory=ReportConfig)
    stale: StaleConfig = Field(default_factory=StaleConfig)
    poll_seconds: float = Field(1.0, gt=0)
    ssh: SshConfig = Field(default_factory=SshConfig)
    hosts: dict[str, HostConfig] = Field(default_factory=dict)

    def host_config(self, name: str) -> HostConfig:
        return self.hosts.get(name) or HostConfig()

    @model_validator(mode="after")
    def _apply_default_slot(self) -> Settings:
        for s in self.sources:
            if s.model_slot is None:
                s.model_slot = self.model.default_slot
        return self

    @model_validator(mode="after")
    def _split_archived(self) -> Settings:
        if any(s.archived for s in self.sources):
            self.archived_sources = self.archived_sources + [s for s in self.sources if s.archived]
            self.sources = [s for s in self.sources if not s.archived]
        return self

    @model_validator(mode="after")
    def _unique_ids(self) -> Settings:
        # Archived ids count too: a new log must not take over an archived
        # one's incidents, cursors and history.
        ids = [s.id for s in self.sources + self.archived_sources]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate source ids: {sorted(dupes)}")
        return self

    def restart_settings(self) -> dict:
        """Everything a running monitor only reads at start: all but the
        sources and poll_seconds, which it applies live (pipeline.py)."""
        return self.model_dump(exclude={"sources", "archived_sources", "poll_seconds"})


def load_settings(path: str | Path) -> Settings:
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    settings = Settings.model_validate(data)
    # Relative database paths are relative to the config file.
    db = Path(settings.database)
    if not db.is_absolute():
        settings.database = str((path.parent / db).resolve())
    load_secrets_file(path.parent / ".env.secrets")
    return settings


def load_secrets_file(path: Path) -> None:
    """KEY=value lines; values already in the environment win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip("'\"")
        os.environ.setdefault(key, value)
