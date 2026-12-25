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
          `${d.kind === 'escalation' ? 'Sent' : 'Follow-up'} to ${d.target ?? 'default target'}: `,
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

// ---------- logs and settings (built next) ----------

async function logsPage() {
  return [h('h1', {}, 'Logs'), h('p', { class: 'muted' }, 'Coming next: every tracked log, with add, edit and archive.')];
}

async function settingsPage() {
  return [h('h1', {}, 'Settings'), h('p', { class: 'muted' }, 'Coming next.')];
}
