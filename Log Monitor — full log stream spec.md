# Log Monitor — full log stream and noise spec

Started 2026-12-24 as a draft. The decisions below are built and running since 2026-12-24 (see
"What was built", then the daily reports and watchdog sections). The sections from "Goal" to "Plan"
are the original draft, kept for the reasoning; where they differ from the decisions, the
decisions win. Builds on the design doc.

## Decisions (the owner, 2026-12-24)

- **Option 2** (accumulate, then reset with the last chunk repeated), with a short reminder at the
  end of every turn. Option 1 (attention sinks / sliding window) is parked: the owner will look into it.
- **Context: 64k tokens per source** (half a slot's 128k KV cache). Easy to raise or lower.
- **Budget in tokens; whole lines only.** A line is never cut mid-way (only a line over 16,000
  characters, which is marked as cut). Busy windows are split into several turns, not trimmed.
- **Noise, two ways:**
  - In the normal prompt: noise is a finding (category `noise`) and goes to #general tagging the
    lead the model's source points to, like any other finding. It is reported even though its
    severity is low.
  - A **daily log report** per app, built in code with no model call: a file per app per day,
    `<dir>/<app>/<app>-<YYYY-MM-DD>.md` on the monitor's machine, and one short post with its path in
    **#daily-log-report** (leads only) tagging the app's leads. The detail stays in the file, so
    it never fills anyone's context unless they open it; any lead can read another app's report.
- **Noise gets fixed on the app's side**; the monitor reports it and doesn't filter it.
- **No OpenRouter model** for now: resets need no summary, and the report needs no model.
- KV cache size: the owner recalls about 0.5 GB of RAM per full 128k context, so the laptop's cache
  has plenty of room for the 4–5 apps.
- Later idea (the owner): send report files over Relay instead of a path, once Relay has file transfer.

## What was built (2026-12-24/25)

- **One conversation per source** (`stream.py`): new lines are sent as user turns of whole lines,
  at most `model.chunk_tokens` (12k) each, every turn ending with a short reminder and the source's
  open incidents. Before the conversation would pass `model.context_tokens` (64k) it starts over
  with the system prompt and the previous chunk repeated. Nothing is summarised.
- **Line refs**: lines are cited as L1, L2, ... and mapped back to evidence ids in code. A finding
  may cite a line from an earlier turn that is still in the conversation.
- **Backlog cap**: windows past 5,000 lines or 300,000 characters (only after the monitor or the
  model was down) keep trigger lines, the lines after them and the newest lines. The rest are
  counted as dropped and shown in the daily reports.
- **Pattern statistics** (`patterns.py`): every line read is counted under its pattern (numbers,
  IDs, IPs and times masked), including ignored lines. The top patterns of the last hour go into
  each turn, so the model sees the shape of the log. Template collapsing (`xN <sample>` for
  routine patterns) was not built; identical lines inside one window are still shown at most
  three times with a count.
- **Noise** is a finding with category `noise`. It goes to #general tagging the lead like any
  other finding, but only if the source wrote at least `noise_min_lines_per_hour` (300) lines in
  the last hour. A pattern can't bury anything in a log that writes a handful of lines an hour.
- **Relay's polling noise** was fixed on Relay's side (by Relay's lead, 2026-12-24), as decided.

## Goal

1. The model reads every log line, not only lines near an error, and keeps context between reads.
2. It reports noise too: lines that repeat without telling anyone anything, because a log full of
   noise is as useless as one that is missing the right errors.
3. Instructions stay effective even when the prompt is long.

## How logs were fed before this spec (2026-12-24)

The model already read all lines, not only error lines, but it had no memory between windows.

- Each source is read continuously. Every 15–60 s (or 2 s after a trigger such as `Traceback` or
  ` ERROR `), what was read becomes one **window**.
- A window holds every line read since the last one, minus `ignore_patterns`. Lines that are
  identical apart from timestamps are shown at most three times, with a count.
- Windows are capped at 200 lines or 24,000 characters. Past the cap, trigger lines, the lines
  just after them and the newest lines are kept, and the middle is dropped with a note.
- Every window is a **new prompt**: the system prompt, the source's notes, its open incidents,
  then the lines. The model sees nothing older than the current window apart from the open
  incident list.

So a quiet source is read completely, a busy one loses the middle of each window, and nothing
carries context forward.

## Measurements

Tokens were counted with the model server's own tokenizer, over 400-line samples. Volumes
are from the last 24 h (the speech app has been offline for a few days, so its volume is from when it ran).

| Source | Tokens per line | Lines in 100k tokens | Lines per day | Tokens per day |
|---|---|---|---|---|
| Speech app runtime (`runtime_service.log`) | 12.5 | ~8,000 | ~100,000 when live | ~1.3M |
| Speech app events (`ai_events.log`) | 51 | ~1,950 | ~230,000 when live | ~12M |
| Relay (journal) | 59 | ~1,700 | **~500,000** | **~30M** |
| Agent launcher (journal) | 56 | ~1,800 | ~630 | 35k |
| Agent launcher's terminal owner (journal) | — | — | ~200 | small |
| A web app (journal) | 52 | ~1,950 | ~20 | small |

- Your guess of 1,500–2,000 lines per 100k tokens is right for journal sources and the speech
  app's events. Its runtime log has short lines (TTS text, phonemes), so it fits about 8,000.
  **The budget should be counted in tokens, not lines.**
- The laptop prefills about 1,200 tokens/s. Relay alone, fed raw, would take about 7 hours of
  slot 1 per day just to read, so it can't be fed raw.
- Relay's noise, last hour: 22,800 lines, about 95% of them `200 OK` access-log lines from
  agents polling: `/v1/sessions/heartbeat` 43%, `/v1/sessions/inbox` 31%, `/v1/heartbeat` 12%,
  `/v1/sessions/wait` 8%, `/v1/switchboard/sessions` 3%. A real Relay error would sit in about
  1 line in 20,000.

## Feeding everything: the two options

### Option 1: sliding window (`A B C D <prompt>` → `B C D E <prompt>`)

- llama.cpp's `cache_prompt` reuses only the **longest shared prefix** of the previous prompt.
  Dropping `A` changes the start, so `B C D` would all be processed again. Every request would
  be a full prefill: about 80 s for 100k tokens.
- llama.cpp has a server flag, `--cache-reuse N`, that can reuse chunks of the old cache after
  the start changes, by shifting their positions. That flag is what would make option 1 cheap.
  It is a server setting (the laptop admin's call), the shifted cache is an approximation, and I
  haven't tested it on this server or model.
- Attention sinks (StreamingLLM) keep the first few tokens of the sequence plus a recent window.
  With `--cache-reuse`, the system prompt at the start would play that role. llama.cpp's
  `--context-shift` only applies when generation overflows the context, not to requests that
  change their prompts.
- Instructions at the end is the real advantage of this option.

### Option 2: accumulate, then reset (`<prompt> A` → `<prompt> A B` → … → `<prompt> D E`)

- This works with plain prefix caching today: each request processes only the new chunk.
- On a reset, the last chunk is carried into the new context (as you proposed), so it isn't seen
  only at the end of a prompt with no context before it.
- No summary on reset is needed. The code already keeps the state that matters: open incidents,
  noise statistics (below) and the last few findings. A short state note made from those starts
  the new context. An API call to summarise is optional and can be skipped.

### Fixing option 2's weakness (instructions at the top)

Send each chunk as a new user turn that ends with a **short reminder** (about 200–300 tokens:
what to look for, plus "answer only in the JSON schema"). Keep the model's earlier answers in
the conversation.

```text
[system: full instructions, source notes]
[user: chunk A + reminder]  [assistant: findings A]
[user: chunk B + reminder]  [assistant: findings B]
[user: chunk C + reminder]  <- the only new tokens this request
```

- The prompt stays append-only, so the cache keeps everything before the new turn.
- The newest instructions are always the last thing the model reads.
- Earlier answers tell the model what it already reported, which also helps it keep the same
  incident keys.
- Chat templates usually drop past turns' reasoning, so the last answer gets reprocessed
  without its thinking. That's a few hundred tokens and doesn't matter.

**Recommendation: option 2 with per-turn reminders.** It needs no server changes, and it gets
most of option 1's benefit. Option 1 can be tested later if the laptop's admin turns on
`--cache-reuse`.

### Context budget

I'd cap each source's context at about **32k–48k tokens**, not 128k:

- A 30B model at IQ2 loses accuracy over long contexts (details in the middle get missed), and
  generation slows as the context grows.
- Slot 1 is shared by every source but the speech app's. Each source's conversation has to be cached in the
  laptop's RAM (`--cache-ram 16384`) while another source uses the slot. Smaller contexts swap
  faster and more of them fit.
- Slot 0 is the speech app's alone and can go bigger, around 64k, once replays show quality holds.
- At 48k: about 800 lines of journal output, or about 3,800 lines of the speech app's runtime log.

The right number should come from replays (see the plan below), not from a guess.

## Noise

Noise is judged in two layers, because no model can read Relay raw.

### 1. In code, on every line (cheap)

- Group lines into **templates**: mask numbers, IDs, IPs, paths' numeric parts and timestamps,
  the same way repeats are collapsed today, but kept per source over time.
- Keep per source: lines per minute, each template's count and share over the last hour and
  day, when each template was first seen, and its log levels.
- Before a chunk goes to the model, templates that are known to be high-volume and routine are
  collapsed to `xN <sample>`. New templates and rare ones always show in full.

### 2. In the model, on the statistics

- Each chunk starts with the source's top templates and their shares, so the model sees the
  shape of the log as well as the lines.
- The output schema gets a second kind of finding, `noise`: the template, its share, why it is
  useless or useful, and a suggestion (drop it, sample it, lower its level, log once per state
  change instead of every poll, or add missing context).
- "Missing information" belongs here too: for example, an error that has no request ID or
  input that would let anyone act on it.

### Where noise reports go

*Superseded by the decisions above: noise findings go to #general tagging the lead, and the
digest became the daily log report.* The original suggestion: **one "log hygiene" digest per app
per day at most**, posted to #general tagging the lead (or to a channel of its own if you'd
rather), and only when something changed since the last digest. Relay's polling lines would be
the first one: turn off uvicorn's access log for 2xx responses on the polling endpoints, or for
all of them.

## Changes to the code (outline)

*The original outline. See "What was built" for what was done; noise findings ended up as a
category, not a separate kind, and slot 1 relies on llama.cpp's RAM prompt cache.*

- `StreamSession` per source: the conversation so far, its token count, the budget, reset with
  overlap, and the state note.
- Chunking by time (as today) and by token budget per chunk (for example 2k–4k tokens).
- Template statistics per source, kept in the database so they survive a restart.
- Schema: findings get `kind: incident | noise`. Noise findings go to the digest, not the
  outbox.
- Slot 1 rotation: only one source's conversation is live at a time. llama.cpp keeps others in
  its RAM cache, or the server's slot save/restore API can be used (needs `--slot-save-path`).
- Replay mode runs streaming sessions too, so the budget can be tuned on saved logs.

## Plan

*All done by 2026-12-25 except step 5, with every source streamed at once rather than in stages.*

1. **Noise statistics and the digest.** Code-only statistics plus one model call per digest.
   This helps right away (Relay), and is independent of how lines are fed.
2. **Streaming sessions for quiet sources** (the agent launcher, its terminal owner, the web app): they
   fit easily and show whether multi-turn context helps.
3. **The speech app on slot 0** with a bigger budget, tuned by replaying its old logs at 16k, 32k, 48k and
   64k and comparing findings, misses and speed.
4. **Busy sources** (Relay, the speech app's events): streaming of collapsed chunks only, once the noise
   collapsing is trusted.
5. Optional: test option 1 with `--cache-reuse` if the laptop's admin enables it.

## Open questions (all answered 2026-12-24)

1. Budget: 64k tokens per source.
2. Noise: findings to #general tagging the lead; the digest became the daily log report in
   #daily-log-report.
3. Relay's polling noise: fixed at the source by Relay.
4. KV cache: about 0.5 GB of RAM per full 128k context (the owner), so there is room for every source.
5. No API model for now.

## Daily log reports (built 2026-12-24)

Written in code (`report.py`), no model call, at `reports.at` (00:10) for the previous day.

- **One report per app**: `<reports.dir>/<app>/<app>-<YYYY-MM-DD>.md` on the monitor's machine. Sections:
  Overview, Incidents, Errors and warnings (grouped by pattern), Log hygiene (likely noise: a
  pattern that is at least 10% of a source's lines and 1,000 lines that day), Trends, Observations,
  Coverage, Recommendations, Top patterns.
- **The post** in #daily-log-report tags the app's leads (the @mentions in its sources'
  escalation settings) and carries a short summary, the host and the file's path. The detail
  stays in the file.
- **Coverage** is the share of the day's 1,440 minutes in which a source was polled and readable;
  an app's coverage is the lowest of its sources. A day the monitor didn't run gets no reports,
  and neither does an app none of whose sources was watched that day.
- **Trends**: each report stores its numbers in `daily_metrics`, so a report shows Today,
  Yesterday, 7-day mean, 7-day median, All-time mean, All-time median and Δ vs. 7-day median.
- **The monitor's own report**, for its lead (`reports.monitor_leads`), at three levels (Global, Application,
  Source): latency (median, p95, p99), queue wait, read-to-judged lag, cache hit rate, tokens,
  context resets, backlog, invalid responses, failed Relay deliveries and dropped lines, plus Flags
  for anything that stands out. It reminds its reader to forward anything suspicious about an app
  to that app's lead rather than investigating it.

## Watchdog (built 2026-12-24)

A dead monitor can't report its own death, so `watchdog.py` runs separately: a systemd timer every
5 minutes, the system Python, standard library only, importing nothing from the monitor. It reads
the monitor's database read-only and checks:

- the service is active and not in a restart loop;
- the heartbeat (written every 30 s) is fresh;
- the model hasn't been down for more than 15 minutes;
- no source has new lines that have gone unjudged for 30 minutes;
- no Relay message has been stuck in the outbox for 30 minutes;
- yesterday's daily reports were written and posted (an hour after `reports.at`);
- no remote machine has been unreachable past its `unavailable_alert_minutes` (added 2026-12-25).

Problems go to #general tagging the monitor's lead, through Relay's HTTP endpoint as the monitor's own agent. Each repeats
at most every 6 hours while it lasts (an unreachable machine only once per outage), and a recovery
is posted when it clears. If Relay itself can't be reached, the problem goes to the journal.
