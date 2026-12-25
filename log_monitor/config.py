"""Settings: sources and the model, loaded from a YAML file.

Secrets never live in the config file (SAF-4). The model's API key is read
from the environment variable named by ``model.api_key_env``, which may also
be set in a ``.env.secrets`` file next to the config.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

DEFAULT_TRIGGERS = ["Traceback", "FATAL"]  # regexes


class JournalConfig(BaseModel):
    unit: str  # e.g. switchboard.service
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


class SourceConfig(BaseModel):
    id: str
    location: str = ""  # file, glob or directory
    journal: JournalConfig | None = None  # or a systemd unit instead (SRC-5)
    interval_seconds: int = Field(30, ge=15, le=60)
    trigger_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_TRIGGERS))
    ignore_patterns: list[str] = Field(default_factory=list)
    instructions: str = ""
    # Where to begin a file seen for the first time when the source starts:
    # "end" skips what is already there, "beginning" reads it all. Files that
    # appear later (new or rotated) are always read from the beginning.
    start_at: Literal["end", "beginning"] = "end"
    paused: bool = False
    max_window_lines: int = Field(200, ge=1)
    max_window_chars: int = Field(24_000, ge=200)
    escalation: EscalationConfig = Field(default_factory=EscalationConfig)
    # llama.cpp slot to pin this source's calls to (id_slot), so its prompt
    # cache stays warm: e.g. slot 0 for dense Lumi logs, slot 1 for the rest.
    # Sources on different slots are evaluated in parallel; None = any slot.
    model_slot: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def _one_location(self) -> "SourceConfig":
        if bool(self.location) == bool(self.journal):
            raise ValueError(f"source {self.id!r}: set exactly one of location or journal")
        return self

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
    # Relay sender IDs (agt_..., or "thomas" for Relay's web page, which has
    # no login) allowed to resolve, mute or unmute incidents from a reply.
    # Anyone may acknowledge. Empty = anyone may do everything.
    allowed_senders: list[str] = Field(default_factory=list)


class Settings(BaseModel):
    database: str = "data/log-monitor.sqlite3"
    notifier: NotifierConfig = Field(default_factory=NotifierConfig)
    # INC-3: safety valve across all sources. Not dedupe: held-back
    # findings stay on their incidents and are sent on a later occurrence.
    max_escalations_per_hour: int = Field(20, ge=1)
    model: ModelConfig = Field(default_factory=ModelConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    poll_seconds: float = Field(1.0, gt=0)

    @model_validator(mode="after")
    def _apply_default_slot(self) -> "Settings":
        for s in self.sources:
            if s.model_slot is None:
                s.model_slot = self.model.default_slot
        return self

    @field_validator("sources")
    @classmethod
    def _unique_ids(cls, v: list[SourceConfig]) -> list[SourceConfig]:
        ids = [s.id for s in v]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate source ids: {sorted(dupes)}")
        return v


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
