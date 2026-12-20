# Log Monitor

Watches log files, has a model read new lines in rolling windows, and (later)
escalates real problems to Agent Discord. See `Log Monitor — design doc.md`.

## Status

Built so far:

- **Tailing** (SRC-0, SRC-1, SRC-4): many sources at once, each in its own task.
  A source is a file, a glob or a directory. Files are tracked by inode, so
  rename rotation, copytruncate and globs that match rotated names are handled
  without losing or re-reading lines. Offsets are saved to SQLite only after a
  window has been judged.
- **Journald** (SRC-5): a source can be a systemd unit (user or system)
  instead of files, read with `journalctl -o json` and resumed from a saved
  cursor. Lines carry the timestamp, priority and process, and systemd's own
  start/stop messages for the unit are included.
- **Windowing** (WIN-1 to WIN-5): per-source interval (15–60 s), early evaluation
  on trigger lines, ignore patterns, line and character caps that keep triggers
  and the newest lines, stable evidence ids, one model queue that merges a
  source's waiting windows.
- **Model** (MOD-1 to MOD-4): swappable in `config.yaml`. OpenRouter or any
  OpenAI-compatible server (llama.cpp, vLLM, ...). JSON-schema constrained
  output, one retry on invalid output, citations checked against the window.
  If the model is down, windows wait and nothing is lost.

Next:

1. Incidents and the INC-2 gate (sent and not yet resolved).
2. Replay mode (EVAL-1), escalation to Agent Discord, and the web UI.

## Use

```sh
uv sync
cp config.example.yaml config.yaml          # edit sources and model
echo 'OPENROUTER_API_KEY=sk-or-...' > .env.secrets
uv run log-monitor check-model               # one sample window to the model
uv run log-monitor run                       # watch all sources
uv run pytest
```
