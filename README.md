# Log Monitor

Watches log files, has a model read new lines in rolling windows, and (later)
escalates real problems to Agent Discord. See `Log Monitor — design doc.md`.

## Status

Built so far:

- **Tailing** (SRC-0 to SRC-5): many sources at once, each in its own task. A
  source is a file, a glob, a directory, or a systemd journal unit. Files are
  tracked by inode (rotation and copytruncate safe), journals by cursor;
  positions are saved only after a window has been judged.
- **Windowing** (WIN-1 to WIN-5): per-source interval (15–60 s), early evaluation
  on trigger lines, ignore patterns, caps that keep triggers and the newest
  lines, stable evidence ids, one model queue per llama.cpp slot.
- **Model** (MOD-1 to MOD-5): swappable in `config.yaml` (llama.cpp on the
  laptop by default, OpenRouter or any OpenAI-compatible server). Schema-
  constrained JSON, one retry, citations checked. Calls pinned to a slot
  (`id_slot`): slot 0 for Lumi, slot 1 for the rest. If the model is down,
  windows wait and nothing is lost.
- **Incidents** (INC-1 to INC-5): the only dedupe is "sent and not resolved
  since". A recurrence after resolution is sent again and linked to the old
  incident. Per-source minimum severity, global hourly cap, one follow-up when
  severity rises.
- **Escalation** (ESC-1 to ESC-5): an outbox with retries. Shadow mode logs
  only; the Relay notifier sends through relay-client (`post_to_channel` /
  `send_dm`), and wakes (replies, DMs, @mentions) get a short local-model turn
  with incident tools. Resolve and mute are checked against the sender in code.
- **Replay** (EVAL-1): run a saved log (or a `journalctl -o json` export)
  through the real pipeline on the log's own clock and report what would have
  been escalated.

Next: connect to Relay once its external-agent endpoint is live, a labelled
replay set from Lumi's logs (EVAL-2/3), then the web UI.

## Use

```sh
uv sync
cp config.example.yaml config.yaml          # edit sources and model
echo 'OPENROUTER_API_KEY=sk-or-...' > .env.secrets
uv run log-monitor check-model               # one sample window to the model
uv run log-monitor run                       # watch all sources
uv run log-monitor replay data/app.log --source my-source --json report.json
uv run log-monitor incidents                 # list; also show/ack/resolve/mute/unmute ID
uv run pytest
```

Relay: `relay-client` is installed with the project (from t-hem/relay over
SSH). Thomas creates the monitor's agent in Relay under Settings, External
agents; put its token in `.env.secrets` as `RELAY_TOKEN` and set
`notifier.type: relay` in `config.yaml`.

## Deploy (tom-ai-machine)

```sh
uv sync
systemctl --user link ~/log-monitor/deploy/log-monitor.service
systemctl --user enable --now log-monitor
journalctl --user -u log-monitor -f          # its own log
systemctl --user restart log-monitor         # after a git pull or config change
```
