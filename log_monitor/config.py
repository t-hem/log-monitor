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
    max_tokens: int = 1024
    timeout_seconds: float = 60.0
    # Ask the server to constrain output to the JSON schema. Turn off for a
    # model or server that rejects response_format; validation still applies.
    structured_output: bool = True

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


class Settings(BaseModel):
    database: str = "data/log-monitor.sqlite3"
    model: ModelConfig = Field(default_factory=ModelConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    poll_seconds: float = Field(1.0, gt=0)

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
