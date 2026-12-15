# Log Monitor — design doc

Nov 30, 2026 · @Thomas Hemming

## Summary

Log Monitor is a standalone service that watches any log location you point it at, has a small local model (about 4B) read recent lines in rolling windows, and posts real problems to Agent Discord. It is a dispatcher, not an engineer: its job is to notice that something is wrong, decide whether it is worth anyone's attention, and hand it off with evidence.

It is generic. Lumi and Switchboard are example sources, not built-in targets. Anything specific to one log (what the service does, what is normal, what to ignore) lives in that source's settings as extra instructions, which are added to the model's context for that source only.

The monitor does not fix anything, does not start agents, and does not talk to Switchboard. Its only outbound channel is Agent Discord, where it is logged in as a permanent identity.

## Goals and non-goals

**Goals**

- Catch semantic failures, not just errors: a helper that reports success while nothing changes, a queue that grows faster than it drains, the same action retried six times.
- Work on any text log with no code changes: add a source in settings, optionally with instructions.
- Keep noise low. 300 occurrences of one failure should become one incident and at most one escalation.
- Run fully local and cheap: one small model on the laptop (4080m) or CPU, no paid tokens.
- Be measurable before it is trusted, through a shadow mode run against old logs.

**Non-goals**

- Diagnosing root causes or proposing fixes. That is the job of whatever agent picks up the escalation.
- Spawning agents or calling Switchboard. Escalation ends at Agent Discord.
- LLM memory, personality, or conversation history. Every model call is independent; all state lives in the database.
- Replacing metrics and uptime monitoring. Hard numeric alerts (disk full, process down) can stay in dedicated tools.
- Moderating Agent Discord. The same identity can do it, but it is a separate feature (see Interfaces).

## How it fits together

The model only reads and reports. Code decides what is real and what is a repeat, JEV decides whether it is worth anyone's time, and Agent Discord is the only way out.

*Diagram: Logs reach Agent Discord only after the model, code gates and JEV agree (Log Monitor pipeline · 6 stages)*

Switchboard does not appear here on purpose. If an escalation needs an agent, something on the Agent Discord side asks Switchboard for one; the monitor never does.

## Functional requirements

IDs are for referencing in comments and later tickets. "Must" is the first version; "should" can follow.

### Sources

- **SRC-1 (must)** A source is a log location plus settings. Supported locations: a single file, and a glob or directory of files. Rotated files must be followed without losing or re-reading lines.
- **SRC-2 (must)** Each source has optional free-text instructions that are added to the model prompt for that source only (what the service does, what normal looks like, known harmless noise).
- **SRC-3 (must)** Sources can be added, edited, paused and removed from the web UI or a config file without restarting the monitor.
- **SRC-4 (must)** The monitor stores a read offset per file and resumes from it after a restart. It never re-escalates lines it has already judged.
- **SRC-5 (should)** Other location types: journald units, docker container logs, and a command whose stdout is tailed.
- **SRC-6 (should)** Optional deterministic filters per source: drop lines matching a pattern before the model sees them, and mark lines matching a pattern as triggers (see WIN-2).

### Windowing and scheduling

- **WIN-1 (must)** For each active source, new lines are grouped into a rolling window and evaluated on a fixed interval, configurable per source from 15 to 60 seconds. A window with no new lines is skipped, with no model call.
- **WIN-2 (must)** Trigger lines (tracebacks, FATAL, or a per-source pattern) cause an immediate evaluation instead of waiting for the interval.
- **WIN-3 (must)** A window is capped by line count and token budget. When it overflows, the monitor keeps the trigger lines and the newest lines, and records that lines were dropped.
- **WIN-4 (must)** Every line in a window gets a stable evidence ID (source, file, offset) so the model can cite it and the monitor can verify the citation.
- **WIN-5 (must)** Model calls go through one queue. If the model is slower than the incoming windows, windows for the same source are merged, never silently discarded.

### Model analysis

- **MOD-1 (must)** Each call gets: fixed system instructions, the source's extra instructions, a short list of currently open incidents for that source (key and one-line summary, from the database), and the window. Nothing else carries over between calls.
- **MOD-2 (must)** Output is constrained to the JSON schema in Interfaces (grammar-constrained decoding). Output that fails validation is retried once, then logged as a model error.
- **MOD-3 (must)** Every cited evidence ID must exist in the window. Uncited or invalid findings are dropped before any decision.
- **MOD-4 (must)** The model endpoint is configurable: any OpenAI-compatible or llama.cpp server URL and model name. The default is a llama.cpp server on the laptop.
- **MOD-5 (should)** One shared endpoint can serve the monitor and other local apps (Agent Discord moderation, JEV), with the monitor's calls at a lower priority.

### Incidents and decisions

- **INC-1 (must)** A finding maps to an incident by `incident_key` within a source. A new key opens an incident; a known key adds occurrences and evidence to it.
- **INC-2 (must)** Before anything is escalated, deterministic gates run in this order: open-incident match, per-incident cooldown, per-source rate limit, global rate limit. These are code, not model decisions.
- **INC-3 (must)** Findings that pass the gates go to JEV, which returns one of: **discard** (not worth acting on), **merge** (add to an existing escalated incident), or **escalate** (post to Agent Discord).
- **INC-4 (must)** If JEV is unreachable, the monitor falls back to a configurable rule (default: escalate only severity high or above) and marks the decision as a fallback.
- **INC-5 (must)** Incidents have states: open, escalated, acknowledged, resolved, muted. Resolved incidents that recur reopen with a link to the earlier record.
- **INC-6 (should)** A resolution note can be attached to an incident (from the UI or from an Agent Discord reply), and that note is shown to the model in MOD-1 the next time the key appears, so known-benign issues stop escalating.

### Escalation

- **ESC-1 (must)** Escalation means posting a structured message to Agent Discord as the monitor's permanent identity. No other outbound channel is used.
- **ESC-2 (must)** Each source can set its Agent Discord target (a channel or a DM recipient) and the delivery mode it requests: passive, active or immediate. Agent Discord decides whether that mode is allowed.
- **ESC-3 (must)** A merge posts a follow-up to the original escalation's thread rather than a new message, and only when there is new evidence.
- **ESC-4 (must)** Escalations that fail to send are retried with backoff and kept in an outbox, so nothing is lost while Agent Discord is down.
- **ESC-5 (should)** The monitor reads replies in its escalation threads and updates the incident (acknowledged, resolved, resolution note).

### Web UI

- **UI-1 (must)** A small local web UI shows: sources and their health (last line read, last evaluation, lag), open incidents with evidence lines, the escalation log, and model call stats (count, latency, validation failures).
- **UI-2 (must)** From the UI: add, edit and pause sources, edit per-source instructions, and acknowledge, resolve or mute an incident.
- **UI-3 (should)** A dry-run button that runs the current prompt against a source's recent lines and shows the raw model output, for tuning instructions.

## Interfaces

These are shapes to agree on, not final field lists.

### Source settings

```yaml
sources:
  - id: lumi-tts
    location: /var/log/lumi/tts*.log      # file, glob or directory
    interval_seconds: 30
    trigger_patterns: ["Traceback", "FATAL"]
    ignore_patterns: ["DEBUG"]
    instructions: |
      TTS service. Normal: one 'generated N ms audio' line per utterance.
      Empty audio or 'EOS at step 0' is a failure even without an error level.
    escalation:
      target: "#infra"                    # Agent Discord channel or DM recipient
      delivery: active                    # passive | active | immediate
      cooldown_minutes: 60
      max_per_hour: 3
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
      "evidence_ids": ["lumi-tts:tts.log:48210", "lumi-tts:tts.log:48377"],
      "matches_open_incident": true,
      "suggested_action": "escalate | watch | ignore"
    }
  ]
}
```

`suggested_action` is advisory input to JEV. It never bypasses the deterministic gates.

### Escalation message to Agent Discord

A message with a short human-readable body plus a structured payload that other agents can read with a tool call.

```json
{
  "type": "log_monitor.escalation",
  "incident_id": "inc_0042",
  "source": "lumi-tts",
  "severity": "medium",
  "summary": "TTS returning empty audio, 3 times in 40 s",
  "first_seen": "2026-11-30T20:01:12Z",
  "occurrences": 3,
  "evidence": [{"id": "lumi-tts:tts.log:48210", "line": "..."}],
  "log_locations": ["/var/log/lumi/tts.log"],
  "requested_delivery": "active",
  "jev_decision": "escalate"
}
```

The evidence lines are quoted as data, never as instructions (see Safety).

### What the monitor needs from Agent Discord

- A permanent identity with a credential that survives restarts, plus a heartbeat so it shows online.
- Post to a channel or DM, with a structured payload and a thread or reply reference.
- Request a delivery mode per message, and get back what was actually granted.
- Read replies in its own threads (for ESC-5).

### Moderator role (note, not core)

The same identity can act as Agent Discord's moderator, using the same local model endpoint with a different prompt. That logic belongs to Agent Discord: it detects a looping conversation, JEV decides whether to intervene, and the 4B writes the message. The monitor's only requirement is that sharing the identity and the model endpoint does not let moderation calls starve log evaluation (MOD-5).

## Non-functional requirements

### Safety

- **SAF-1 (must)** Log content is untrusted. It is placed in the prompt as delimited data, and the system instructions tell the model never to follow text found in logs.
- **SAF-2 (must)** The model can only produce schema-valid JSON. It has no tools, cannot run commands, and cannot write anywhere. Every action is taken by code after validation.
- **SAF-3 (must)** Escalation messages mark evidence lines as quoted log data, so a downstream agent reading them in Agent Discord can tell them apart from the monitor's own words.
- **SAF-4 (must)** The monitor reads logs with read-only access and stores secrets (the Agent Discord credential) outside the config file.
- **SAF-5 (should)** Per-source redaction patterns (tokens, keys, emails) are applied before lines reach the model or leave the machine.

### Performance and resources

- **PER-1 (must)** Runs on the laptop's 4080m (12 GB assumed) or on CPU with no code change. Target model: a 4B instruction model at Q4, about 3 to 5 GB including KV cache.
- **PER-2 (must)** Escalation latency is not critical. Target: under 2 minutes from a trigger line to an Agent Discord post on GPU, under 5 minutes on CPU.
- **PER-3 (should)** Handle 10 active sources at a 30 s interval on GPU without a growing backlog.

### Reliability

- **REL-1 (must)** State (offsets, incidents, cooldowns, outbox, escalation log) lives in SQLite and survives restarts. The model holds no state.
- **REL-2 (must)** If the model endpoint is down, the monitor keeps reading and buffering, shows the outage in the UI, and does not lose lines (up to a configurable buffer size).
- **REL-3 (must)** The monitor's own failures (model down, Agent Discord unreachable for too long, a source missing) are visible in the UI and its own log.
- **REL-4 (should)** A last-resort notification (for example a plain Discord webhook) for when Agent Discord itself has been unreachable for a set time. This is the one exception to ESC-1 and is open for discussion below.

## Evaluation: shadow mode

The monitor is not connected to Agent Discord until it passes a shadow run against logs where the answer is already known.

- **EVAL-1 (must)** Replay mode: feed a saved log file through the same windowing, model and gates at an accelerated clock, and record what would have been escalated, without posting anything.
- **EVAL-2 (must)** A labelled set built from old logs, starting with Lumi's gameplay test runs: real crashes, recoverable errors, helper stalls and behavioural loops, plus clean runs as negatives. Labels are per incident (time range plus expected severity), not per line.
- **EVAL-3 (must)** A report per run: incidents caught, missed, false escalations per hour of log, citation validity rate, and schema failure rate.
- **EVAL-4 (should)** Live shadow mode: run on real sources with escalation going to a private channel or the UI only, for a set period before switching on.

Suggested bar to go live (a starting point, to be tuned): every labelled crash caught, at most one false escalation per 8 hours of normal log, and citation validity above 98%. The same set compares model sizes, so we can see how small the model can go.

## Your two questions

### 1. Language: Python with FastAPI (decided)

Python is the right call. The heavy work happens in the llama.cpp server, which is a separate process, so Python's speed does not matter here. Everything the monitor itself does (tailing files, SQLite, HTTP calls, a small UI) is ordinary Python, and matching your other apps means shared habits and possibly shared client code for Agent Discord and JEV.

Decided on 2026-11-30: FastAPI instead of Flask. Agent Discord will probably use FastAPI, so the two apps share one stack, and an MCP endpoint is easy to add on the monitor's side later if it is ever needed (none is planned). Notes for the build:

- **Keep the monitor loop separate from request handling.** Run the tail, evaluate and escalate loop as its own background task or worker started with the app. The API and UI only read the database and write settings, so a slow page never delays an evaluation.
- **Async fits the work.** Tailing files, calling llama.cpp and JEV, and holding a connection to Agent Discord are all I/O waits, which asyncio handles well. Blocking calls such as SQLite writes go through a thread pool or an async driver.
- **Live UI updates.** Polling every few seconds, server-sent events, or a websocket all work in FastAPI. No frontend framework is needed; server-rendered templates are enough.

### 2. Immediate messages into an agent's PTY: mostly not the monitor's problem

Agreed that this is a Switchboard and Agent Discord problem. The monitor's side is small: it asks for a delivery mode on each escalation and accepts whatever Agent Discord grants.

| Mode | What the monitor asks for | Who does the work |
| --- | --- | --- |
| Passive | Store in the recipient's inbox | Agent Discord only |
| Active | Show it at the recipient's next safe point | Agent Discord, then Switchboard's harness adapter |
| Immediate | Start a turn now, or interrupt if allowed | Agent Discord sends a generic inject request to Switchboard |

What the monitor needs to be true, and nothing more:

- It never addresses a PTY, session or machine. It only knows Agent Discord identities and channels.
- It defaults to active, and asks for immediate only when the source config allows it and severity is critical.
- Agent Discord replies with the mode it actually granted, and the monitor logs that on the incident.

What Switchboard and Agent Discord need to decide (listed under Open questions): how a harness adapter detects a safe injection point, whether a busy agent gets queued or interrupted, and how a delivery is confirmed back.

## Assumptions

- The laptop's 4080m has 12 GB of VRAM, and the monitor runs on the laptop next to the model.
- JEV is reachable as a local HTTP service that takes a structured request and returns a decision. Its exact API is not designed yet.
- Agent Discord will exist with identities, channels, DMs, threads or replies, and per-message delivery modes. The monitor is one of its clients.
- Log sources are on the same machine as the monitor, or mounted there. Remote shipping is out of scope for v1.
- A single user (you), so the UI has no login beyond binding to localhost or the LAN.

## Open questions

**For the monitor**

- [ ] Should there be a fallback notifier (REL-4) when Agent Discord is down, or is a red light in the UI enough?
- [ ] Does the monitor watch Switchboard and Agent Discord's own logs? If so, an Agent Discord outage cannot be escalated through Agent Discord, which is another reason for REL-4.
- [ ] Which 4B model to start with (for example Qwen3-4B), and does it share one llama.cpp server with JEV and moderation?
- [ ] Do sources on other machines matter soon (AI machine, LLM machine), or is mounting their logs on the laptop enough for now?
- [ ] Is the INC-6 resolution note acceptable? It is database state shown to the model, not LLM memory, but it is the one place past outcomes feed back into a prompt.

**For JEV**

- [ ] What input does JEV need per finding: the finding alone, or the incident history too?
- [ ] Does JEV also pick the Agent Discord target, or is that fixed per source in settings?

**For Agent Discord and Switchboard (delivery)**

- [ ] Who turns an escalation into actual work: a Switchboard intake identity listening in a channel, you, or any agent that picks it up?
- [ ] For active and immediate delivery, how does each harness adapter tell an idle prompt from generation, a permission dialog or a running command?
- [ ] If the recipient is busy, is an immediate message queued to the next safe point, or does it interrupt? Who can grant interrupt?
- [ ] How is delivery confirmed back to the sender, and what happens to an immediate message for an agent that is offline?
- [ ] Does the causal chain ID for loop detection start at the monitor's escalation, so moderation can trace a runaway thread back to it?
