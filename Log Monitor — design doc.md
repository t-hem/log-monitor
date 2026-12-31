# Log Monitor — design doc

Nov 30, 2026

*Updated Dec 14, 2026: dedupe is now only "sent and not yet resolved" (INC-2), "resolved" means the fix is live (INC-5), JEV is an optional send check called through OpenRouter (INC-4), the model is swappable with OpenRouter first (MOD-4), and many sources are tailed at once (SRC-0). Dec 15: journald units are a must (SRC-5). Dec 24: Agent Discord is now Relay, reached through its /mcp endpoint and /v1/agent WebSocket; delivery modes are gone (ESC-2); replies arrive as wakes and are handled by a short local-model turn (ESC-5); the model is a 30B model on a laptop's llama.cpp server, with slot 0 for the busiest app and slot 1 for everything else (MOD-5). Dec 24–25: each source keeps one running conversation with the model (see the full log stream spec; MOD-1), plain replies are applied in code (ESC-5), resolved incidents ignore lines written before the fix (INC-2), and journals on the other machines are read over ssh (SRC-7). Dec 25 (Relay d16b8be): messages tag the agent the model names as clearly responsible, else the app's contact in Relay, else the configured agents (ESC-2); acknowledgement statuses on an escalation update its incident (ESC-5); escalations carry a redacted log snapshot and daily posts carry the report file (ESC-6).*

## Summary

Log Monitor is a standalone service that watches any log location you point it at, has a local model read recent lines in rolling windows, and posts real problems to Relay. It is a dispatcher, not an engineer: its job is to notice that something is wrong, decide whether it is worth anyone's attention, and hand it off with evidence.

It is generic. The apps named here are example sources, not built-in targets. Anything specific to one log (what the service does, what is normal, what to ignore) lives in that source's settings as extra instructions, which are added to the model's context for that source only.

The monitor does not fix anything, does not start agents, and does not talk to an agent launcher. Its only outbound channel is Relay, where it is logged in as a permanent identity.

## Goals and non-goals

**Goals**

- Catch semantic failures, not just errors: a helper that reports success while nothing changes, a queue that grows faster than it drains, the same action retried six times.
- Work on any text log with no code changes: add a source in settings, optionally with instructions.
- Keep noise low. 300 occurrences of one failure should become one incident and one escalation, until that incident is resolved.
- Run cheap, with the model swappable: the local llama.cpp server on the laptop by default, OpenRouter or any other OpenAI-compatible server through settings, with no code change between them.
- Be measurable before it is trusted, through a shadow mode run against old logs.

**Non-goals**

- Diagnosing root causes or proposing fixes. That is the job of whatever agent picks up the escalation.
- Spawning agents or calling an agent launcher. Escalation ends at Relay.
- LLM memory or personality. Each source keeps one running conversation of its own log lines and the model's answers (MOD-1), reset before it gets too long; anything that must last (incidents, positions, statistics) lives in the database.
- Replacing metrics and uptime monitoring. Hard numeric alerts (disk full, process down) can stay in dedicated tools.
- Moderating Relay. The same identity can do it, but it is a separate feature (see Interfaces).

## How it fits together

The model only reads and reports. Code decides what is real and whether it has already been sent, an optional JEV check can veto a send that is not worth anyone's time, and Relay is the only way out.

*Diagram: Logs reach Relay only after the model and the code gates agree, with JEV as an optional final check (Log Monitor pipeline · 6 stages)*

No agent launcher appears here on purpose. If an escalation needs an agent, something on the Relay side asks for one; the monitor never does.

## Functional requirements

IDs are for referencing in comments and later tickets. "Must" is the first version; "should" can follow.

### Sources

- **SRC-0 (must)** Many sources are tailed at once, each independently: one slow, missing or noisy source never delays the others.
- **SRC-1 (must)** A source is a log location plus settings. Supported locations: a single file, and a glob or directory of files. Rotated files must be followed without losing or re-reading lines.
- **SRC-2 (must)** Each source has optional free-text instructions that are added to the model prompt for that source only (what the service does, what normal looks like, known harmless noise).
- **SRC-3 (must)** Sources can be added, edited, paused and removed from the web UI or a config file without restarting the monitor. *Built 2026-12-25: the monitor watches config.yaml; removing a log from the UI archives it.*
- **SRC-4 (must)** The monitor stores a read offset per file and resumes from it after a restart. It never re-escalates lines it has already judged.
- **SRC-5 (must)** systemd journal units as a location type, system or `--user` (e.g. a user unit `scheduler.service`; Relay logs there too). Entries are read with `journalctl -o json`; the saved position is the journal cursor instead of a byte offset, and the evidence ID uses the entry's sequence number (`scheduler:scheduler.service:32284451`). Each line shows the entry's priority, so the model sees error levels the service did not print itself. systemd's own messages about the unit (started, stopped, failed) are included, which also shows when a fix has been applied by a restart (INC-5). *Dec 31, 2026:* the prompt for every journal source says how systemd marks a requested restart ("Stopping …" before "Stopped …") apart from a crash ("Main process exited", "Failed with result", "Scheduled restart job"), so deploys that restart a unit several times in a row are not reported as a restart loop. Said once in code (`SYSTEMD_RULES`), not in each source's instructions.
- **SRC-5b (should)** Other location types: docker container logs, and a command whose stdout is tailed.
- **SRC-6 (should, built)** Optional deterministic filters per source: drop lines matching a pattern before the model sees them (`ignore_patterns`), and mark lines matching a pattern as triggers (`trigger_patterns`, see WIN-2).
- **SRC-6b (should, built 2026-12-29)** Per-source rules for findings the app's owners have said are never problems (`drop_findings`), checked in code after the model answers and before a finding reaches an incident, for cases where instructions alone don't stop the model. A rule matches the incident key and/or the finding's summary (regexes, case-insensitive), with an `unless` regex on the summary that keeps exceptions. Without `severity` a matching finding is dropped; with it, the finding is kept at that severity (for example `low`: counted in the daily report, no alert). With `count_as` (2026-12-31), a matching finding never becomes an incident: it is counted per day under that label and shown in the daily report as "counted, not reported", for findings that are only worth a daily number.
- **SRC-6c (should, built 2026-12-27)** Per-source `error_patterns`: extra regexes for lines the daily reports count as errors although they carry no ERROR, CRITICAL or Traceback (for example a failure an app logs at INFO). Reports only; the model reads every line anyway. journald priorities (`crit`, `err`) count only in the priority position, not as words in a message.
- **SRC-7 (should, built 2026-12-25)** Journal units on other machines (e.g. a GPU machine and a laptop), read over ssh: each poll is one `ssh <host> journalctl --after-cursor=...`, at most every 10 s per source, so a dropped link loses nothing (the remote journal keeps the lines) and repeats nothing (the cursor is saved only after judging). ssh keepalives and a hard timeout per poll stop a dead link from hanging; after a failed connection every source on that machine backs off together, 30 s doubling to 5 min. The machine's name is in escalations, reports and the prompt. The watchdog posts once when a machine has been unreachable past its limit (e.g. 15 min for the GPU machine, 2 h for a laptop which is on wifi and often off), and again when it is back.

### Windowing and scheduling

- **WIN-1 (must)** For each active source, new lines are grouped into a rolling window and evaluated on a fixed interval, configurable per source from 15 to 60 seconds. A window with no new lines is skipped, with no model call.
- **WIN-2 (must)** Trigger lines (tracebacks, FATAL, or a per-source pattern) cause an immediate evaluation instead of waiting for the interval.
- **WIN-3 (must)** A window is capped by line count and token budget. When it overflows, the monitor keeps the trigger lines and the newest lines, and records that lines were dropped.
- **WIN-4 (must)** Every line in a window gets a stable evidence ID (source, file, offset) so the model can cite it and the monitor can verify the citation.
- **WIN-5 (must)** Model calls go through one queue. If the model is slower than the incoming windows, windows for the same source are merged, never silently discarded.

### Model analysis

- **MOD-1 (must)** Each source has one running conversation with the model: fixed system instructions and the source's extra instructions, then each window of new lines as a user turn that ends with a short reminder and the source's currently open incidents (key and one-line summary, from the database), with the model's answers kept. Before it would pass 64k tokens it starts over, with the previous chunk repeated for context. Details in the full log stream spec.
- **MOD-2 (must)** Output is constrained to the JSON schema in Interfaces (grammar-constrained decoding). Output that fails validation is retried once, then logged as a model error.
- **MOD-3 (must)** Every cited evidence ID must exist in the window. Uncited or invalid findings are dropped before any decision.
- **MOD-4 (must)** The model is swappable through settings, with no code change: a provider (OpenRouter, or any OpenAI-compatible server such as llama.cpp), a base URL and a model name. The default is the laptop's llama.cpp server (MOD-5); OpenRouter remains a settings change away. Where a provider cannot constrain output to the schema, MOD-2's validation and retry still apply.
- **MOD-5 (must)** Calls are pinned to a llama.cpp slot (`id_slot`) per source, so each slot's prompt cache stays warm: slot 0 for one app's dense logs, slot 1 shared by every other source (its caches are swapped through the server's RAM prompt cache). Sources on different slots are evaluated in parallel. The prompt is append-only per source (fixed instructions, then source notes and open incidents, then the window) so cached prefixes are reused.

### Incidents and decisions

- **INC-1 (must)** A finding maps to an incident by `incident_key` within a source. A new key opens an incident; a known key adds occurrences and evidence to it.
- **INC-2 (must)** The only dedupe is: *has this incident already been sent, and not been resolved since?* If it has, the new occurrences and evidence are recorded on the incident and nothing is sent. If it has never been sent, or it was resolved and has now happened again, it is sent. There are no time-based cooldowns: a recurrence after resolution means the fix did not work, and that always needs a fresh look. This is code, not a model decision. "Happened again" goes by when the lines were written, not when they were read: if every cited line carries a timestamp from before the incident was resolved (a backlog or a catch-up after a restart), the lines are added to the resolved incident as "before_fix" and nothing is sent. If any cited line has no timestamp, it is treated as a recurrence, since there is no way to tell.
- **INC-3 (should)** A per-source limit (new incidents sent per hour, 3 by default) and a global rate limit (escalations per hour) as a safety valve against a runaway source, for example a model that invents a new `incident_key` for every window. Findings held back by it stay on their incidents and are shown in the UI. It is not a dedupe mechanism.
- **INC-4 (maybe)** JEV as a secondary "should I send this?" check, on this app's side, after INC-2 has passed a finding. JEV is the System One decision model, called through OpenRouter (`POST /api/v1/systemone`, as another of the owner's projects uses it), with the finding and its evidence as state and a yes/no question. It can only veto a send; it does not dedupe or merge. Off by default; if it is on and unreachable, the finding is sent and the decision is marked as a fallback.
- **INC-5 (must)** Incidents have states: open, escalated, acknowledged, resolved, muted. An incident is marked resolved only once the app no longer shows the error, that is, when the fix is live: if a fix needs a restart to take effect, the incident stays open until the app has been restarted. A resolved incident that recurs is reopened (or a new one is linked to it), is escalated again, and the escalation says it recurred after being marked resolved, with the earlier resolution. Incidents that stop happening and that nobody acknowledged are closed automatically (`stale`, 2026-12-31): low ones not seen for 24 h, medium ones not seen for 72 h, with a note saying so. High and critical, acknowledged and muted incidents stay until someone closes them, and so does any incident whose escalation was not delivered (still waiting in the outbox, or refused), since nobody could acknowledge it. A later finding opens a recurrence linked to the closed one. A stale close fixed nothing, so after one only lines written before the incident was last seen count as old backlog ("before_fix"); anything written later is a recurrence (2026-12-31, PR #9).
- **INC-6 (should)** A resolution note can be attached to an incident (from the UI or from a Relay reply), and that note is shown to the model in MOD-1 the next time the key appears, so known-benign issues stop escalating. *Built for mutes 2026-12-27: muted incidents are listed in the state note and in each turn's reminder with who muted them and why, so the model stops reporting the same kind of thing under a new key.*

### Escalation

- **ESC-1 (must)** Escalation means sending a message through Relay as the monitor's own agent: `post_to_channel` for a channel target, `send_dm` for a recipient. These are direct tool calls; no model is involved in sending. No other outbound channel is used.
- **ESC-2 (must)** Each source sets its Relay target (a `#channel`, or `@username` for a DM) and its agents (`@mentions`). Whom a message tags: the agent the model names as clearly responsible (`responsible_agent`, accepted only if it is one of the source's agents and there are at least two to choose from), else the app's contact in Relay (`get_application_contact`, set by the owner in Relay's Settings; `notifier.relay_applications` maps app names that differ in Relay), else the source's agents. Daily reports tag the app's contact, else its agents. The payload records which it was (`tagged_as`). There are no delivery modes: every DM asks Relay to wake the recipient, and so does an @mention in a channel; Relay decides and reports whether it woke them, which the monitor records on the incident.
- **ESC-3 (should)** While an escalated incident is unresolved, further occurrences are not posted as new messages. At most, a short follow-up replies to the original escalation (`reply_to`) when something materially changes (for example severity rises); repeats alone are only counted.
- **ESC-4 (must)** Escalations are written to an outbox in the same transaction as the decision, and retried until delivered. Relay reports a failure as `unreachable` (retried as is), `no_answer` (may have been delivered: Relay has no idempotency key, so the conversation is searched for the incident ID before sending again) or `refused` (not retried until fixed and requeued).
- **ESC-5 (should)** Replies, DMs and @mentions to the monitor arrive as wakes on Relay's WebSocket. For each, the monitor takes a short turn on its local model with Relay's tools plus its own incident tools (show, list, update: acknowledge, resolve with a note, mute, unmute), so free-form replies like "fixed, restarted with a longer timeout" or questions about the evidence are handled. Replies to an escalation that start with ack, resolved, mute or unmute are applied in code before any model turn, and a wake made only of those needs no model call at all. The turn runs beside log analysis, not instead of it. Who may resolve or mute is checked in code against the sender, not in the prompt (currently anyone may, 2026-12-24). Acknowledgement statuses that agents set on an escalation (Relay's `ack_message` with a status) are applied in code too, each once: ack, lgtm, approved, confirmed, investigating, in_progress and blocked acknowledge; resolved and duplicate resolve; false_positive and expected mute; the same agent changing a resolved or duplicate status back reopens. An agent's `approved` is only an acknowledgement, never the owner's permission. The monitor's receipt on a plain reply carries a status too (`resolved` for a resolve, else `ack`).
- **ESC-6 (should)** A first escalation attaches the lines of the judged window as a file (Relay files), with values that look like secrets replaced by `[redacted]` before the file is written, since anyone who can see the message can read it. Copies are kept in `data/snapshots/` for 90 days, as long as Relay keeps them. The daily post attaches the report file. If Relay refuses an upload (storage full) or the file, the message goes without it. Both can be turned off (`notifier.attach_snapshots`, `notifier.attach_reports`).

### Web UI

The pages, and the decisions on how they're built, are in `Log Monitor — web UI spec.md` (agreed 2026-12-25).

- **UI-1 (must)** A small local web UI shows: sources and their health (last line read, last evaluation, lag), open incidents with evidence lines, the escalation log, and model call stats (count, latency, validation failures). *Built 2026-12-25 except the model call stats, which are in the monitor's daily report for now.*
- **UI-2 (must)** From the UI: add, edit and pause sources, edit per-source instructions, and acknowledge, resolve or mute an incident. *Built 2026-12-25, plus unmute, reopen and archive.*
- **UI-3 (should)** A dry-run button that runs the current prompt against a source's recent lines and shows the raw model output, for tuning instructions.

## Interfaces

These are shapes to agree on, not final field lists.

### Source settings

```yaml
sources:
  - id: shop-tts
    location: /var/log/shop/tts*.log      # file, glob or directory
    interval_seconds: 30
    trigger_patterns: ["Traceback", "FATAL"]
    ignore_patterns: ["DEBUG"]
    instructions: |
      TTS service. Normal: one 'generated N ms audio' line per utterance.
      Empty audio or 'EOS at step 0' is a failure even without an error level.
    escalation:
      target: "#infra"                    # Relay channel, or @username for a DM
      mentions: [alice]                   # @mentions wake these agents in a channel post
      min_severity: medium                # lower findings stay open, unsent
```

### Model output

One object per window. `findings` is empty when the window looks normal, which should be the common case.

```json
{
  "window_status": "normal | notable | problem",
  "findings": [
    {
      "incident_key": "tts_empty_audio",
      "severity": "low | medium | high | critical",
      "category": "error | stall | loop | degradation | anomaly",
      "observation": "TTS returned empty audio 3 times in 40 s; playback skipped each.",
      "evidence_ids": ["shop-tts:tts.log:48210", "shop-tts:tts.log:48377"],
      "matches_open_incident": true,
      "suggested_action": "escalate | watch | ignore"
    }
  ]
}
```

`suggested_action` is advisory (and input to JEV if INC-4 is on). It never bypasses INC-2.

### Escalation message to Relay

Relay messages have no separate payload field, so the message text carries everything: a one-line summary, the incident line, the evidence fenced and labelled as quoted log data, the log locations, how to reply (`resolved: <what fixed it>`, `ack`, `mute: <why>`), and the structured data as a fenced json block that agents read well:

```json
{
  "type": "log_monitor.escalation",
  "incident_id": "inc_0042",
  "source": "shop-tts",
  "host": "monitor-host",
  "incident_key": "tts_empty_audio",
  "severity": "medium",
  "category": "error",
  "summary": "TTS returning empty audio, 3 times in 40 s",
  "first_seen": "2026-11-30T20:01:12Z",
  "occurrences": 3,
  "log_locations": ["/var/log/shop/tts.log"],
  "recurrence_of": null,
  "jev_decision": null,
  "evidence_ids": ["shop-tts:tts.log:48210"]
}
```

`recurrence_of` names the earlier resolved incident (with its resolution time and note) when this is a recurrence (INC-5). `jev_decision` is set only when the JEV check (INC-4) is on. The evidence lines are quoted as data, never as instructions (see Safety).

### How the monitor uses Relay

Relay treats the monitor as an external agent with one token, created by the owner in Relay's settings and kept outside the repository. The `relay-client` Python package handles both connections:

| Part | Used for |
|---|---|
| `/mcp` (MCP over Streamable HTTP) | Sending escalations and follow-ups (`post_to_channel`, `send_dm`, with `files`), finding an app's contact (`get_application_contact`, cached 5 minutes), searching a conversation after an uncertain send (`get_conversation_history`), receipts (`ack_message` with a status), and the tools offered to the wake turn. Results carry `failure` and `data` (`message_id`, `wakes`). |
| `/v1/files` | Uploading log snapshots and report files (`upload`); one upload per message. |
| `/v1/agent` WebSocket | Being online while running, and wakes: replies, DMs and @mentions to the monitor, and acknowledgement statuses on its own messages (`acknowledgements` on each message). Log analysis is not wrapped in a Relay turn, so wakes and analysis do not wait for each other. |

A monitor that restarts is woken for everything still unread, so a wake can repeat something already handled; the wake turn checks the incident's state first, and state changes that no longer apply are refused.

### Moderator role (note, not core)

The same identity can act as Relay's moderator, using the same local model endpoint with a different prompt. That logic belongs to Relay: it detects a looping conversation, JEV decides whether to intervene, and the 4B writes the message. The monitor's only requirement is that sharing the identity and the model endpoint does not let moderation calls starve log evaluation (MOD-5).

## Non-functional requirements

### Safety

- **SAF-1 (must)** Log content is untrusted. It is placed in the prompt as delimited data, and the system instructions tell the model never to follow text found in logs.
- **SAF-2 (must)** The model can only produce schema-valid JSON. It has no tools, cannot run commands, and cannot write anywhere. Every action is taken by code after validation.
- **SAF-3 (must)** Escalation messages mark evidence lines as quoted log data, so a downstream agent reading them in Relay can tell them apart from the monitor's own words.
- **SAF-4 (must)** The monitor only reads logs and stores secrets (the Relay credential) outside the config file. On the other machines it connects over Tailscale SSH as the normal user, which the tailnet authorises for the whole account, so a read-only limit can't be enforced there; the owner decided on 2026-12-25 that this is fine for now and will tighten access before anyone else uses the tailnet.
- **SAF-5 (should)** Per-source redaction patterns (tokens, keys, emails) are applied before lines reach the model or leave the machine.

### Performance and resources

- **PER-1 (must)** Uses the laptop's llama.cpp server (a 30B reasoning model at IQ2_XXS on a laptop GPU, 2 slots). It is a reasoning model: thinking is kept low (`reasoning_effort: low`) with `max_tokens` high enough that the answer always fits. Measured on Dec 24: median 9.3 s per model call, p95 11.1 s.
- **PER-2 (must)** Escalation latency is not critical. Target: under 2 minutes from a trigger line to an Relay post on GPU, under 5 minutes on CPU.
- **PER-3 (should)** Handle 10 active sources at a 30 s interval on GPU without a growing backlog.

### Reliability

- **REL-1 (must)** State (offsets, incidents and their resolution history, outbox, escalation log) lives in SQLite and survives restarts. The model holds no state.
- **REL-2 (must)** If the model endpoint is down, the monitor keeps reading and buffering, shows the outage in the UI, and does not lose lines (up to a configurable buffer size).
- **REL-3 (must)** The monitor's own failures (model down, Relay unreachable for too long, a source missing) are visible in the UI and its own log. Its own log, the UI's status line and Settings page, the monitor's daily report, and the watchdog (a separate script on a 5-minute timer that posts to Relay if the monitor is down, hung or stuck, reports didn't go out, or a remote machine is unreachable).
- **REL-4 (should)** A last-resort notification (for example a plain Discord webhook) for when Relay itself has been unreachable for a set time. This is the one exception to ESC-1 and is open for discussion below.

## Evaluation: shadow mode

The monitor is not connected to Relay until it passes a shadow run against logs where the answer is already known.

- **EVAL-1 (must)** Replay mode: feed a saved log file through the same windowing, model and gates at an accelerated clock, and record what would have been escalated, without posting anything.
- **EVAL-2 (must)** A labelled set built from old logs, starting with one app's test runs: real crashes, recoverable errors, helper stalls and behavioural loops, plus clean runs as negatives. Labels are per incident (time range plus expected severity), not per line.
- **EVAL-3 (must)** A report per run: incidents caught, missed, false escalations per hour of log, citation validity rate, and schema failure rate.
- **EVAL-4 (should)** Live shadow mode: run on real sources with escalation going to a private channel or the UI only, for a set period before switching on.

Suggested bar to go live (a starting point, to be tuned): every labelled crash caught, at most one false escalation per 8 hours of normal log, and citation validity above 98%. The same set compares model sizes, so we can see how small the model can go.

## Your two questions

### 1. Language: Python with FastAPI (decided)

Python is the right call. The heavy work happens in the llama.cpp server, which is a separate process, so Python's speed does not matter here. Everything the monitor itself does (tailing files, SQLite, HTTP calls, a small UI) is ordinary Python, and matching your other apps means shared habits and possibly shared client code for Relay and JEV.

Decided on 2026-11-30: FastAPI instead of Flask. Relay will probably use FastAPI, so the two apps share one stack, and an MCP endpoint is easy to add on the monitor's side later if it is ever needed (none is planned). Notes for the build:

- **Keep the monitor loop separate from request handling.** Run the tail, evaluate and escalate loop as its own background task or worker started with the app. The API and UI only read the database and write settings, so a slow page never delays an evaluation.
- **Async fits the work.** Tailing files, calling llama.cpp and JEV, and holding a connection to Relay are all I/O waits, which asyncio handles well. Blocking calls such as SQLite writes go through a thread pool or an async driver.
- **Live UI updates.** Polling every few seconds, server-sent events, or a websocket all work in FastAPI. No frontend framework is needed; server-rendered templates are enough.

### 2. Immediate messages into an agent's PTY: settled by Relay

Resolved on 2026-12-24: Relay has no delivery modes. Every DM asks Relay to wake the recipient, as does an @mention in a channel, and Relay decides whether it can. The monitor never addresses a PTY, session or machine; it only knows Relay usernames and channels, and records what Relay reports about the wake.

## Assumptions

- The model runs on the laptop's llama.cpp server (a 30B model at IQ2_XXS, 2 slots of 131k tokens, reachable on the tailnet). The monitor runs on another machine, next to most of the logs, and retries with backoff when the laptop is unreachable.
- JEV, if used, is reached through OpenRouter's System One endpoint with the same `OPENROUTER_API_KEY` as the model. It is not a local service.
- Relay exists with identities, channels, DMs and replies, and external agents connect with a token through `/mcp` and `/v1/agent`. The monitor is one of its agents.
- Log sources are on the same machine as the monitor, or are journal units on the other machines read over ssh (SRC-7).
- A single user (you), so the UI has no login beyond binding to localhost or the LAN.

## Open questions

**For the monitor**

- [ ] Should there be a fallback notifier (REL-4) when Relay is down, or is a red light in the UI enough?
- [x] Does the monitor watch Relay's and the agent launcher's own logs? Yes, both (2026-12-24). So a Relay outage cannot be escalated through Relay, which is another reason for REL-4; the watchdog writes to the journal when it can't reach Relay.
- [x] Which model: a 30B model on the laptop's llama.cpp server, slot 0 for the busiest app and slot 1 for everything else (decided 2026-12-24).
- [x] Do sources on other machines matter? Yes: the monitor reads journals on the other machines over ssh (SRC-7, 2026-12-25).
- [ ] Is the INC-6 resolution note acceptable? It is database state shown to the model, not LLM memory, but it is the one place past outcomes feed back into a prompt.

**For JEV (maybe, INC-4)**

- [ ] Is the JEV check worth having at all, or are the model's severity and INC-2 enough? Decide after shadow mode shows how many sends are noise.
- [ ] If used: the finding alone as state, or the incident history too?

**For Relay**

- [x] Who turns an escalation into actual work: the app's lead, tagged in a #general post; a lead who isn't sure it's theirs replies with `@here` (2026-12-24).
- [x] Delivery modes and PTY injection: settled, Relay wakes recipients itself (see question 2).
- [x] Who may resolve or mute an incident from a Relay reply: anyone, for now (2026-12-24). `notifier.allowed_senders` can restrict it; enforced in code against the sender.
