"""Incidents and the send decision (INC-1 to INC-5, ESC-3).

A finding belongs to an incident by ``incident_key`` within its source. The
only dedupe is INC-2: *has this incident already been sent, and not been
resolved since?*

- No unresolved incident for the key: open one. If an earlier incident with
  that key was resolved, the new one links to it (``recurrence_of``): the fix
  did not hold, so it is sent again however recently it was resolved.
- No unresolved incident, but every cited line was written (by its
  timestamp) before the last incident with that key was resolved: the lines
  were only read late (a backlog). They are added to that resolved incident
  as ``before_fix`` and nothing is sent. Lines without timestamps count as a
  recurrence.
- Unresolved and never sent (state ``open``): send once the finding reaches
  the source's ``min_severity`` (and the model did not say ``ignore``),
  unless the source has already sent ``max_per_hour`` new incidents this
  hour or the global hourly cap (INC-3) is reached; then it stays open and
  goes out on a later occurrence. A noise finding from a source that wrote
  fewer than ``noise_min_lines_per_hour`` lines in the last hour is not sent.
- Already sent (``escalated`` or ``acknowledged``): record the occurrence and
  evidence only. If severity rises, one short follow-up goes out (ESC-3).
- ``muted``: record only.

Everything happens in one transaction, and a send is an outbox row written
in that same transaction, so a crash can neither lose a send nor make two.
Times come from the caller, so replay mode can use log time.
"""

from __future__ import annotations

import json
import logging
import re
import socket
from dataclasses import dataclass
from datetime import UTC, datetime

from log_monitor.analysis import Finding, OpenIncident
from log_monitor.config import SEVERITY_RANK, Settings, SourceConfig
from log_monitor import snapshot
from log_monitor.db import Database
from log_monitor.timestamps import newest_written

log = logging.getLogger("log_monitor")

EVIDENCE_KEEP_FIRST = 5
EVIDENCE_KEEP_NEWEST = 20
PAYLOAD_EVIDENCE = 10
# A severity rise this soon after the first message is recorded but not sent
# as a follow-up: the first message is still fresh, and a burst of follow-ups
# right after it is noise.
FOLLOW_UP_QUIET_SECONDS = 15 * 60
PROMPT_INCIDENTS = 20
UNRESOLVED = ("open", "escalated", "acknowledged", "muted")
STALE_ACTOR = "log-monitor (stale)"

RESOLVE_GUIDANCE = (
    "Reply to this message to update the incident{mention}: \"resolved: <what fixed it>\" once "
    "the app no longer shows the error (if the fix needs a restart, only after the "
    "restart), \"ack\" when you start on it, or \"mute: <why>\" if it is harmless. "
    "An acknowledgement status on this message works too: investigating or in_progress "
    "(acknowledged), resolved, duplicate, or false_positive / expected (muted). "
    "If it happens again after being resolved, it is reported again as a recurrence."
)


def responsible_agent(finding: Finding, candidates: list[str]) -> str | None:
    """The agent the model named as clearly responsible, if it is one of the
    source's configured agents (as written there); otherwise None. A name
    the model made up, or one outside the list, is never tagged."""
    named = (getattr(finding, "responsible_agent", "") or "").strip().lstrip("@").casefold()
    if not named or len(candidates) < 2:  # with one agent there is no choice to make
        return None
    for c in candidates:
        if c.lstrip("@").casefold() == named:
            return c.lstrip("@")
    return None


@dataclass
class Outcome:
    incident_id: int
    action: str  # escalated | follow_up | recorded | below_threshold | held | muted | before_fix
    recurrence_of: int | None = None
    outbox_id: int | None = None


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class IncidentError(Exception):
    pass


class IncidentStore:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings

    # -- the model's view (MOD-1) -------------------------------------------

    def open_for_prompt(self, source_id: str) -> list[OpenIncident]:
        rows = self.db.query(
            "SELECT i.incident_key, i.summary, i.state,"
            " (SELECT COALESCE(e.actor || ': ', '') || COALESCE(e.detail, '') FROM incident_events e"
            "  WHERE e.incident_id = i.id AND e.kind = 'muted' ORDER BY e.id DESC LIMIT 1) AS mute_reason"
            " FROM incidents i WHERE i.source_id = ? AND i.state != 'resolved'"
            " ORDER BY i.last_seen DESC LIMIT ?",
            (source_id, PROMPT_INCIDENTS),
        )
        return [OpenIncident(r["incident_key"], r["summary"], r["state"],
                             (r["mute_reason"] or "")[:300] if r["state"] == "muted" else "")
                for r in rows]

    # -- findings -----------------------------------------------------------

    def record(
        self,
        source: SourceConfig,
        finding: Finding,
        evidence: list[tuple[str, str]],  # (evidence id, line text), as cited
        now: float,
        locations: list[str] | None = None,  # files or units the lines came from
        recent_lines: int | None = None,  # lines the source wrote in the last hour, if known
        snapshot_lines: list[str] | None = None,  # the judged window, attached to a first escalation
    ) -> Outcome:
        locations = locations or []
        esc = source.escalation
        with self.db.tx() as c:
            row = c.execute(
                "SELECT * FROM incidents WHERE source_id = ? AND incident_key = ? AND state != 'resolved'",
                (source.id, finding.incident_key),
            ).fetchone()
            raised = False
            if row is None:
                prev = c.execute(
                    "SELECT id, resolved_at, resolved_by, last_seen FROM incidents WHERE source_id = ?"
                    " AND incident_key = ? AND state = 'resolved' ORDER BY resolved_at DESC LIMIT 1",
                    (source.id, finding.incident_key),
                ).fetchone()
                written = newest_written([t for _e, t in evidence])
                # A stale close (close_stale) fixed nothing: only lines from
                # before the incident was last seen are old ones read again.
                fixed_at = prev and (prev["last_seen"] if prev["resolved_by"] == STALE_ACTOR else prev["resolved_at"])
                if prev and fixed_at and written is not None and written <= fixed_at:
                    # Every cited line was written before the fix and only
                    # read after it (backlog, restart catch-up): the problem
                    # did not come back. Keep the lines with the old incident.
                    _add_evidence(c, prev["id"], evidence, now)
                    _event(c, prev["id"], now, "before_fix",
                           f"lines written up to {_iso(written)}, before it was resolved, were read after: "
                           f"{finding.observation}")
                    return Outcome(prev["id"], "before_fix", None)
                recurrence_of = prev["id"] if prev else None
                cur = c.execute(
                    "INSERT INTO incidents (source_id, incident_key, state, severity, category, summary,"
                    " first_seen, last_seen, occurrences, recurrence_of)"
                    " VALUES (?, ?, 'open', ?, ?, ?, ?, ?, 1, ?)",
                    (source.id, finding.incident_key, finding.severity, finding.category,
                     finding.observation, now, now, recurrence_of),
                )
                inc_id = int(cur.lastrowid)
                state = "open"
                severity = finding.severity
                detail = f"recurrence of #{recurrence_of}" if recurrence_of else None
                _event(c, inc_id, now, "opened", detail)
            else:
                inc_id, state, recurrence_of = row["id"], row["state"], row["recurrence_of"]
                raised = SEVERITY_RANK[finding.severity] > SEVERITY_RANK[row["severity"]]
                severity = finding.severity if raised else row["severity"]
                c.execute(
                    "UPDATE incidents SET severity = ?, category = ?, summary = ?, last_seen = ?,"
                    " occurrences = occurrences + 1 WHERE id = ?",
                    (severity, finding.category, finding.observation, now, inc_id),
                )
                _event(c, inc_id, now, "occurrence", f"{finding.severity}: {finding.observation}")
            _add_evidence(c, inc_id, evidence, now)

            if state == "muted":
                return Outcome(inc_id, "muted", recurrence_of)

            if state in ("escalated", "acknowledged"):
                escalated_at = c.execute("SELECT escalated_at FROM incidents WHERE id = ?", (inc_id,)).fetchone()[0]
                if raised and escalated_at is not None and now - escalated_at < FOLLOW_UP_QUIET_SECONDS:
                    _event(c, inc_id, now, "severity_raised", f"to {severity}, too soon after the first message to send")
                    return Outcome(inc_id, "recorded", recurrence_of)
                if raised:
                    payload = self._payload(c, inc_id, source, finding, evidence, locations, kind="follow_up")
                    ob = _enqueue(c, inc_id, "follow_up", payload, now)
                    _event(c, inc_id, now, "follow_up", f"severity rose to {severity}")
                    return Outcome(inc_id, "follow_up", recurrence_of, ob)
                return Outcome(inc_id, "recorded", recurrence_of)

            # state == "open": never sent.
            # Noise is reported at low severity by design (it buries problems
            # rather than being one); the app's owner still needs to hear of it.
            noise = finding.category == "noise" and finding.suggested_action == "escalate"
            if finding.category == "noise" and recent_lines is not None and recent_lines < esc.noise_min_lines_per_hour:
                # A share of a quiet log is a handful of lines: nothing is buried.
                _event(c, inc_id, now, "quiet_source",
                       f"{recent_lines} line(s) in the last hour, under {esc.noise_min_lines_per_hour}: not sent")
                return Outcome(inc_id, "below_threshold", recurrence_of)
            below = SEVERITY_RANK[severity] < SEVERITY_RANK[esc.min_severity] and not noise
            if below or finding.suggested_action == "ignore":
                return Outcome(inc_id, "below_threshold", recurrence_of)
            sent_last_hour = c.execute(
                "SELECT COUNT(*) FROM outbox WHERE kind = 'escalation' AND created_at > ?",
                (now - 3600,),
            ).fetchone()[0]
            if sent_last_hour >= self.settings.max_escalations_per_hour:
                _event(c, inc_id, now, "held", "global hourly escalation cap reached")
                return Outcome(inc_id, "held", recurrence_of)
            from_source = c.execute(
                "SELECT COUNT(*) FROM outbox o JOIN incidents i ON i.id = o.incident_id"
                " WHERE o.kind = 'escalation' AND o.created_at > ? AND i.source_id = ?",
                (now - 3600, source.id),
            ).fetchone()[0]
            if from_source >= esc.max_per_hour:
                _event(c, inc_id, now, "held", f"{source.id} sent {from_source} escalations in the last hour")
                return Outcome(inc_id, "held", recurrence_of)
            payload = self._payload(c, inc_id, source, finding, evidence, locations, kind="escalation")
            if snapshot_lines and self.settings.notifier.attach_snapshots:
                try:
                    snap = snapshot.write(snapshot.snapshot_dir(self.settings.database), inc_id, source.id,
                                          payload["host"], snapshot_lines, now)
                except OSError as exc:
                    log.warning("inc_%04d: could not write a log snapshot: %s", inc_id, exc)
                else:
                    if snap is not None:
                        payload["attach"] = [str(snap)]
            ob = _enqueue(c, inc_id, "escalation", payload, now)
            c.execute("UPDATE incidents SET state = 'escalated', escalated_at = ? WHERE id = ?", (now, inc_id))
            _event(c, inc_id, now, "escalated", f"outbox #{ob}")
            return Outcome(inc_id, "escalated", recurrence_of, ob)

    def _payload(self, c, inc_id, source: SourceConfig, finding: Finding, evidence, files, *, kind: str) -> dict:
        inc = c.execute("SELECT * FROM incidents WHERE id = ?", (inc_id,)).fetchone()
        prev = None
        if inc["recurrence_of"]:
            prev = c.execute(
                "SELECT id, resolved_at, resolution_note FROM incidents WHERE id = ?", (inc["recurrence_of"],)
            ).fetchone()
        esc = source.escalation
        host = source.host or socket.gethostname()
        if source.journal is not None:
            locations = [f"{host}:journal:{source.journal.scope}:{source.journal.unit}"]
        else:
            locations = sorted(set(files)) or [source.location]
        return {
            "type": "log_monitor.escalation" if kind == "escalation" else "log_monitor.follow_up",
            "incident_id": f"inc_{inc_id:04d}",
            "source": source.id,
            "host": host,
            "incident_key": inc["incident_key"],
            "severity": inc["severity"],
            "category": inc["category"],
            "summary": finding.observation,
            "first_seen": _iso(inc["first_seen"]),
            "occurrences": inc["occurrences"],
            "evidence": [{"id": e, "line": t} for e, t in evidence[:PAYLOAD_EVIDENCE]],
            "log_locations": locations,
            "target": esc.target,
            "app": source.app,
            # Configured agents; the notifier may tag the app's Relay contact
            # instead (relay.py) and records whom it tagged in tagged_as.
            "mentions": esc.mentions,
            "responsible": responsible_agent(finding, esc.mentions),
            "recurrence_of": (
                {"incident_id": f"inc_{prev['id']:04d}", "resolved_at": _iso(prev["resolved_at"]),
                 "resolution_note": prev["resolution_note"]}
                if prev else None
            ),
            "jev_decision": None,
        }

    # -- state changes from people and agents (UI-2, later ESC-5) ------------

    # ``by`` is who made the change: a Relay username, or "<owner> (web UI)" (Settings.owner).

    def acknowledge(self, inc_id: int, now: float, note: str | None = None, by: str | None = None) -> None:
        self._transition(inc_id, now, "acknowledged", {"escalated"}, note, by=by)

    def resolve(self, inc_id: int, now: float, note: str | None = None, by: str | None = None) -> None:
        with self.db.tx() as c:
            row = self._get(c, inc_id)
            if row["state"] == "resolved":
                raise IncidentError(f"incident {inc_id} is already resolved")
            c.execute(
                "UPDATE incidents SET state = 'resolved', resolved_at = ?, resolution_note = ?, resolved_by = ?"
                " WHERE id = ?",
                (now, note, by, inc_id),
            )
            _event(c, inc_id, now, "resolved", note, by)

    def mute(self, inc_id: int, now: float, note: str | None = None, by: str | None = None) -> None:
        self._transition(inc_id, now, "muted", {"open", "escalated", "acknowledged"}, note, by=by)

    def unmute(self, inc_id: int, now: float, by: str | None = None) -> None:
        # Back to open: the next finding may send it (it was never resolved).
        self._transition(inc_id, now, "open", {"muted"}, None, kind="unmuted", by=by)

    def reopen(self, inc_id: int, now: float, note: str | None = None, by: str | None = None) -> None:
        """Undo a resolve made by mistake. A real recurrence opens a new
        incident by itself (record), so this is only for corrections."""
        with self.db.tx() as c:
            row = self._get(c, inc_id)
            if row["state"] != "resolved":
                raise IncidentError(f"incident {inc_id} is {row['state']}, not resolved")
            newer = c.execute("SELECT id FROM incidents WHERE recurrence_of = ? LIMIT 1", (inc_id,)).fetchone()
            if newer is not None:
                raise IncidentError(f"incident {inc_id} came back as inc_{newer['id']:04d}; change that one instead")
            # Back to escalated if it was sent: "open" means never sent, and
            # its next sighting would go out again as a new escalation.
            state = "escalated" if row["escalated_at"] is not None else "open"
            c.execute("UPDATE incidents SET state = ?, resolved_at = NULL, resolution_note = NULL,"
                      " resolved_by = NULL WHERE id = ?", (state, inc_id))
            _event(c, inc_id, now, "reopened", note, by)

    def note(self, inc_id: int, now: float, detail: str, by: str | None = None) -> None:
        """Record something said about an incident that changes nothing."""
        with self.db.tx() as c:
            self._get(c, inc_id)
            _event(c, inc_id, now, "reply", detail, by)

    def close_stale(self, now: float, low_hours: float, medium_hours: float) -> list[int]:
        """Resolve unacknowledged low and medium incidents that have not been
        seen for a while (Settings.stale). High and critical, acknowledged
        and muted ones are left alone, and so is any incident whose
        escalation has not been delivered (pending or refused). A later finding with the same key
        opens a recurrence linked to the closed one, as after any resolve."""
        closed = []
        for severity, hours in (("low", low_hours), ("medium", medium_hours)):
            if not hours:
                continue
            note = f"Closed automatically: not seen for {hours:g} h and not acknowledged."
            with self.db.tx() as c:
                # Not while an escalation is still waiting in the outbox or was
                # refused: nobody has been told, so nobody could acknowledge it.
                rows = c.execute(
                    "SELECT id FROM incidents i WHERE state IN ('open', 'escalated') AND severity = ?"
                    " AND last_seen < ? AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.incident_id = i.id"
                    " AND o.sent_at IS NULL)", (severity, now - hours * 3600)).fetchall()
                for r in rows:
                    c.execute("UPDATE incidents SET state = 'resolved', resolved_at = ?, resolution_note = ?,"
                              " resolved_by = ? WHERE id = ?", (now, note, STALE_ACTOR, r["id"]))
                    _event(c, r["id"], now, "resolved", note, STALE_ACTOR)
                    closed.append(r["id"])
        return closed

    def _transition(self, inc_id, now, new_state, allowed, note, kind=None, by=None) -> None:
        with self.db.tx() as c:
            row = self._get(c, inc_id)
            if row["state"] not in allowed:
                raise IncidentError(f"incident {inc_id} is {row['state']}, cannot become {new_state}")
            c.execute("UPDATE incidents SET state = ? WHERE id = ?", (new_state, inc_id))
            _event(c, inc_id, now, kind or new_state, note, by)

    @staticmethod
    def _get(c, inc_id: int):
        row = c.execute("SELECT * FROM incidents WHERE id = ?", (inc_id,)).fetchone()
        if row is None:
            raise IncidentError(f"no incident {inc_id}")
        return row

    # -- replies from Relay (ESC-5) -----------------------------------------

    def apply_reply(self, text: str, now: float, reply_to_ref: str | None = None,
                    by: str | None = None) -> ReplyResult | None:
        """Act on a reply to an escalation. The incident is found from the
        message it replies to, else an ``inc_0042`` id in the text. Returns
        None if no incident could be found."""
        inc_id = None
        if reply_to_ref:
            rows = self.db.query("SELECT incident_id FROM outbox WHERE delivery_ref = ?", (reply_to_ref,))
            inc_id = rows[0]["incident_id"] if rows else None
        if inc_id is None:
            m = INCIDENT_ID_RE.search(text)
            inc_id = int(m.group(1)) if m else None
        if inc_id is None:
            return None
        action, note = parse_reply(text)
        try:
            if action == "resolve":
                self.resolve(inc_id, now, note, by)
            elif action == "acknowledge":
                self.acknowledge(inc_id, now, note, by)
            elif action == "mute":
                self.mute(inc_id, now, note, by)
            elif action == "unmute":
                self.unmute(inc_id, now, by)
            else:
                with self.db.tx() as c:
                    self._get(c, inc_id)
                    _event(c, inc_id, now, "reply", text[:2000], by)
        except IncidentError as exc:
            return ReplyResult(inc_id, action, note, error=str(exc))
        return ReplyResult(inc_id, action, note)

    # -- reading ------------------------------------------------------------

    def list(self, states: tuple[str, ...] = UNRESOLVED, source_id: str | None = None) -> list[dict]:
        marks = ",".join("?" * len(states))
        sql = f"SELECT * FROM incidents WHERE state IN ({marks})"
        args: tuple = tuple(states)
        if source_id:
            sql += " AND source_id = ?"
            args += (source_id,)
        return self.db.query(sql + " ORDER BY last_seen DESC", args)

    def get(self, inc_id: int) -> dict:
        rows = self.db.query("SELECT * FROM incidents WHERE id = ?", (inc_id,))
        if not rows:
            raise IncidentError(f"no incident {inc_id}")
        inc = rows[0]
        inc["evidence"] = self.db.query(
            "SELECT evidence_id, line, seen_at FROM incident_evidence WHERE incident_id = ? ORDER BY seen_at, evidence_id",
            (inc_id,),
        )
        inc["events"] = self.db.query(
            "SELECT at, kind, detail, actor FROM incident_events WHERE incident_id = ? ORDER BY id", (inc_id,)
        )
        return inc


INCIDENT_ID_RE = re.compile(r"\binc_(\d+)\b")
_REPLY_PATTERNS = [
    ("unmute", re.compile(r"^unmute\b", re.IGNORECASE)),
    ("resolve", re.compile(r"^(?:resolved|fixed)\b", re.IGNORECASE)),
    ("acknowledge", re.compile(r"^(?:ack(?:nowledged)?|on it|looking(?: into it)?)\b", re.IGNORECASE)),
    ("mute", re.compile(r"^(?:mute|muted)\b", re.IGNORECASE)),
]

# A resolve reply that says the fix is not live yet is left to the model.
_NOT_LIVE_YET = re.compile(
    r"\b(?:hold|keep|leave)\b[^.]{0,30}\bopen\b"
    r"|\bnot (?:yet )?(?:live|deployed|loaded|restarted)\b"
    r"|\b(?:needs?|pending|awaiting|waiting for|until|once|after) (?:a |the )?(?:runtime |service |app )?restart"
    r"|\buntil the next\b|\bwhen the next\b.{0,40}\bstarts\b",
    re.IGNORECASE)


@dataclass
class ReplyResult:
    incident_id: int
    action: str  # resolve | acknowledge | mute | unmute | note
    note: str | None
    error: str | None = None


# What may sit between an incident id, the action word and the note:
# "resolved: inc_0042 – restarted", "inc_0042. fixed". Used everywhere a
# leading part is stripped, so a new separator is added in one place.
_SEP = r"[\s:,.;\-–—]"
_LEADING_ID = re.compile(rf"^\s*\binc_\d+\b{_SEP}*")


def parse_reply(text: str) -> tuple[str, str | None]:
    """``resolved: restarted after the fix`` -> ("resolve", "restarted after
    the fix"). Leading @mentions and an incident id are ignored. Anything
    else is ("note", text)."""
    t = re.sub(r"^(?:\s*@\S+)+", "", text).strip()
    t = _LEADING_ID.sub("", t)
    for action, pat in _REPLY_PATTERNS:
        m = pat.match(t)
        if m:
            if action == "resolve" and _NOT_LIVE_YET.search(t):
                # "Fixed in abc123, please hold it open until the restart":
                # fixed but not live, which the model acknowledges instead.
                return "note", text.strip() or None
            note = re.sub(rf"^{_SEP}+", "", t[m.end():]).strip()
            # Only a leading id ("resolved: inc_0042 restarted"): ids inside the
            # note ("covers both inc_0441 and inc_0443") are part of what it says.
            note = _LEADING_ID.sub("", note).strip() if note else note
            return action, note or None
    return "note", text.strip() or None


def _event(c, inc_id: int, at: float, kind: str, detail: str | None, actor: str | None = None) -> None:
    c.execute(
        "INSERT INTO incident_events (incident_id, at, kind, detail, actor) VALUES (?, ?, ?, ?, ?)",
        (inc_id, at, kind, detail, actor),
    )


def _enqueue(c, inc_id: int, kind: str, payload: dict, now: float) -> int:
    cur = c.execute(
        "INSERT INTO outbox (incident_id, kind, payload, created_at, next_attempt_at) VALUES (?, ?, ?, ?, ?)",
        (inc_id, kind, json.dumps(payload), now, now),
    )
    return int(cur.lastrowid)


def _add_evidence(c, inc_id: int, evidence: list[tuple[str, str]], now: float) -> None:
    c.executemany(
        "INSERT OR IGNORE INTO incident_evidence (incident_id, evidence_id, line, seen_at) VALUES (?, ?, ?, ?)",
        [(inc_id, e, t, now) for e, t in evidence],
    )
    # Keep the first few lines (how it started) and the newest ones.
    c.execute(
        "DELETE FROM incident_evidence WHERE incident_id = ? AND rowid NOT IN ("
        " SELECT rowid FROM (SELECT rowid FROM incident_evidence WHERE incident_id = ? ORDER BY seen_at, rowid LIMIT ?)"
        " UNION SELECT rowid FROM (SELECT rowid FROM incident_evidence WHERE incident_id = ? ORDER BY seen_at DESC, rowid DESC LIMIT ?))",
        (inc_id, inc_id, EVIDENCE_KEEP_FIRST, inc_id, EVIDENCE_KEEP_NEWEST),
    )
