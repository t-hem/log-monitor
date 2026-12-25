"""Relay as the monitor's only way out (ESC-1), through the relay-client
package (Relay's /mcp endpoint and /v1/agent WebSocket).

Sending an escalation needs no model: it is a direct ``post_to_channel`` or
``send_dm`` tool call. From the result:

- ``failure``: None, "unreachable" (safe to repeat), "no_answer" (may have
  been delivered; Relay has no idempotency key, so the outbox looks for it
  before sending again) or "refused" (stays refused until something
  changes, so it is not retried);
- ``data["message_id"]``: the new message's ID, which a follow-up uses as
  ``reply_to``; ``data["wakes"]``: whether recipients were woken.

Older relay-client versions without ``failure``/``data`` are read from the
result text instead (``classify``, ``message_id_from``).

``find_sent`` looks through the target conversation for a message carrying
the incident ID, for the uncertain case.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Protocol

from log_monitor.escalate import Delivery, NotifierError, NotifierRefused, NotifierUncertain

log = logging.getLogger("log_monitor")

_MESSAGE_ID_RE = re.compile(r"Message ID:\s*(\d+)", re.I)
_HISTORY_ID_RE = re.compile(r"^\[(\d+) ·", re.M)  # transcript lines: "[121 · 17:05 · @Wren ..."
_WAKE_RE = re.compile(r"^Wake:\s*(.+)$", re.M)


class ToolCaller(Protocol):
    """What the monitor needs from relay_client.RelayClient."""

    async def call_tool(self, name: str, arguments: dict[str, Any] | str | None = None) -> Any: ...


def classify(result: Any) -> str:
    """ok | unreachable | no_answer | refused, from a relay_client ToolResult."""
    failure = getattr(result, "failure", None)
    if failure in ("unreachable", "no_answer", "refused"):
        return failure
    if not getattr(result, "is_error", False):
        return "ok"
    text = str(result)
    if "can't be reached" in text:
        return "unreachable"
    if "didn't answer" in text:
        return "no_answer"
    return "refused"


def message_id_from(text: str) -> int | None:
    m = _MESSAGE_ID_RE.search(text)
    return int(m.group(1)) if m else None


class RelayNotifier:
    name = "relay"

    def __init__(self, relay: ToolCaller, default_target: str, username: str | None = None):
        self.relay = relay
        self.default_target = default_target
        self.username = username  # this agent's @name, so replies mention (and wake) it

    def _target(self, payload: dict) -> str:
        target = payload.get("target") or self.default_target
        if not target:
            raise NotifierError("no Relay target: set escalation.target on the source or notifier.default_target")
        return target

    async def send(self, payload: dict, body: str, reply_to: str | None) -> Delivery:
        target = self._target(payload)
        if target.startswith("#"):
            tool, args = "post_to_channel", {"channel": target, "message": body}
        else:
            tool, args = "send_dm", {"recipient_id": target, "message": body}
        if reply_to and reply_to.isdigit():
            args["reply_to"] = int(reply_to)
        result = await self.relay.call_tool(tool, args)
        kind = classify(result)
        if kind == "unreachable":
            raise NotifierError(f"Relay can't be reached ({tool} to {target})")
        if kind == "no_answer":
            raise NotifierUncertain(f"Relay didn't answer {tool} to {target}; it may have been delivered")
        if kind == "refused":
            # Certain and lasting (bad target, missing permission): stop
            # retrying; the outbox keeps it visible as failed.
            raise NotifierRefused(f"Relay refused {tool} to {target}: {_error_text(str(result))}")
        text = str(result)
        data = getattr(result, "data", None) or {}
        mid = data.get("message_id")
        if mid is None:
            mid = message_id_from(text)
        if mid is None:
            log.warning("Relay accepted %s to %s but returned no message ID", tool, target)
        if "wakes" in data:
            detail = "wakes: " + json.dumps(data["wakes"], default=str)[:300]
        else:
            wake = _WAKE_RE.search(text)
            detail = wake.group(1).strip() if wake else None
        return Delivery(ref=str(mid) if mid is not None else None, detail=detail)

    async def find_sent(self, payload: dict) -> Delivery | None:
        target = self._target(payload)
        result = await self.relay.call_tool(
            "get_conversation_history", {"recipient_or_channel": target, "limit": 50}
        )
        kind = classify(result)
        if kind in ("unreachable", "no_answer"):
            raise NotifierError(f"cannot check {target} for an earlier send: Relay {kind}")
        if kind == "refused":
            return None
        return find_in_history(str(result), payload)


def find_in_history(history: str, payload: dict) -> Delivery | None:
    """The ID of the newest message in a transcript that carries this
    payload's incident ID and kind of message."""
    marker = "[log-monitor] Update" if payload["type"].endswith("follow_up") else "[log-monitor]"
    found = None
    starts = [(m.start(), int(m.group(1))) for m in _HISTORY_ID_RE.finditer(history)]
    for i, (pos, mid) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(history)
        chunk = history[pos:end]
        if payload["incident_id"] in chunk and marker in chunk:
            found = mid
    return Delivery(ref=str(found), detail="found in conversation after an uncertain send") if found else None


def _error_text(text: str, limit: int = 300) -> str:
    """The error part of a Relay tool result, without the context header
    (who you are, your role) that comes first."""
    i = text.find("## Error")
    if i >= 0:
        text = text[i:].split("\n", 1)[-1]
    return " ".join(text.split())[:limit]
