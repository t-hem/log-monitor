// Log Monitor web UI. Plain modules, no build step. Every server-supplied string is
// rendered as text, never as HTML. There is no login: the server listens on this machine
// only and is reached through tailscale serve. See "Log Monitor — web UI spec.md".

// ---------- tiny helpers ----------

/** Builds an element. Strings become text nodes; attributes starting with "on" are handlers. */
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs ?? {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (key === 'class') el.className = value;
    else if (key in el && typeof value !== 'string') el[key] = value;
    else el.setAttribute(key, value === true ? '' : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}
const $ = id => document.getElementById(id);
/** Unix seconds → local date and time. */
const when = ts => ts ? new Date(ts * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—';
const ago = secs => secs === null || secs === undefined ? '—' : secs < 90 ? `${Math.round(secs)}s ago` : secs < 5400 ? `${Math.round(secs / 60)}m ago` : secs < 172800 ? `${(secs / 3600).toFixed(1)}h ago` : `${Math.round(secs / 86400)}d ago`;
const pill = (text, kind = '') => h('span', { class: `pill ${kind}` }, text);
const incId = id => `inc_${String(id).padStart(4, '0')}`;
const order = (a, b) => typeof a === 'string' ? a.localeCompare(b) : (a ?? -Infinity) - (b ?? -Infinity);

let toastTimer;
function toast(text, error = false) {
  const el = $('toast');
  el.textContent = text; el.className = error ? 'error' : ''; el.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { el.hidden = true; }, error ? 9000 : 4000);
}

async function api(route, body, method = body === undefined ? 'GET' : 'POST') {
  const response = await fetch(route, {
    method, headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body), signal: AbortSignal.timeout(60000),
  });
  const value = await response.json().catch(() => null);
  if (!response.ok) {
    const fields = (value?.error?.fields ?? []).map(f => `${f.path}: ${f.message}`);
    throw new Error([value?.error?.message ?? `Request failed (${response.status})`, ...fields].join('\n'));
  }
  return value;
}
/** Runs an action, reports its outcome, and re-renders the current page. */
async function act(label, fn) {
  try { const result = await fn(); if (label) toast(label); await render(); return result; }
  catch (error) { toast(error.message, true); }
}
const option = (value, label, current) => h('option', { value, selected: value === current || undefined }, label);
const countBy = (list, keyOf) => list.reduce((m, item) => m.set(keyOf(item), (m.get(keyOf(item)) ?? 0) + 1), new Map());

/** Filters and sort order per list, kept for this browser tab (like Job Finder's lists). */
function listState(name, defaults) {
  const state = Object.assign({ ...defaults }, JSON.parse(sessionStorage.getItem(`lm.${name}`) ?? '{}'));
  return { state, save: () => sessionStorage.setItem(`lm.${name}`, JSON.stringify(state)), defaults };
}

/** A column heading that sorts by its key; a second click reverses. */
function sortHeading(st, label, key, refresh) {
  const current = st.state.sort?.key === key;
  return h('th', { class: 'sortable', title: 'Sort by this column; again to reverse', onclick: () => {
    st.state.sort = current ? { key, dir: -st.state.sort.dir } : { key, dir: 1 }; st.save(); refresh();
  } }, label, current ? (st.state.sort.dir > 0 ? ' ▲' : ' ▼') : '');
}

// ---------- router ----------

const routes = [
  [/^#?\/?$/, logsPage], [/^#\/incidents$/, incidentsPage], [/^#\/reports$/, reportsPage],
  [/^#\/settings$/, settingsPage],
];
let rendering = 0;
async function render() {
  const hash = location.hash || '#/';
  for (const link of $('nav').querySelectorAll('a')) link.classList.toggle('active', link.getAttribute('href') === hash.split('?')[0]);
  const ticket = ++rendering;
  for (const [pattern, page] of routes) {
    const match = hash.split('?')[0].match(pattern);
    if (!match) continue;
    try {
      const content = await page(...match.slice(1).map(decodeURIComponent));
      if (ticket === rendering) $('view').replaceChildren(...[content].flat(Infinity).filter(node => node !== null && node !== undefined && node !== false));
    } catch (error) { if (ticket === rendering) $('view').replaceChildren(h('h1', {}, 'Error'), h('pre', {}, error.message)); }
    void refreshHeader();
    return;
  }
  $('view').replaceChildren(h('h1', {}, 'Not found'));
}
async function refreshHeader() {
  try {
    const [status, current] = await Promise.all([api('/api/status'), api('/api/incidents?view=current')]);
    const hb = status.heartbeat_age;
    const alive = status.service === 'active' && hb !== null && hb < 180;
    const model = status.model_down_since ? ` · model down since ${when(status.model_down_since)}` : '';
    $('service-state').replaceChildren(h('span', { class: alive ? 'state-ok' : 'state-bad' }, alive ? '● monitor running' : `● monitor ${status.service}`),
      h('span', {}, ` · heartbeat ${ago(hb)}${model}`));
    const n = current.items.filter(i => i.state !== 'muted').length;
    $('incident-count').textContent = String(n); $('incident-count').hidden = n === 0;
  } catch { /* the page itself reports errors */ }
}
window.addEventListener('hashchange', render);
render();
setInterval(refreshHeader, 30000);

// ---------- incidents ----------

const SEVERITY_RANK = { low: 0, medium: 1, high: 2, critical: 3 };
const SEVERITY_PILL = { critical: 'crit', high: 'high', medium: 'medium', low: 'low' };
const STATE_PILL = { open: 'open-state', escalated: 'warn', acknowledged: '', muted: 'muted-state', resolved: 'good' };
const STATE_ORDER = ['escalated', 'open', 'acknowledged', 'muted', 'resolved'];
const INCIDENT_SORTS = {
  id: i => i.id, app: i => i.app.toLowerCase(), source: i => i.source_id, severity: i => SEVERITY_RANK[i.severity] ?? -1,
  state: i => STATE_ORDER.indexOf(i.state), summary: i => i.summary.toLowerCase(), occurrences: i => i.occurrences,
  first_seen: i => i.first_seen, updated: i => i.updated_at, resolved_at: i => i.resolved_at ?? 0,
  resolved_by: i => (i.resolved_by ?? '').toLowerCase(),
};
// What can be done from each state (incidents.py enforces the same rules).
const ACTIONS = {
  open: ['resolve', 'mute'], escalated: ['acknowledge', 'resolve', 'mute'], acknowledged: ['resolve', 'mute'],
  muted: ['unmute', 'resolve'], resolved: ['reopen'],
};
const ACTION_LABELS = { acknowledge: 'Acknowledge', resolve: 'Resolve', mute: 'Mute', unmute: 'Unmute', reopen: 'Reopen' };
const NOTE_HINT = {
  resolve: 'What fixed it. Resolve only once the fix is live (restarted if it needs a restart). The model sees this note if the problem appears again.',
  mute: 'Why it is harmless. The model sees this note while it is muted.',
  reopen: 'Why: for a resolve made by mistake. A real recurrence opens a new incident by itself.',
  acknowledge: 'Optional: who is on it.',
};

const openRows = { current: new Set(), resolved: new Set() }; // expanded rows survive a re-render

async function incidentsPage() {
  const [current, resolved] = await Promise.all([api('/api/incidents?view=current'), api('/api/incidents?view=resolved')]);
  return [
    h('h1', {}, `Current incidents (${current.items.length})`),
    h('p', { class: 'muted' }, 'Everything not resolved, muted included. Most recently updated first; click a column heading to sort by it, and a row to see its evidence, history and actions.'),
    incidentTable('current', current.items),
    h('h1', { style: 'margin-top:34px' }, `Resolved incidents (${resolved.items.length})`),
    incidentTable('resolved', resolved.items),
  ];
}

function incidentTable(view, items) {
  const resolved = view === 'resolved';
  const st = listState(`incidents.${view}`, { app: '', source: '', severity: '', state: '', by: '', text: '', hideMuted: false, limit: 10, sort: null });
  const { state } = st;
  const open = openRows[view];
  const holder = h('div', {});
  const showing = h('span', { class: 'muted' });

  const shown = () => {
    const text = state.text.trim().toLowerCase();
    const kept = items.filter(i => (!state.app || i.app === state.app) && (!state.source || i.source_id === state.source)
      && (!state.severity || i.severity === state.severity) && (resolved || !state.state || i.state === state.state)
      && (resolved || !state.hideMuted || i.state !== 'muted') && (!resolved || !state.by || i.resolved_by === state.by)
      && (!text || [incId(i.id), i.incident_key, i.summary, i.resolution_note ?? ''].some(v => v.toLowerCase().includes(text))));
    const { key, dir } = state.sort ?? {};
    const fn = key && INCIDENT_SORTS[key];
    // Default and tie-break: most recently updated first.
    kept.sort((a, b) => (fn ? dir * order(fn(a), fn(b)) : 0) || order(b.updated_at, a.updated_at));
    return kept;
  };

  const set = (field, value) => { state[field] = value; st.save(); refresh(); };
  const select = (field, anyLabel, values, label = v => v) => h('select', { onchange: e => set(field, e.target.value) },
    option('', anyLabel, state[field]), [...values.keys()].sort(order).map(v => option(v, `${label(v)} (${values.get(v)})`, state[field])));
  const filterFields = ['app', 'source', 'severity', 'state', 'by', 'text', 'hideMuted'];
  const clear = h('button', { onclick: () => { for (const f of filterFields) state[f] = st.defaults[f]; st.save(); void render(); } }, 'Clear filters');
  const filters = h('div', { class: 'row filters' },
    h('input', { type: 'text', placeholder: 'Search id, key, summary', value: state.text, oninput: e => set('text', e.target.value) }),
    select('app', 'Any app', countBy(items, i => i.app)),
    select('source', 'Any log', countBy(items, i => i.source_id)),
    select('severity', 'Any severity', countBy(items, i => i.severity)),
    resolved ? select('by', 'Resolved by anyone', countBy(items, i => i.resolved_by ?? 'unknown'))
      : select('state', 'Any state', countBy(items, i => i.state)),
    resolved ? null : h('label', { class: 'inline' }, h('input', { type: 'checkbox', checked: state.hideMuted, onchange: e => set('hideMuted', e.target.checked) }), 'Hide muted'),
    resolved ? h('label', { class: 'inline' }, 'Show', h('select', { onchange: e => set('limit', Number(e.target.value)) },
      [10, 25, 50, 100, 0].map(n => option(String(n), n ? String(n) : 'all', String(state.limit))))) : null,
    clear, showing);

  const columns = () => [
    sortHeading(st, 'Id', 'id', refresh), sortHeading(st, 'App', 'app', refresh), sortHeading(st, 'Log', 'source', refresh),
    sortHeading(st, 'Severity', 'severity', refresh), resolved ? null : sortHeading(st, 'State', 'state', refresh),
    sortHeading(st, 'Summary', 'summary', refresh), sortHeading(st, 'Seen', 'occurrences', refresh),
    sortHeading(st, 'First seen', 'first_seen', refresh), sortHeading(st, 'Updated', 'updated', refresh),
    resolved ? sortHeading(st, 'Resolved', 'resolved_at', refresh) : h('th', {}, 'Sent to'),
    resolved ? sortHeading(st, 'By', 'resolved_by', refresh) : null,
  ].filter(Boolean);
  const width = resolved ? 10 : 10;

  const rows = i => {
    const tr = h('tr', { class: `clickable${open.has(i.id) ? ' expanded' : ''}`, onclick: () => { if (open.has(i.id)) open.delete(i.id); else open.add(i.id); refresh(); } },
      h('td', { class: 'nowrap' }, incId(i.id)), h('td', {}, i.app), h('td', {}, i.source_id),
      h('td', {}, pill(i.severity, SEVERITY_PILL[i.severity])),
      resolved ? null : h('td', {}, pill(i.state, STATE_PILL[i.state])),
      h('td', {}, h('div', {}, i.summary), h('div', { class: 'muted' }, i.incident_key, i.recurrence_of ? ` · came back after ${incId(i.recurrence_of)}` : ''),
        resolved && i.resolution_note ? h('div', { class: 'muted' }, `Note: ${i.resolution_note}`) : null),
      h('td', {}, `×${i.occurrences}`), h('td', { class: 'muted nowrap' }, when(i.first_seen)), h('td', { class: 'muted nowrap' }, when(i.updated_at)),
      resolved ? h('td', { class: 'muted nowrap' }, when(i.resolved_at)) : h('td', { class: 'muted' }, i.sent_to ?? (i.escalated_at ? 'sent' : 'not sent')),
      resolved ? h('td', {}, i.resolved_by ?? 'unknown') : null);
    if (!open.has(i.id)) return tr;
    const cell = h('td', { colspan: width }, h('p', { class: 'muted' }, 'Loading…'));
    void incidentDetail(i.id).then(nodes => cell.replaceChildren(...nodes)).catch(e => cell.replaceChildren(h('p', { class: 'error-text' }, e.message)));
    return [tr, h('tr', { class: 'detail' }, cell)];
  };

  function refresh() {
    const all = shown();
    const limit = resolved && state.limit ? state.limit : all.length;
    const visible = all.slice(0, limit);
    const filtered = all.length < items.length;
    showing.textContent = [filtered ? `${all.length} of ${items.length} match` : null,
      visible.length < all.length ? `showing the newest ${visible.length}` : null].filter(Boolean).join(', ');
    clear.hidden = !filterFields.some(f => state[f] !== st.defaults[f]);
    holder.replaceChildren(!visible.length ? h('p', { class: 'empty' }, resolved ? 'Nothing resolved matches.' : 'No current incidents.')
      : h('table', {}, h('thead', {}, h('tr', {}, columns())), h('tbody', {}, visible.map(rows))));
  }
  refresh();
  return [filters, holder];
}

async function incidentDetail(id) {
  const inc = await api(`/api/incidents/${id}`);
  const note = h('textarea', { rows: 2, placeholder: 'Note' });
  const hint = h('div', { class: 'hint' });
  const actions = (ACTIONS[inc.state] ?? []).filter(a => !(a === 'reopen' && inc.came_back_as));
  const buttons = actions.map(a => h('button', {
    class: a === 'resolve' ? 'primary' : '',
    onmouseenter: () => { hint.textContent = NOTE_HINT[a] ?? ''; },
    onclick: e => { e.stopPropagation(); void act(`${incId(id)}: ${ACTION_LABELS[a].toLowerCase()} done.`, () => api(`/api/incidents/${id}`, { action: a, note: note.value })); },
  }, ACTION_LABELS[a]));
  return [
    h('div', { class: 'grid' },
      h('div', {}, h('h3', {}, 'Evidence'), inc.evidence.length
        ? h('div', { class: 'evidence' }, inc.evidence.map(e => h('div', {}, h('span', { class: 'eid' }, `${e.evidence_id}  `), e.line)))
        : h('p', { class: 'muted' }, 'No evidence lines kept.')),
      h('div', {}, h('h3', {}, 'Details'),
        h('div', {}, `Category: ${inc.category} · key `, h('code', {}, inc.incident_key)),
        h('div', {}, `First seen ${when(inc.first_seen)}, last seen ${when(inc.last_seen)}, ${inc.occurrences} occurrence(s).`),
        inc.resolution_note ? h('div', {}, `Note: ${inc.resolution_note}`) : null,
        inc.came_back_as ? h('div', {}, `Came back as ${incId(inc.came_back_as)}.`) : null,
        inc.deliveries.length ? h('div', { class: 'muted' }, inc.deliveries.map(d => h('div', {},
          `${d.kind === 'escalation' ? 'Sent' : 'Follow-up'} to ${d.target ?? 'default target'}`,
          d.tagged.length ? `, tagging ${d.tagged.map(m => '@' + m.replace(/^@/, '')).join(' ')}${TAGGED_AS[d.tagged_as] ?? ''}` : '', ': ',
          d.sent_at ? `${when(d.sent_at)}${d.delivery_ref ? ` (Relay message ${d.delivery_ref})` : ''}` : d.refused_at ? `refused (${d.last_error ?? ''})` : `not sent yet${d.last_error ? ` (${d.last_error})` : ''}`))) : h('div', { class: 'muted' }, 'Not sent to Relay (below its log\'s minimum severity, or held back).'))),
    h('h3', {}, 'History'),
    h('table', {}, h('thead', {}, h('tr', {}, h('th', {}, 'When'), h('th', {}, 'What'), h('th', {}, 'By'), h('th', {}, 'Detail'))),
      h('tbody', {}, inc.events.filter(e => e.kind !== 'occurrence').map(e => h('tr', {}, h('td', { class: 'muted nowrap' }, when(e.at)), h('td', {}, e.kind),
        h('td', {}, e.actor ?? (['acknowledged', 'resolved', 'muted', 'unmuted', 'reopened', 'reply'].includes(e.kind) ? 'unknown' : '')), h('td', {}, e.detail ?? ''))))),
    actions.length ? h('div', { class: 'actions', onclick: e => e.stopPropagation() }, note, ...buttons) : null,
    actions.length ? hint : null,
  ];
}

// ---------- reports ----------

let reportApp = sessionStorage.getItem('lm.report.app');
let reportDay = null;

async function reportsPage() {
  const meta = await api('/api/reports');
  if (!reportApp || !meta.apps.includes(reportApp)) reportApp = meta.apps[0];
  reportDay ??= meta.today;
  const tabs = h('div', { class: 'tabs' }, meta.apps.map(app => h('button', {
    class: app === reportApp ? 'active' : '', onclick: () => { reportApp = app; sessionStorage.setItem('lm.report.app', app); void render(); } }, app)));
  const picker = h('input', { type: 'date', value: reportDay, max: meta.today, onchange: e => { reportDay = e.target.value || meta.today; void render(); } });
  const days = (meta.days[reportApp] ?? []).slice(0, 14);
  const dayLinks = h('div', { class: 'days' }, h('span', { class: 'muted' }, 'Days with a report:'),
    days.length ? days.map(d => h('a', { href: '#/reports', class: d === reportDay ? 'current' : '', onclick: e => { e.preventDefault(); reportDay = d; void render(); } }, d)) : h('span', { class: 'muted' }, 'none yet'),
    reportDay !== meta.today ? h('a', { href: '#/reports', onclick: e => { e.preventDefault(); reportDay = meta.today; void render(); } }, 'today') : null);
  const r = await api(`/api/reports/day?${new URLSearchParams({ app: reportApp, day: reportDay })}`);
  const body = r.text ? h('div', { class: 'report' }, markdown(r.text))
    : h('p', { class: 'empty' }, r.missing_file ? `The report for this day was written to ${r.path}, but the file is gone.` : 'No report for this day.');
  return [h('h1', {}, 'Daily log reports'), tabs, h('div', { class: 'row' }, picker, dayLinks),
    r.partial ? h('div', { class: 'partial' }, 'Today so far: built now from the data up to this minute, with the same code as the 00:10 report. Nothing is posted, and it is not saved.') : null,
    r.path ? h('p', { class: 'muted' }, `${r.path}${r.posted_at ? ` · posted to Relay ${when(r.posted_at)}` : ' · not posted to Relay'}`) : null,
    body];
}

/** The subset of Markdown the reports use, built as DOM nodes (never as HTML). */
function markdown(text) {
  const out = [];
  const lines = text.split('\n');
  let i = 0;
  const inline = s => {
    const parts = [];
    const re = /(`[^`]+`|\*\*[^*]+\*\*)/g;
    let last = 0, m;
    while ((m = re.exec(s))) {
      if (m.index > last) parts.push(s.slice(last, m.index));
      parts.push(m[0].startsWith('`') ? h('code', {}, m[0].slice(1, -1)) : h('strong', {}, m[0].slice(2, -2)));
      last = m.index + m[0].length;
    }
    if (last < s.length) parts.push(s.slice(last));
    return parts;
  };
  const cells = row => row.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (line.startsWith('```')) {
      const code = []; i++;
      while (i < lines.length && !lines[i].startsWith('```')) code.push(lines[i++]);
      i++; out.push(h('pre', {}, code.join('\n'))); continue;
    }
    const head = line.match(/^(#{1,4})\s+(.*)$/);
    if (head) { out.push(h(`h${head[1].length}`, {}, inline(head[2]))); i++; continue; }
    if (line.trim().startsWith('|') && i + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[i + 1])) {
      const header = cells(line);
      const align = cells(lines[i + 1]).map(c => c.endsWith(':') ? 'num' : '');
      i += 2;
      const body = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) body.push(cells(lines[i++]));
      out.push(h('table', {}, h('thead', {}, h('tr', {}, header.map((c, k) => h('th', { class: align[k] }, inline(c))))),
        h('tbody', {}, body.map(row => h('tr', {}, row.map((c, k) => h('td', { class: align[k] }, inline(c))))))));
      continue;
    }
    if (/^\s*([-*]|\d+\.)\s+/.test(line)) {
      const numbered = /^\s*\d+\./.test(line);
      const items = [];
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) {
        let item = lines[i++].replace(/^\s*([-*]|\d+\.)\s+/, '');
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !/^\s*([-*]|\d+\.)\s+/.test(lines[i])) item += ' ' + lines[i++].trim();
        items.push(h('li', {}, inline(item)));
      }
      out.push(h(numbered ? 'ol' : 'ul', {}, items)); continue;
    }
    const para = [line];
    i++;
    while (i < lines.length && lines[i].trim() && !/^(#|\||```|\s*([-*]|\d+\.)\s)/.test(lines[i])) para.push(lines[i++]);
    out.push(h('p', {}, inline(para.join(' '))));
  }
  return out;
}


// ---------- logs ----------

const LOG_SORTS = {
  id: r => r.config.id, app: r => r.config.app.toLowerCase(), host: r => r.config.host || '', state: r => logState(r).label,
  last_line: r => r.last_line_at ?? 0, last_judged: r => r.last_evaluation_at ?? 0, lines: r => r.lines_24h,
  incidents: r => r.open_incidents, archived_at: r => r.config.archived_at,
};
function logState(r) {
  if (r.config.paused) return { label: 'paused', kind: 'muted-state' };
  if (r.unreachable) return { label: 'unreachable', kind: 'bad' };
  if (r.missing) return { label: 'missing', kind: 'bad' };
  if (!r.running) return { label: 'starting', kind: 'warn' };
  return { label: 'watching', kind: 'good' };
}
const where = c => c.journal ? `journal ${c.journal.unit} (${c.journal.scope})` : c.location;
let logForm = null; // { mode: 'add' | 'edit' | 'several', config }

async function logsPage() {
  const data = await api('/api/sources');
  const st = listState('logs', { app: '', host: '', text: '', sort: null });
  const { state } = st;
  const holder = h('div', {});
  const showing = h('span', { class: 'muted' });
  const set = (f, v) => { state[f] = v; st.save(); refresh(); };
  const shown = () => {
    const text = state.text.trim().toLowerCase();
    const kept = data.items.filter(r => (!state.app || r.config.app === state.app) && (!state.host || (r.config.host || 'this machine') === state.host)
      && (!text || [r.config.id, where(r.config), r.config.escalation.mentions.join(' ')].some(v => v.toLowerCase().includes(text))));
    const { key, dir } = state.sort ?? {};
    const fn = key && LOG_SORTS[key];
    return kept.sort((a, b) => (fn ? dir * order(fn(a), fn(b)) : 0) || order(LOG_SORTS.app(a), LOG_SORTS.app(b)) || order(a.config.id, b.config.id));
  };
  const select = (field, anyLabel, values) => h('select', { onchange: e => set(field, e.target.value) },
    option('', anyLabel, state[field]), [...values.keys()].sort(order).map(v => option(v, `${v} (${values.get(v)})`, state[field])));
  const filters = h('div', { class: 'row filters' },
    h('input', { type: 'text', placeholder: 'Search id, location, agent', value: state.text, oninput: e => set('text', e.target.value) }),
    select('app', 'Any app', countBy(data.items, r => r.config.app)),
    select('host', 'Any machine', countBy(data.items, r => r.config.host || 'this machine')), showing);
  const columns = () => [sortHeading(st, 'Log', 'id', refresh), sortHeading(st, 'App', 'app', refresh), sortHeading(st, 'Machine', 'host', refresh),
    sortHeading(st, 'State', 'state', refresh), sortHeading(st, 'Last line', 'last_line', refresh), sortHeading(st, 'Last judged', 'last_judged', refresh),
    sortHeading(st, 'Lines (24h)', 'lines', refresh), sortHeading(st, 'Open', 'incidents', refresh), h('th', {}, 'Agents to ping'), h('th', {})];
  const row = r => {
    const c = r.config, s = logState(r);
    return h('tr', {},
      h('td', {}, h('strong', {}, c.id), h('div', { class: 'muted' }, where(c))),
      h('td', {}, c.app), h('td', { class: 'nowrap' }, c.host || h('span', { class: 'muted' }, 'this machine')),
      h('td', {}, pill(s.label, s.kind), r.error ? h('div', { class: 'error-text' }, r.error) : null),
      h('td', { class: 'muted nowrap' }, r.last_line_at ? ago(Date.now() / 1000 - r.last_line_at) : '—'),
      h('td', { class: 'muted nowrap' }, r.last_evaluation_at ? ago(Date.now() / 1000 - r.last_evaluation_at) : '—'),
      h('td', {}, r.lines_24h.toLocaleString(), r.errors_24h ? h('div', { class: 'muted' }, `${r.errors_24h} errors`) : null),
      h('td', {}, r.open_incidents ? h('a', { href: '#/incidents', onclick: () => openIncidentsFor(c.id) }, String(r.open_incidents)) : '0'),
      h('td', {}, c.escalation.mentions.map(m => `@${m}`).join(' ') || h('span', { class: 'muted' }, 'nobody')),
      h('td', { class: 'nowrap' },
        h('button', { onclick: () => { logForm = { mode: 'edit', config: structuredClone(c) }; void render(); } }, 'Edit'), ' ',
        h('button', { onclick: () => {
          if (!confirm(`Archive ${c.id}? The monitor stops reading it. Its incidents, reports and history are kept, and it can be unarchived later.`)) return;
          void act(`${c.id} archived.`, () => api(`/api/sources/${encodeURIComponent(c.id)}/archive`, {}));
        } }, 'Archive')));
  };
  function refresh() {
    const visible = shown();
    showing.textContent = visible.length < data.items.length ? `${visible.length} of ${data.items.length}` : '';
    holder.replaceChildren(visible.length ? h('table', {}, h('thead', {}, h('tr', {}, columns())), h('tbody', {}, visible.map(row)))
      : h('p', { class: 'empty' }, 'No logs match.'));
  }
  refresh();
  const archived = data.archived.sort((a, b) => order(b.config.archived_at, a.config.archived_at));
  return [
    h('h1', {}, `Logs (${data.items.length})`),
    h('div', { class: 'row' },
      h('button', { class: 'primary', onclick: () => { logForm = { mode: 'add', config: { ...structuredClone(data.defaults), id: '', location: '', app: '', escalation: { ...structuredClone(data.defaults.escalation), target: '#general' } } }; void render(); } }, 'Add a log'),
      h('button', { onclick: () => { logForm = { mode: 'several', config: { ...structuredClone(data.defaults), id: '', location: '', app: '', escalation: { ...structuredClone(data.defaults.escalation), target: '#general' } } }; void render(); } }, 'Add several'),
      h('span', { class: 'muted' }, 'Changes are saved to config.yaml, and the monitor applies them by itself within a few seconds.')),
    logForm ? sourceForm(data) : null,
    filters, holder,
    h('h2', {}, `Archived (${archived.length})`),
    archived.length ? h('table', {}, h('thead', {}, h('tr', {}, h('th', {}, 'Log'), h('th', {}, 'App'), h('th', {}, 'Archived'), h('th', {}, 'Open incidents'), h('th', {}))),
      h('tbody', {}, archived.map(r => h('tr', {},
        h('td', {}, h('strong', {}, r.config.id), h('div', { class: 'muted' }, where(r.config))), h('td', {}, r.config.app),
        h('td', { class: 'muted' }, r.config.archived_at ? new Date(r.config.archived_at).toLocaleString() : '—'), h('td', {}, String(r.open_incidents)),
        h('td', {}, h('button', { onclick: () => void act(`${r.config.id} unarchived: the monitor resumes it from where it stopped.`, () => api(`/api/sources/${encodeURIComponent(r.config.id)}/unarchive`, {})) }, 'Unarchive'))))))
      : h('p', { class: 'muted' }, 'Archived logs stop being read, but nothing stored about them is deleted.'),
  ];
}
function openIncidentsFor(sourceId) {
  for (const view of ['current', 'resolved']) {
    const key = `lm.incidents.${view}`;
    const st = JSON.parse(sessionStorage.getItem(key) ?? '{}');
    sessionStorage.setItem(key, JSON.stringify({ ...st, source: sourceId }));
  }
}

const lines = text => text.split('\n').map(s => s.trim()).filter(Boolean);
const idFrom = loc => {
  const base = loc.replace(/\/+$/, '').split('/').pop().replace(/\.service$/, '').replace(/\.(log|txt|out)$/, '').replace(/[*?]/g, '');
  return base.replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '').toLowerCase() || 'log';
};

function sourceForm(data) {
  const f = logForm;
  const c = f.config;
  const several = f.mode === 'several';
  const editing = f.mode === 'edit';
  let kind = c.journal ? 'journal' : 'file';
  const errors = h('div', { class: 'error-text' });
  const field = (label, input, hint) => [h('label', {}, label), h('div', {}, input, hint ? h('div', { class: 'hint' }, hint) : null)];
  const text = (value, attrs = {}) => h('input', { type: 'text', value: value ?? '', ...attrs });
  const num = (value, attrs = {}) => h('input', { type: 'number', value: value ?? '', ...attrs });
  const area = (value, rows = 3) => h('textarea', { rows }, value ?? '');

  const id = text(c.id, { disabled: editing, placeholder: 'e.g. lumi-runtime' });
  const app = text(c.app === c.id ? (editing ? c.app : '') : c.app, { list: 'apps', placeholder: 'e.g. Lumi' });
  const kindSel = h('select', { onchange: e => { kind = e.target.value; showKind(); } }, option('file', 'A file, glob or folder', kind), option('journal', 'A systemd journal unit', kind));
  const location = text(c.location, { placeholder: '~/app/data/service.log or ~/app/logs/*.log' });
  const unit = text(c.journal?.unit, { placeholder: 'e.g. relay.service' });
  const scope = h('select', {}, option('user', 'user', c.journal?.scope ?? 'user'), option('system', 'system', c.journal?.scope ?? 'user'));
  const host = h('select', {}, option('', 'this machine', c.host), data.hosts.map(x => option(x, x, c.host)));
  const many = area('', 5);
  const preview = h('div', {});
  const target = text(c.escalation.target, { placeholder: '#general' });
  const mentions = text(c.escalation.mentions.join(', '), { placeholder: 'cabbage, ironmon-claude' });
  const severity = h('select', {}, ['low', 'medium', 'high', 'critical'].map(s => option(s, s, c.escalation.min_severity)));
  const triggers = area(c.trigger_patterns.join('\n'), 3);
  const ignores = area(c.ignore_patterns.join('\n'), 3);
  const errorPats = area((c.error_patterns || []).join('\n'), 2);
  const instructions = area(c.instructions, 6);
  const paused = h('input', { type: 'checkbox', checked: c.paused });
  const interval = num(c.interval_seconds, { min: 15, max: 60 });
  const startAt = h('select', {}, option('end', 'the end (skip what is there now)', c.start_at), option('beginning', 'the beginning (read it all)', c.start_at));
  const slot = num(c.model_slot ?? '', { min: 0, placeholder: 'the model default' });
  const perHour = num(c.escalation.max_per_hour, { min: 1 });
  const noiseMin = num(c.escalation.noise_min_lines_per_hour, { min: 0 });
  const maxLines = num(c.max_window_lines, { min: 1 });
  const maxChars = num(c.max_window_chars, { min: 200 });
  const agentChips = h('div', { class: 'hint' }, 'Known agents: ', data.agents.map(a => [h('a', { href: '#/', onclick: e => {
    e.preventDefault(); const have = mentions.value.split(',').map(s => s.trim()).filter(Boolean); if (!have.includes(a)) mentions.value = [...have, a].join(', ');
  } }, `@${a}`), ' ']));

  const fileRows = field('Where', location, 'A file, a glob (one log covering every matching file) or a folder. Rotated files are followed.');
  const journalRows = [field('Unit', unit), field('Journal', scope, 'system units need journal read access'),
    field('Machine', host, 'Read over ssh on another machine, or here.')].flat();
  const severalRows = field('Locations', many, 'One file, glob or journal unit (ending in .service) per line. Each line becomes its own log, with the settings below.');
  const fileBlock = h('div', { class: 'form-grid' }, fileRows);
  const journalBlock = h('div', { class: 'form-grid' }, journalRows);
  const showKind = () => { fileBlock.hidden = several || kind !== 'file'; journalBlock.hidden = several || kind !== 'journal'; };
  showKind();
  const refreshPreview = () => {
    const locs = lines(many.value);
    preview.replaceChildren(locs.length ? h('table', {}, h('thead', {}, h('tr', {}, h('th', {}, 'Location'), h('th', {}, 'Log id'))),
      h('tbody', {}, locs.map((loc, k) => h('tr', {}, h('td', {}, loc), h('td', {}, h('input', { type: 'text', value: idFrom(loc), 'data-k': k })))))) : '');
  };
  many.addEventListener('input', refreshPreview);

  const build = () => {
    const base = {
      ...c, app: app.value.trim(), paused: paused.checked, instructions: instructions.value,
      trigger_patterns: lines(triggers.value), ignore_patterns: lines(ignores.value), error_patterns: lines(errorPats.value),
      interval_seconds: Number(interval.value), start_at: startAt.value, model_slot: slot.value === '' ? null : Number(slot.value),
      max_window_lines: Number(maxLines.value), max_window_chars: Number(maxChars.value),
      escalation: { ...c.escalation, target: target.value.trim(), mentions: mentions.value.split(',').map(s => s.trim().replace(/^@/, '')).filter(Boolean),
        min_severity: severity.value, max_per_hour: Number(perHour.value), noise_min_lines_per_hour: Number(noiseMin.value) },
    };
    const one = (loc, idValue) => {
      const isJournal = several ? /\.service$/.test(loc) : kind === 'journal';
      const out = { ...base, id: idValue, location: isJournal ? '' : loc, journal: isJournal ? { unit: several ? loc : unit.value.trim(), scope: scope.value } : null, host: isJournal ? host.value : '' };
      if (!out.app) out.app = out.id;
      return out;
    };
    if (several) {
      const ids = [...preview.querySelectorAll('input')].map(i => i.value.trim());
      return lines(many.value).map((loc, k) => one(loc, ids[k]));
    }
    return [one(location.value.trim(), editing ? c.id : id.value.trim())];
  };
  const save = async () => {
    errors.textContent = '';
    try {
      const built = build();
      if (editing) await api(`/api/sources/${encodeURIComponent(c.id)}`, { source: built[0] }, 'PUT');
      else await api('/api/sources', { sources: built });
      logForm = null;
      toast(editing ? `${c.id} saved. The monitor restarts it with the new settings within a few seconds.` : `Added ${built.map(b => b.id).join(', ')}. The monitor starts reading within a few seconds.`);
      await render();
    } catch (e) { errors.textContent = e.message; }
  };
  return h('div', { class: 'card' },
    h('h2', { style: 'margin-top:4px' }, editing ? `Edit ${c.id}` : several ? 'Add several logs' : 'Add a log'),
    h('datalist', { id: 'apps' }, data.apps.map(a => h('option', { value: a }))),
    h('fieldset', {}, h('legend', {}, 'Where it is'),
      several ? h('div', { class: 'form-grid' }, severalRows, field('Machine', host, 'For journal units: read over ssh on another machine.'), field('Journal', scope)) :
        [h('div', { class: 'form-grid' }, field('Kind', kindSel)), fileBlock, journalBlock],
      several ? preview : null),
    h('fieldset', {}, h('legend', {}, 'Identity'), h('div', { class: 'form-grid' },
      several ? [] : field('Id', id, editing ? 'The id can\'t change: incidents, cursors and history are kept under it.' : 'Letters, digits, - and _. No colon.'),
      field('App', app, 'Logs with the same app share one daily report. Empty: the log\'s id.'))),
    h('fieldset', {}, h('legend', {}, 'Who hears about problems'), h('div', { class: 'form-grid' },
      field('Agents to ping', [mentions, agentChips], 'Comma-separated Relay usernames. Once the app has a contact in Relay, the contact is tagged instead, unless the model sees clearly which of these agents a problem belongs to. Until then these are tagged on its escalations and its app\'s daily report.'),
      field('Post to', target, 'A #channel, or an @agent for a direct message.'),
      field('Send from', severity, 'Findings below this stay as incidents in the UI and the reports, but are not posted.'))),
    h('fieldset', {}, h('legend', {}, 'What the model is told'), h('div', { class: 'form-grid' },
      field('Instructions', instructions, 'What this log is, what is normal, and what counts as a problem.'),
      field('Trigger patterns', triggers, 'Regexes, one per line. A matching line is judged at once instead of at the next interval.'),
      field('Ignore patterns', ignores, 'Regexes, one per line. Matching lines are counted in the reports but never sent to the model.'),
      field('Error patterns', errorPats, 'Regexes, one per line, for failure lines the reports should count as errors although they carry no ERROR, CRITICAL or Traceback (e.g. logged at INFO).'),
      field('Paused', paused, 'A paused log is kept but not read.'))),
    h('details', {}, h('summary', {}, 'Advanced'), h('div', { class: 'form-grid' },
      field('Interval (s)', interval, 'How long new lines collect before they are judged (15–60).'),
      field('Start at', startAt, 'Where to begin a file seen for the first time.'),
      field('Model slot', slot, 'llama.cpp slot to pin this log to. Empty: the model\'s default slot.'),
      field('Incidents per hour', perHour, 'New incidents posted per hour from this log; past this they wait.'),
      field('Noise needs lines/hour', noiseMin, 'Noise is only reported for a log that wrote at least this many lines in the last hour. 0 turns the check off.'),
      field('Window limit (lines)', maxLines, 'Backlog safety limit.'),
      field('Window limit (chars)', maxChars, 'Backlog safety limit.'))),
    errors,
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => void save() }, editing ? 'Save' : several ? 'Add these logs' : 'Add the log'),
      h('button', { onclick: () => { logForm = null; void render(); } }, 'Cancel')));
}

const TAGGED_AS = { responsible: ' (named by the model)', contact: ' (the app\'s contact in Relay)', configured: ' (the log\'s agents)' };

// ---------- settings ----------

const SETTING_SECTIONS = [
  ['model', 'Model', {
    provider: ['select', ['openai_compatible', 'openrouter']], base_url: ['text', 'Empty: the provider\'s default'], model: ['text'],
    api_key_env: ['text', 'Name of the environment variable (or .env.secrets entry) with the key; the key itself is never shown here'],
    temperature: ['number'], max_tokens: ['number'], timeout_seconds: ['number'], structured_output: ['bool'],
    default_slot: ['number', 'llama.cpp slot for logs that set none; empty = any'], context_tokens: ['number', 'Each log\'s conversation starts over before this size'],
    chunk_tokens: ['number', 'Most new-line tokens per turn'], extra_body: ['json', 'Extra request fields, as JSON'],
  }],
  ['notifier', 'Relay', {
    type: ['select', ['relay', 'log']], url: ['text'], token_env: ['text', 'Variable holding @logbot\'s token'],
    default_target: ['text', 'Where escalations go when a log sets no target'],
    allowed_senders: ['list', 'Relay sender ids allowed to resolve, mute or unmute. Empty: anyone (the current choice)'],
    relay_applications: ['json', 'App names that differ in Relay, for finding each app\'s contact: {"name here": "name in Relay"}. Contacts themselves are set in Relay\'s Settings'],
    attach_snapshots: ['bool', 'Attach the judged lines (secrets redacted) to each new incident'],
    attach_reports: ['bool', 'Attach the report file to each daily report post'],
  }],
  ['reports', 'Daily reports', {
    enabled: ['bool'], dir: ['text'], channel: ['text'], at: ['text', 'HH:MM, local time: when yesterday\'s reports are written'],
    noise_share: ['number', 'A pattern is likely noise at this share of a log\'s lines…'], noise_min_count: ['number', '…and at least this many lines a day'],
    repeat_min_count: ['number', 'Lines whose pattern came up this many times count as repetitive'],
    monitor_name: ['text'], monitor_leads: ['list', 'Who the monitor\'s own report tags'],
  }],
  ['ssh', 'Remote machines (ssh)', {
    connect_timeout: ['number'], keepalive_interval: ['number'], keepalive_count: ['number'], identity_file: ['text', 'Empty: ssh defaults'],
    poll_seconds: ['number', 'Least seconds between two reads of one remote journal'], poll_timeout_seconds: ['number'],
    backoff_start: ['number'], backoff_max: ['number'],
  }],
];

async function settingsPage() {
  const data = await api('/api/settings');
  const status = data.status;
  const restartBtn = h('button', { class: data.restart_needed.length ? 'primary' : '', onclick: () => {
    if (!confirm('Restart the monitor? It resumes every log from its saved position; the model conversations start over.')) return;
    void act('Monitor restarted.', () => api('/api/monitor/restart', {}));
  } }, 'Restart monitor');
  const section = ([key, title, fields]) => {
    const values = data.values[key];
    const inputs = {};
    const errors = h('div', { class: 'error-text' });
    const rows = Object.entries(fields).map(([name, [type, hint]]) => {
      const v = values[name];
      let input;
      if (type === 'bool') input = h('input', { type: 'checkbox', checked: !!v });
      else if (type === 'select') input = h('select', {}, hint.map(o => option(o, o, v)));
      else if (type === 'number') input = h('input', { type: 'number', step: 'any', value: v ?? '' });
      else if (type === 'list') input = h('input', { type: 'text', value: (v ?? []).join(', ') });
      else if (type === 'json') input = h('textarea', { rows: 3 }, JSON.stringify(v ?? {}, null, 2));
      else input = h('input', { type: 'text', value: v ?? '' });
      inputs[name] = [type, input];
      return [h('label', {}, name.replaceAll('_', ' ')), h('div', {}, input, type !== 'select' && hint ? h('div', { class: 'hint' }, hint) : null)];
    });
    const save = async () => {
      errors.textContent = '';
      const out = { ...values };
      try {
        for (const [name, [type, input]] of Object.entries(inputs)) {
          if (type === 'bool') out[name] = input.checked;
          else if (type === 'number') out[name] = input.value === '' ? null : Number(input.value);
          else if (type === 'list') out[name] = input.value.split(',').map(s => s.trim()).filter(Boolean);
          else if (type === 'json') out[name] = JSON.parse(input.value || '{}');
          else out[name] = input.value;
        }
        await api(`/api/settings/${key}`, { values: out }, 'PUT');
        toast(`${title} saved. It applies after a monitor restart.`);
        await render();
      } catch (e) { errors.textContent = e.message; }
    };
    return h('fieldset', {}, h('legend', {}, title), h('div', { class: 'form-grid' }, rows), errors,
      h('div', { class: 'row' }, h('button', { onclick: () => void save() }, `Save ${title.toLowerCase()}`), h('span', { class: 'restart-note' }, 'Applies after a monitor restart.')));
  };
  const scalar = (key, title, hint, live) => {
    const input = h('input', { type: 'number', step: 'any', value: data.values[key] });
    return h('div', { class: 'form-grid' }, h('label', {}, title), h('div', {}, h('div', { class: 'row', style: 'margin:0' }, input,
      h('button', { onclick: () => void act(`${title} saved.${live ? '' : ' It applies after a monitor restart.'}`, () => api(`/api/settings/${key}`, { values: { value: Number(input.value) } }, 'PUT')) }, 'Save'),
      live ? h('span', { class: 'muted' }, 'applies at once') : h('span', { class: 'restart-note' }, 'after a restart')), h('div', { class: 'hint' }, hint)));
  };
  const hosts = data.values.hosts;
  const hostRows = Object.entries(hosts).map(([name, hc]) => {
    const tgt = h('input', { type: 'text', value: hc.target, placeholder: name });
    const mins = h('input', { type: 'number', value: hc.unavailable_alert_minutes, min: 0 });
    return h('tr', {}, h('td', {}, name), h('td', {}, tgt), h('td', {}, mins), h('td', {}, h('button', { onclick: () => {
      const next = structuredClone(hosts); next[name] = { target: tgt.value.trim(), unavailable_alert_minutes: Number(mins.value) };
      void act(`${name} saved. It applies after a monitor restart.`, () => api('/api/settings/hosts', { values: next }, 'PUT'));
    } }, 'Save')));
  });
  const hb = status.heartbeat_age;
  return [
    h('h1', {}, 'Settings'),
    h('div', { class: 'card' }, h('h3', { style: 'margin-top:0' }, 'Monitor'),
      h('div', {}, `Service: ${status.service} · last heartbeat ${ago(hb)} · ${status.model_down_since ? `model down since ${when(status.model_down_since)}` : 'model up'} · queued windows ${Object.entries(status.pending).map(([k, v]) => `slot ${k}: ${v}`).join(', ') || '—'}`),
      status.started_at ? h('div', { class: 'muted' }, `Running since ${when(status.started_at)}.`) : null,
      data.restart_needed.length ? h('p', { class: 'restart-note' }, `Changed since the monitor started, and not applied until it restarts: ${data.restart_needed.join(', ')}.`) : null,
      h('div', { class: 'row' }, restartBtn, h('span', { class: 'muted' }, `Config: ${data.config_path}`))),
    h('div', { class: 'card' }, h('h3', { style: 'margin-top:0' }, 'Secrets'),
      h('p', { class: 'muted' }, 'Secrets live in .env.secrets next to the config and are never shown or edited here.'),
      data.secrets.map(s => h('div', {}, h('code', {}, s.name), ' ', s.set ? pill('set', 'good') : pill('not set', 'bad')))),
    h('fieldset', {}, h('legend', {}, 'General'),
      scalar('poll_seconds', 'poll seconds', 'How often each log is checked for new lines.', true),
      scalar('max_escalations_per_hour', 'max escalations per hour', 'Across all logs: a safety valve against a runaway log, not dedupe.', false)),
    SETTING_SECTIONS.map(section),
    h('fieldset', {}, h('legend', {}, 'Machines'),
      h('table', {}, h('thead', {}, h('tr', {}, h('th', {}, 'Name'), h('th', {}, 'ssh target'), h('th', {}, 'Alert after unreachable (min)'), h('th', {}))), h('tbody', {}, hostRows)),
      h('p', { class: 'hint' }, 'The watchdog posts once a machine has been unreachable this long (0 = never), and again when it is back. Applies after a monitor restart.')),
  ];
}
