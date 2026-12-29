"""Changes to config.yaml from the web UI, keeping its comments, anchors and
layout (round-trip YAML).

Every change is checked with the same rules the monitor uses (Settings)
before anything is written. The previous file is copied to
``data/config-history/`` first, and the new one replaces it atomically. The
running monitor sees the new file and applies source changes by itself
(pipeline.py, SRC-3).
"""

from __future__ import annotations

import io
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import LiteralScalarString, SingleQuotedScalarString

from log_monitor.config import SourceConfig, Settings

HISTORY_KEEP = 200  # copies of earlier config files kept


class ConfigError(Exception):
    def __init__(self, message: str, fields: list[dict] | None = None):
        super().__init__(message)
        self.fields = fields or []


def _yaml() -> YAML:
    y = YAML(typ="rt")
    y.preserve_quotes = True
    y.width = 4096  # never re-wrap long lines
    y.indent(mapping=2, sequence=4, offset=2)
    return y


_lock = threading.Lock()


class ConfigFile:
    def __init__(self, path: str | Path, history_dir: str | Path | None = None, clock=time.time):
        self.path = Path(path)
        self.history_dir = Path(history_dir) if history_dir else self.path.parent / "data" / "config-history"
        self.clock = clock

    # -- reading ---------------------------------------------------------------

    def load(self) -> CommentedMap:
        doc = _yaml().load(self.path.read_text(encoding="utf-8"))
        return doc if doc is not None else CommentedMap()

    # -- changes -----------------------------------------------------------------

    def add_sources(self, sources: list[dict]) -> list[str]:
        """Add new sources; return their ids. Only values that differ from
        the defaults are written, so the file stays readable."""
        def change(doc: CommentedMap) -> list[str]:
            seq = _seq(doc, "sources")
            ids = []
            for raw in sources:
                src = _check_source(raw)
                seq.append(_styled(_compact(src)))
                ids.append(src.id)
            return ids
        return self._edit(change)

    def update_source(self, source_id: str, data: dict) -> None:
        """Replace one source's settings (archived or not). Values that did
        not change keep their place, comments and anchors."""
        def change(doc: CommentedMap) -> None:
            seq, i = _find(doc, source_id)
            src = _check_source(data)
            if src.id != source_id:
                raise ConfigError("a log's id can't be changed: its incidents, cursors and history are kept under it")
            esc = seq[i].get("escalation")
            new = _compact(src, keep=set(seq[i].keys()), keep_escalation=set(esc.keys()) if isinstance(esc, dict) else set())
            _merge(seq[i], new)
        self._edit(change)

    def archive(self, source_id: str) -> None:
        """Marked in place (the entry and its comments stay where they are)."""
        def change(doc: CommentedMap) -> None:
            seq, i = _find(doc, source_id)
            node = seq[i]
            if node.get("archived"):
                raise ConfigError(f"{source_id} is already archived")
            # Right after the id: a comment after the entry belongs to its last
            # key in the file, and must stay there.
            node.insert(1, "archived", True)
            node.insert(2, "archived_at", datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%dT%H:%M"))
        self._edit(change)

    def unarchive(self, source_id: str) -> None:
        def change(doc: CommentedMap) -> None:
            seq, i = _find(doc, source_id)
            node = seq[i]
            if not node.get("archived"):
                raise ConfigError(f"{source_id} is not archived")
            node.pop("archived", None)
            node.pop("archived_at", None)
        self._edit(change)

    def update_settings(self, section: str, values: dict) -> None:
        """Replace one top-level section (model, notifier, reports, ssh,
        hosts) or a top-level value (poll_seconds, max_escalations_per_hour)."""
        if section in ("sources", "archived_sources", "database"):
            raise ConfigError(f"{section} can't be changed here")
        if section not in Settings.model_fields:
            raise ConfigError(f"unknown setting {section!r}")

        def change(doc: CommentedMap) -> None:
            value = values.get("value") if set(values) == {"value"} else values
            old = doc.get(section)
            if isinstance(value, dict):
                value = _without_defaults(section, value, old if isinstance(old, dict) else {})
            if old is None and (value == {} or value == Settings.model_fields[section].default):
                return  # not in the file and still the default: leave it out
            if isinstance(value, dict) and isinstance(old, CommentedMap):
                _merge(old, value, drop_missing=True)
            else:
                doc[section] = _styled(value)
        self._edit(change)

    # -- the write ------------------------------------------------------------------

    def _edit(self, change):
        with _lock:
            doc = self.load()
            result = change(doc)
            buf = io.StringIO()
            _yaml().dump(doc, buf)
            text = buf.getvalue()
            check(text)
            if self.path.exists() and text == self.path.read_text(encoding="utf-8"):
                return result  # nothing changed: no write, no copy
            self._backup()
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            if self.path.exists():
                shutil.copymode(self.path, tmp)
            os.replace(tmp, self.path)
            return result

    def _backup(self) -> None:
        if not self.path.exists():
            return
        self.history_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(self.clock()).strftime("%Y%m%d-%H%M%S-%f")
        shutil.copy2(self.path, self.history_dir / f"config-{stamp}.yaml")
        old = sorted(self.history_dir.glob("config-*.yaml"))
        for p in old[:-HISTORY_KEEP]:
            p.unlink(missing_ok=True)


def check(text: str) -> Settings:
    """The new file must load the way the monitor loads it."""
    try:
        data = yaml.safe_load(text) or {}
        return Settings.model_validate(data)
    except yaml.YAMLError as exc:
        raise ConfigError(f"the new config is not valid YAML: {exc}") from None
    except ValidationError as exc:
        fields = _fields(exc)
        raise ConfigError("the change is not valid: " + "; ".join(f"{f['path']}: {f['message']}" for f in fields),
                          fields) from None


def _check_source(raw: dict) -> SourceConfig:
    try:
        return SourceConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError("the log's settings are not valid", _fields(exc)) from None


def _fields(exc: ValidationError) -> list[dict]:
    return [{"path": ".".join(str(p) for p in e["loc"]) or "(log)", "message": e["msg"]} for e in exc.errors()]


def _seq(doc: CommentedMap, key: str) -> CommentedSeq:
    if not isinstance(doc.get(key), list):
        doc[key] = CommentedSeq()
    return doc[key]


def _find(doc: CommentedMap, source_id: str) -> tuple[CommentedSeq, int]:
    for key in ("sources", "archived_sources"):
        seq = doc.get(key) or []
        for i, node in enumerate(seq):
            if isinstance(node, dict) and node.get("id") == source_id:
                return seq, i
    raise ConfigError(f"no log {source_id!r}")


_ORDER = ["id", "app", "location", "journal", "host", "interval_seconds", "start_at", "paused", "model_slot",
          "trigger_patterns", "ignore_patterns", "error_patterns", "instructions", "drop_findings", "escalation", "max_window_lines",
          "max_window_chars", "archived", "archived_at"]


def _compact(src: SourceConfig, keep: set[str] | None = None,
             keep_escalation: set[str] | None = None) -> dict[str, Any]:
    """The source as plain values, without the ones left at their defaults
    (unless the file already sets them: ``keep``)."""
    keep = keep or set()
    full = src.model_dump(mode="json")
    default = SourceConfig.model_validate({"id": src.id, "location": "x"}).model_dump(mode="json")
    out: dict[str, Any] = {}
    for key in _ORDER + [k for k in full if k not in _ORDER]:
        if key not in full:
            continue
        value = full[key]
        if key == "app" and value == src.id and "app" not in keep:
            continue
        if key == "escalation":
            dflt = default["escalation"]
            value = {k: v for k, v in value.items()
                     if v != dflt[k] or k in ("target", "mentions") or k in (keep_escalation or ())}
        if key in ("location", "journal", "host", "archived_at", "archived") and not value and key not in keep:
            continue
        if key not in ("id", "location", "journal", "escalation") and value == default.get(key) and key not in keep:
            continue
        out[key] = value
    return out


def _merge(node: CommentedMap, new: dict, drop_missing: bool = True) -> None:
    """Make ``node`` equal ``new`` while keeping unchanged values as they are
    (their comments, flow style and anchors)."""
    if drop_missing:
        for key in [k for k in node if k not in new]:
            del node[key]
    for key, value in new.items():
        old = node.get(key)
        if _plain(old) == value:
            continue
        if isinstance(old, CommentedMap) and isinstance(value, dict):
            _merge(old, value, drop_missing=True)
        elif isinstance(old, CommentedSeq) and isinstance(value, list):
            fa = old.fa.flow_style()
            old.clear()
            old.extend(value)
            if fa:
                old.fa.set_flow_style()
        elif key in node:
            node[key] = _styled(value)
        else:  # a new key goes where it belongs in the entry, not at its end
            keys = list(new)
            before = [k for k in node if k in keys and keys.index(k) < keys.index(key)]
            pos = list(node).index(before[-1]) + 1 if before else 0
            node.insert(pos, key, _styled(value))


_PLAIN_IN_FLOW = re.compile(r"[A-Za-z0-9_.@/~+=-]+(?: [A-Za-z0-9_.@/~+=-]+)*")


def _flow_item(value: Any) -> Any:
    """A string inside a one-line [list] or {map} is quoted unless it is
    plainly safe there: commas, brackets, ?, :, # and quotes would otherwise
    break the YAML (e.g. a regex like '(?!0;)')."""
    if isinstance(value, str) and not _PLAIN_IN_FLOW.fullmatch(value):
        return SingleQuotedScalarString(value)
    return value


def _styled(value: Any, top: bool = True) -> Any:
    """New values in the file's own style: multi-line text as a | block,
    short lists and small maps (escalation, journal) on one line."""
    if isinstance(value, str):
        return LiteralScalarString(value if value.endswith("\n") else value + "\n") if "\n" in value else value
    if isinstance(value, list):
        if all(not isinstance(v, (dict, list)) and "\n" not in str(v) for v in value):
            seq = CommentedSeq(_flow_item(v) for v in value)
            seq.fa.set_flow_style()
            return seq
        seq = CommentedSeq(_styled(v, False) for v in value)
        if all(not isinstance(v, (dict, list)) and "\n" not in str(v) for v in value):
            seq.fa.set_flow_style()
        return seq
    if isinstance(value, dict):
        m = CommentedMap((k, _styled(v, False)) for k, v in value.items())
        if not top and all(not isinstance(v, dict) and "\n" not in str(v) for v in value.values()):
            m = CommentedMap((k, _flow_item(v) if not isinstance(v, list) else _styled(v, False))
                             for k, v in value.items())
            m.fa.set_flow_style()
        return m
    return value


def _without_defaults(section: str, value: dict, old: dict) -> dict:
    """Leave out values at their defaults, unless the file already sets them."""
    from pydantic import BaseModel

    from log_monitor.config import HostConfig

    ann = Settings.model_fields[section].annotation
    if isinstance(ann, type) and issubclass(ann, BaseModel):
        default = ann().model_dump(mode="json")
        return {k: v for k, v in value.items() if k in old or k not in default or v != default[k]}
    if section == "hosts":
        default = HostConfig().model_dump(mode="json")
        return {name: {k: v for k, v in (cfg or {}).items()
                       if k in ((old.get(name) or {}) if isinstance(old.get(name), dict) else {}) or v != default.get(k)}
                for name, cfg in value.items()}
    return value


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, str):
        return str(value)
    return value
