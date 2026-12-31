# Log Monitor

Watches logs on its own machine and, over ssh, on other machines. A local
model reads every new line in one running conversation per source, and real
problems are posted to Relay as the monitor's own agent. See `Log Monitor — design doc.md`
and `Log Monitor — full log stream spec.md`.

## Status

Runs as a systemd user service (in use since 2026-12-24).

- **Sources** (SRC-0 to SRC-7): many at once, each in its own task. A source
  is a file, a glob, a directory, a systemd journal unit, or a journal unit on
  another machine read over ssh (`host:`). Files are tracked by inode
  (rotation and copytruncate safe), journals by cursor; positions are saved
  only after a window has been judged, so a restart or a dropped ssh link
  loses and repeats nothing. Remote reads use keepalives, a hard timeout and
  a per-host backoff. Journal sources are told how systemd marks a requested
  restart apart from a crash, so a run of deploys is not a restart loop.
- **Windowing** (WIN-1 to WIN-5): per-source interval (15–60 s), early
  evaluation on trigger lines, ignore patterns, a backlog cap that keeps
  triggers and the newest lines, stable evidence ids, one model queue per
  llama.cpp slot.
- **Model** (MOD-1 to MOD-5): swappable in `config.yaml`: any OpenAI-compatible
  server, such as llama.cpp, or OpenRouter. Each source keeps one conversation
  (chunks of whole lines as turns, each ending with a short reminder), reset
  with overlap before 64k tokens. Calls pinned to a slot: for example slot 0
  for one busy app, slot 1 for the rest. Schema-constrained JSON, one retry, citations checked.
  Noise is a finding too. Muted incidents reach the model with their reason.
  Per-source `drop_findings` rules drop, lower to a set severity, or only
  count (`count_as`) findings the app's owners have said are never problems,
  in code (SRC-6b).
- **Incidents** (INC-1 to INC-5): the only dedupe is "sent and not resolved
  since". A recurrence after resolution is sent again and linked to the old
  incident, unless all its lines were written before the fix ("before_fix").
  Per-source minimum severity and hourly cap, a global hourly cap, one
  follow-up when severity rises. Unacknowledged low incidents not seen for
  24 h and medium ones not seen for 72 h are closed automatically (`stale`),
  unless their escalation was never delivered. After such a close, lines
  written since the incident was last seen open a recurrence.
- **Escalation** (ESC-1 to ESC-5): an outbox with retries, sent through
  relay-client (`post_to_channel` / `send_dm`). Replies starting with ack,
  resolved, mute or unmute, and acknowledgement statuses on an escalation
  (investigating, resolved, false_positive, ...), are applied in code;
  anything else gets a short local-model turn with incident tools. Messages
  tag the agent the model names as clearly responsible, else the app's
  contact in Relay, else the log's agents. New incidents attach a redacted
  snapshot of the judged lines.
- **Daily reports**: one file per app per day plus the monitor's own, built
  in code and posted in #daily-log-report with the file attached, tagging
  the app's contact in Relay (or its leads while it has none). Each starts
  with what needs attention (medium or higher, not muted) with owner and
  age; low incidents and counted findings are numbers. A reply to a
  report that updates incidents is handled by a model turn. Per-source
  `error_patterns` add lines to count as errors (SRC-6c).
- **Watchdog**: a separate standard-library script on a 5-minute timer. It
  posts if the monitor is down, hung or stuck, if reports didn't go out, or
  if a remote machine stays unreachable.
- **Replay** (EVAL-1): run a saved log (or a `journalctl -o json` export)
  through the real pipeline on the log's own clock and report what would have
  been escalated.

- **Web UI** (`log-monitor ui`, a separate process): logs (add, add several,
  edit, archive), current and resolved incidents with filters and status
  changes, the daily reports (today built live), and settings. See
  `Log Monitor — web UI spec.md`. Can be served on a tailnet with
  `tailscale serve` (see Deploy).
- **Live config** (SRC-3): the monitor watches config.yaml. Added, removed,
  paused, archived and changed logs apply within seconds. Other settings are
  flagged (UI and heartbeat) until a restart.

Not built yet: the UI's dry run (UI-3) and model statistics view, a labelled
replay set (EVAL-2/3).

## Use

```sh
uv sync
cp config.example.yaml config.yaml          # edit sources and model
uv run log-monitor check-model               # one sample window to the model
uv run log-monitor run                       # watch all sources
uv run log-monitor replay data/app.log --source my-source --json report.json
uv run log-monitor incidents                 # list; also show/ack/resolve/mute/unmute/reopen ID
uv run log-monitor ui --port 7790            # the web UI (127.0.0.1 only)
uv run log-monitor report --day 2026-12-24 --out /tmp/r   # preview a day's reports
uv run pytest
```

Secrets go in `.env.secrets` next to the config, never in it:
`RELAY_TOKEN` (the monitor's agent token from Relay's Settings, External
agents) and, only if an OpenRouter model is configured, `OPENROUTER_API_KEY`.
`relay-client` is installed with the project (from t-hem/relay over SSH).

Remote sources need `ssh <host>` to work non-interactively (BatchMode) from
the monitor's user; the monitor only runs `journalctl` reads there.

## Deploy

```sh
uv sync
systemctl --user link ~/log-monitor/deploy/log-monitor.service
systemctl --user enable --now log-monitor
systemctl --user link ~/log-monitor/deploy/log-monitor-watchdog.service
systemctl --user enable --now ~/log-monitor/deploy/log-monitor-watchdog.timer
systemctl --user edit log-monitor-watchdog.service  # Environment=LOG_MONITOR_WATCHDOG_MENTION=<username>
systemctl --user link ~/log-monitor/deploy/log-monitor-ui.service
systemctl --user enable --now log-monitor-ui
sudo tailscale serve --bg --https=8447 http://127.0.0.1:7790   # tailnet only
journalctl --user -u log-monitor -f          # its own log
systemctl --user restart log-monitor         # after a git pull (config changes apply by themselves,
                                             # except settings outside the logs: see the UI)
systemctl --user restart log-monitor-ui      # after a git pull that changes the UI
```
