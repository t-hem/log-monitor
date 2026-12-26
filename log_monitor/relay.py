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

Whom a message tags (``address``): the agent the model named as clearly
responsible (only one of the source's configured agents), else the app's
contact in Relay (``get_application_contact``, cached a few minutes), else
the source's ``escalation.mentions``. ``tagged_as`` in the payload records
which it was.

Files: paths in ``payload["attach"]`` (a log snapshot, a report) are
uploaded and sent as the message's ``files``. One upload goes with one
message, so each attempt uploads again. If an upload is refused (Relay's
storage is full) or the file is gone, the message goes without it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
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


CONTACT_TTL = 300.0  # seconds a contact lookup is reused
CONTACT_RETRY = 60.0  # after Relay could not answer


class Contacts:
    """Applications' contacts in Relay, set by Thomas in Relay's Settings."""

    def __init__(self, relay: ToolCaller, names: dict[str, str] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.relay = relay
        self.names = names or {}  # our app name -> Relay's, where they differ
        self.clock = clock
        self._cache: dict[str, tuple[float, str | None]] = {}

    def relay_name(self, app: str) -> str:
        return self.names.get(app, app)

    async def lookup(self, app: str) -> str | None:
        """The contact's username, or None while the app has none (not set,
        archived or deleted agent, or Relay could not say)."""
        name = self.relay_name(app)
        hit = self._cache.get(name)
        now = self.clock()
        if hit and hit[0] > now:
            return hit[1]
        result = await self.relay.call_tool("get_application_contact", {"application": name})
        kind = classify(result)
        if kind != "ok":
            log.warning("contact for %s: Relay %s: %s", name, kind, _error_text(str(result), 200))
            self._cache[name] = (now + CONTACT_RETRY, hit[1] if hit else None)
            return hit[1] if hit else None
        data = getattr(result, "data", None) or {}
        username = data.get("username") if data.get("state") == "set" else None
        if data.get("state") == "unavailable":
            log.warning("contact for %s is unavailable (%s): tagging the configured agents", name, data.get("problem"))
        self._cache[name] = (now + CONTACT_TTL, username)
        return username

    async def mentions(self, app: str, configured: list[str]) -> tuple[list[str], str]:
        """Whom to tag for an app that no model named an agent for:
        (usernames, "contact" or "configured")."""
        contact = await self.lookup(app)
        if contact:
            return [contact], "contact"
        return [m.lstrip("@") for m in configured], "configured"


class RelayNotifier:
    name = "relay"

    def __init__(self, relay: ToolCaller, default_target: str, username: str | None = None,
                 contacts: Contacts | None = None):
        self.relay = relay
        self.default_target = default_target
        self.username = username  # this agent's @name, so replies mention (and wake) it
        self.contacts = contacts

    async def address(self, payload: dict) -> dict:
        """The payload with ``mentions`` set to whom this message tags, and
        ``tagged_as`` saying why (responsible, contact or configured)."""
        if "type" not in payload or not payload["type"].startswith("log_monitor.") \
                or payload["type"] == "log_monitor.daily_report":
            return payload
        configured = payload.get("configured_mentions", payload.get("mentions") or [])
        if payload.get("responsible"):
            mentions, how = [payload["responsible"]], "responsible"
        elif self.contacts is not None and payload.get("app"):
            mentions, how = await self.contacts.mentions(payload["app"], configured)
        else:
            mentions, how = [m.lstrip("@") for m in configured], "configured"
        return {**payload, "configured_mentions": configured, "mentions": mentions, "tagged_as": how}

    async def _upload(self, path: str) -> tuple[str | None, str | None]:
        """(file ID, None) or (None, why it is not attached)."""
        upload = getattr(self.relay, "upload", None)
        name = os.path.basename(path)
        if upload is None:
            return None, f"{name} not attached: this relay-client cannot upload"
        if not os.path.isfile(path):
            return None, f"{name} not attached: the file is gone"
        try:
            info = await upload(path)
        except Exception as exc:  # refused (storage full, too big) or unreachable: send without it
            log.warning("upload of %s failed, sending without it: %s", name, exc)
            return None, f"{name} not attached: {str(exc)[:200] or type(exc).__name__}"
        fid = (info or {}).get("file_id")
        return (fid, None) if fid else (None, f"{name} not attached: no file ID returned")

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
        files, notes = [], []
        for path in (payload.get("attach") or [])[:10]:
            fid, why = await self._upload(path)
            if fid:
                files.append(fid)
            else:
                notes.append(why)
        if files:
            args["files"] = files
            args["message"] = _with_attachment_line(body, payload)
        result = await self.relay.call_tool(tool, args)
        kind = classify(result)
        if kind == "refused" and files:
            # Most likely a file it would not take (expired, storage): the
            # message matters more than the attachment.
            notes.append(f"files dropped after Relay refused them: {_error_text(str(result), 200)}")
            log.warning("Relay refused %s with files; sending without them", tool)
            args.pop("files")
            args["message"] = body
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
        if files:
            detail = f"{len(files)} file(s) attached; " + (detail or "")
        if notes:
            detail = "; ".join(notes) + "; " + (detail or "")
        return Delivery(ref=str(mid) if mid is not None else None, detail=detail)

    async def ack(self, message_id: int, status: str = "ack") -> bool:
        """Set this agent's acknowledgement status on someone's message."""
        result = await self.relay.call_tool("ack_message", {"message_id": message_id, "status": status})
        return classify(result) == "ok"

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


def _with_attachment_line(body: str, payload: dict) -> str:
    if payload.get("type") == "log_monitor.daily_report":
        line = "The full report is attached."
    else:
        line = ("Attached: the lines the model judged, as a file (values that look like secrets are "
                "replaced by [redacted]).")
    i = body.rfind("```json")
    if i < 0:
        return body + "\n" + line
    return body[:i] + line + "\n" + body[i:]
