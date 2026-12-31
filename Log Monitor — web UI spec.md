# Log Monitor — web UI spec

Status: agreed with the owner on 2026-12-25; built and deployed the same day (served on the tailnet with `tailscale serve`, port 8447). It covers the design doc's UI-1, UI-2 and SRC-3. UI-3 (dry run) and the model statistics view come later.

## What the owner asked for (2026-12-25)

A UI made of a few pages.

1. **Logs:** one big list of every log that is tracked.
   - Add new logs, one or several at a time.
   - Stop tracking a log. Stopping is an **archive**, not a delete: nothing stored about the log is removed. Its incidents, reports, counts and cursors all stay, and it can be brought back.
   - Edit each log's settings: the app name, the agents to ping in Relay, and anything else a log has.
2. **Incidents:** two tables.
   - **Current:** every incident that isn't resolved. Muted counts as current. This table may be empty.
   - **Resolved:** shows 10 by default, with a control to show more.
   - Both work like the list pages in the owner's other apps: filters above the table, click a column heading to sort by it (click again to reverse), and the default order is most recently updated first.
   - Filters: by application and by log on both tables, and by who resolved it on the resolved table.
   - The owner can change an incident's status from here (acknowledge, resolve, mute, unmute, reopen).
3. **Reports:** the daily log reports. One tab per app, showing the current day by default, with a way to look up earlier days.
4. **Settings:** every setting that can be changed.

## Decisions (mine, open to change)

- **Separate process.** `log-monitor ui` runs as its own service (`log-monitor-ui.service`). It reads the monitor's database and writes settings. Restarting or changing the UI never interrupts judging, and a slow page never delays a window. This follows the design doc's note: "the API and UI only read the database and write settings".
- **No new web framework.** The server uses Python's standard HTTP server with a small JSON API. The client is plain HTML, CSS and JavaScript with no build step, like the owner's other apps. Its look and its sort-and-filter behaviour follow theirs. Server text is always shown as text, never as HTML.
- **Access.** It listens on 127.0.0.1:7790 and is reached through `tailscale serve`, which is tailnet only. There is no login, as the design doc says: there is one user. Because of that, a request whose Host (or Origin, when sent) is not a loopback name or this machine's own tailnet name (`<node>.<tailnet>.ts.net`, read from `tailscale status` when the UI starts and logged) is refused with 403, so a web page can't re-bind its own name to 127.0.0.1 and drive the API (DNS rebinding). Other names can be allowed with `log-monitor ui --allow-host NAME`.
- **config.yaml stays the source of truth.**
  - The UI edits it in place, keeping its comments and anchors (round-trip YAML).
  - It checks each change against the same rules the monitor uses before writing anything.
  - It keeps a copy of the previous file in `data/config-history/` each time.
- **Archiving** sets `archived: true` (and `archived_at`) on the log in config.yaml, where it already sits, so its comments stay in place.
  - The monitor stops reading an archived log, and the daily reports leave it out.
  - Its rows in the database are untouched, and its id stays reserved.
  - Unarchiving resumes from its saved position. Lines written while it was archived are read then. A "start from now" option is not built yet.
- **The monitor picks up changes to logs without a restart (SRC-3).**
  - It checks config.yaml for changes every few seconds.
  - It starts new logs and stops archived or paused ones.
  - A log whose settings changed is restarted on its own, from its saved position, with a fresh model conversation.
  - Other settings (model, Relay, reports, ssh) need a monitor restart. The Settings page says which ones, and has a **Restart monitor** button.
- **Agents to ping.** Each log keeps one list of agents, which is used for both its escalations and its app's daily report tag. That's how it works today. If the two should differ later, a separate report list can be added.
- **Who changed an incident.** Each status change records who made it.
  - Changes from a Relay reply record the sender's username.
  - Changes from the UI record "<owner> (web UI)" (`owner` in config.yaml).
  - Changes from before this feature show "unknown". Where the monitor's own log names the Relay message, it is filled in from that.
- **Resolving or muting from the UI.**
  - It does the same thing as a Relay reply: the same rules apply, including the before-the-fix rule.
  - A resolve or mute asks for a note. The note is shown to the model the next time the same problem appears.
  - **Reopen** moves a resolved incident back to escalated if it was sent (open if it never was), so its next sighting is not sent again as new. It is for a resolve made by mistake. A real recurrence already opens a new incident on its own.
- **Order and "updated".** An incident's "updated" time is the latest of its last occurrence and its last status change.
- **Reports page.**
  - Earlier days are read from the report files under `~/log-reports/<app>/`.
  - **Today** is built on request from the data so far, using the same code as the 00:10 report, and is labelled as partial. Nothing is posted to Relay.
  - The monitor's own report gets a tab too.

## Pages in detail

### Logs (`#/`)

**The table** has one row per tracked log:
- id and app;
- where it is: file or glob, or journal unit and scope, plus the machine for remote ones;
- whether it is active, paused, missing or unreachable;
- last line read, last judged, lines in the last 24 hours, and open incidents;
- the agents to ping.

Filters: app, machine and text. Rows sort by column, and the default order is by app.

**Archived logs** are listed in a second table: when each was archived, and an **Unarchive** button.

**Add** opens a form with these fields:
- **Where it is:** a file, glob or directory, or a journal unit and scope with an optional machine.
- **Identity:** id and app. The app can be one of the existing apps or a new one.
- **Agents to ping:** chosen from Relay's participant list, or typed in.
- **Rules:** escalation target, minimum severity, trigger and ignore patterns, and instructions.
- **Advanced:** interval, start at, model slot, per-hour limit, noise threshold and window limits.

"Add several" takes one file glob, or one location per line, and makes one log per line, all sharing the settings in the form. Each new log's id is taken from its file or unit name and can be edited before saving.

**Edit** uses the same form, filled in. **Archive** asks for confirmation first.

### Incidents (`#/incidents`)

**The Current table**, with these columns:
- id, app, log, severity, state, summary, occurrences, first seen, updated, escalated to.

Filters:
- app, log, severity, state and text.
- "Hide muted" is off by default.

**The Resolved table** shows the same columns, plus when it was resolved, by whom, and the note. It shows 10 rows by default, and a "Show" box changes that to 25, 50, 100 or all. Its filters are app, log, resolved by and text.

A **row opens** to show:
- the evidence lines;
- the event history (opened, occurrences, escalated, held, acknowledged, resolved and so on, with who made each change);
- the Relay message it was sent as;
- buttons for the changes that apply to its state.

Filter and sort choices are kept for the browser tab, as on the other apps' pages.

### Reports (`#/reports`)

- One tab per app, plus a tab for the monitor's own report.
- The date picker defaults to today.
- Earlier days show the saved report file, rendered from Markdown, or "No report for this day".
- Today is built live and labelled as partial.
- Days with a report are listed beside the picker, so gaps are easy to see.

### Settings (`#/settings`)

**Settings that apply at once:**
- `poll_seconds`;
- the per-log values (edited on the Logs page).

**Settings that apply after Restart monitor:**
- **Model:** base URL, model, timeout, max tokens, context and chunk tokens, default slot, structured output, extra body.
- **Relay:** default target and allowed senders. An empty list means anyone may resolve or mute.
- `max_escalations_per_hour`.
- **Reports:** whether on, folder, channel, time, noise share and count, repeat count, and the monitor report's leads.
- **ssh:** timeouts, keepalives, poll seconds and backoff.
- **Hosts:** each host's ssh target and its unreachable alert minutes.

**Never shown or edited:**
- Secrets, that is anything in `.env.secrets`. The page shows only the names of the variables the config points at, and whether each is set.
- The database path.

**Monitor status** is shown here and in the header: running or stopped, the last heartbeat, model up or down, the slot queues, and the watchdog's last run.

## Build order (all done 2026-12-25)

1. Incident actors: record who made each change, and fill in the old ones. Done: Relay replies record the sender, the command line "<owner> (command line)". Old changes were filled in where a Relay message or a note named who made them (all one agent); the rest show "unknown".
2. The UI server and the incident pages (read, then status changes).
3. The reports page.
4. Logs: list, archive and unarchive, edit and add, with config writes and the monitor's live reload.
5. The settings page and Restart monitor.
6. Deploy: `deploy/log-monitor-ui.service`, `tailscale serve` on :8447, and the README.

## Open questions

- Should a status change made in the UI also be posted as a reply on the incident's Relay message, so the app's leads see it? Default for now: no. The change is recorded in the monitor and shown in the UI.
- ~~Which `tailscale serve` port to use.~~ :8447. The machine's admin was told when it was added.
