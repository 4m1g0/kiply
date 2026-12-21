// "Open windows" panel: what was open right now (or at the cursor of the Timeline), grouped by app, with a
// "Create rule" action per row and a multi-select that turns several rows into ONE multi-clause rule.
//
// Why a panel and not only a view: the question "what should this rule match?" is easiest to answer while
// looking at the Timeline, so the Timeline mounts this panel next to its lanes. It is also exported as a
// routable view (default export) for anyone who wants it on its own.
//
// Data: GET /api/open?ts= gives windows/tabs grouped by app, each item carrying the `clause` that selects
// it (the daemon builds clauses; this file never derives one from a label or ctx_key). The Day payload's
// `open_tabs` adds a read-only list of browser domains seen during the day.

import { get } from '../api.js';
import { clear, el, fmtClock, fmtClockSeconds, fmtDay, fmtDuration, icon, loading, mondayOf, openAssignDialog, state, todayStr } from '../ui.js';
import { appColor, appName, clauseKey, installChartStyles, installStyles, keepFocus, uniqueClauses } from '../charts.js';
import { describeClause } from '../clauses.js';

/** Injection point for tests (the views call collaborators through this object). */
export const deps = { get, openAssignDialog };

// ---------------------------------------------------------------------------------------------------
// Pure helpers
// ---------------------------------------------------------------------------------------------------

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

function itemList(group) {
  for (const k of ['items', 'windows', 'tabs', 'nodes', 'entries']) if (Array.isArray(group[k])) return group[k];
  return [];
}

/**
 * Normalise the GET /api/open response. The daemon groups items by app; this accepts the documented
 * `groups: [{app, label, items: [...]}]` and the near variants (`apps`, `windows`/`tabs` lists) so a small
 * naming difference degrades to "fewer details" rather than an empty panel. Items without a clause are kept
 * but not selectable (nothing to build a rule from).
 */
export function normalizeOpenSnapshot(resp) {
  const r = isObj(resp) ? resp : {};
  const rawGroups = Array.isArray(r.groups) ? r.groups : Array.isArray(r.apps) ? r.apps : [];
  const groups = [];
  const usedIds = new Set();
  let seq = 0;
  for (const g of rawGroups) {
    if (!isObj(g)) continue;
    const app = String(g.app || 'other');
    const items = [];
    for (const it of itemList(g)) {
      if (!isObj(it)) continue;
      seq += 1;
      const clause = isObj(it.clause) && Object.keys(it.clause).length ? it.clause : null;
      const label = String(it.label || it.title || it.name || it.domain || (clause ? describeClause(clause) : 'Window'));
      const count = Number.isFinite(it.count) ? it.count : Number.isFinite(it.tabs) ? it.tabs : null;
      // The daemon may number items per group (1, 2, ... in every app), so the id is made unique across groups.
      let id = `${app}|${it.id ?? it.window_id ?? `#${seq}`}`;
      if (usedIds.has(id)) id = `${id}#${seq}`;
      usedIds.add(id);
      items.push({
        id,
        kind: String(it.kind || it.type || 'window'),
        label,
        sub: it.sub ? String(it.sub) : it.detail ? String(it.detail) : '',
        clause,
        count,
        audible: !!it.audible,
        focused: !!(it.focused || it.active),
        selectable: !!clause,
      });
    }
    if (items.length) groups.push({ app, label: String(g.label || appName(app)), items });
  }
  return { ts: Number.isFinite(r.ts) ? r.ts : null, groups };
}

/** Browser domains seen during the day, merged across instances/windows, most-used first. */
export function mergeDayTabs(openTabs) {
  const by = new Map();
  for (const win of Array.isArray(openTabs) ? openTabs : []) {
    for (const d of Array.isArray(win && win.domains) ? win.domains : []) {
      if (!d || !d.domain) continue;
      const cur = by.get(d.domain) || { domain: d.domain, count: 0, focused_s: 0, audible: false };
      cur.count += Number(d.count) || 0;
      cur.focused_s += Number(d.focused_s) || 0;
      cur.audible = cur.audible || !!d.audible;
      by.set(d.domain, cur);
    }
  }
  return [...by.values()].sort((a, b) => b.focused_s - a.focused_s || b.count - a.count || a.domain.localeCompare(b.domain));
}

/** Clauses of the selected item ids, duplicates removed (several rows may share one clause). */
export function selectedClauses(snapshot, selectedIds) {
  const picked = [];
  for (const g of snapshot.groups) for (const it of g.items) if (it.clause && selectedIds.has(it.id)) picked.push(it);
  return { items: picked, clauses: uniqueClauses(picked.map((i) => i.clause)) };
}

/** Descriptors for openAssignDialog: one per item, de-duplicated by clause, all ticked. */
export function clauseDescriptors(items) {
  const seen = new Set();
  const out = [];
  for (const it of items) {
    const key = clauseKey(it.clause); // JSON.stringify with a key list would blank every {op, value} and merge distinct url clauses
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ clause: it.clause, label: it.label, seconds: null, checked: true });
  }
  return out;
}

// ---------------------------------------------------------------------------------------------------
// Styles
// ---------------------------------------------------------------------------------------------------

const CSS = `
.ow-groups{display:flex;flex-direction:column;gap:12px}
.ow-group h4{display:flex;align-items:center;gap:8px;margin:0 0 4px;font-size:13px;font-weight:600}
.ow-group h4 .ow-count{font-weight:400;color:var(--ch-ink2)}
.ow-sw{width:10px;height:10px;border-radius:3px;flex:none}
.ow-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column}
.ow-row{display:flex;align-items:center;gap:8px;padding:4px 6px;border-radius:6px;min-width:0}
.ow-row:hover{background:var(--ch-hover)}
.ow-row label{display:flex;align-items:center;gap:8px;flex:1 1 55%;min-width:0;cursor:pointer}
@media (max-width:520px){.ow-row{flex-wrap:wrap}.ow-row .btn{margin-left:auto}}
.ow-label{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ow-row .badge{flex:none}
.ow-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px;padding-top:10px;border-top:1px solid var(--hair)}
.ow-day-tabs{margin-top:10px}
.ow-day-tabs summary{cursor:pointer;color:var(--ch-ink2)}
.ow-domains{list-style:none;margin:6px 0 0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:2px 16px}
.ow-domains li{display:flex;justify-content:space-between;align-items:center;gap:8px;min-width:0}
.ow-domains li > span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ow-domains .ow-domain-end{display:inline-flex;align-items:center;gap:6px;flex:none}
`;

// ---------------------------------------------------------------------------------------------------
// Panel
// ---------------------------------------------------------------------------------------------------

/**
 * Mount the panel into `container`. Returns {setCursor(ts|null), setDayTabs(openTabs, day), refresh(), destroy()}.
 * `onChange` is called after a rule was created so the host can reload. `onNeverRecord(domain)` (optional) puts a "Never record"
 * button on every browser site of the day's list; the host owns what it does (the Timeline writes tracking.ignore_domains).
 */
export function mountOpenWindows(container, { onChange, onNeverRecord } = {}) {
  installChartStyles();
  installStyles('open_windows', CSS);

  let cursor = null;
  let mode = 'now'; // now | cursor
  let snapshot = { ts: null, groups: [] };
  let dayTabs = [];
  let dayLabel = 'today';
  let lastSig = null; // what the list on screen was built from, so a refresh that changes nothing leaves it (and the focus) alone
  let selected = new Set();
  let seq = 0;
  let destroyed = false;
  let error = null;
  let loaded = false;

  const body = el('div', { class: 'ow-groups', 'aria-live': 'polite' });
  const bar = el('div', { class: 'ow-bar', hidden: true });
  const dayBox = el('details', { class: 'ow-day-tabs', hidden: true });
  const status = el('p', { class: 'muted small' });
  const nowBtn = el('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': 'true', onclick: () => setMode('now') }, 'Now');
  const curBtn = el('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': 'false', disabled: true, onclick: () => setMode('cursor') }, 'At cursor');
  const refreshBtn = el('button', { type: 'button', class: 'btn btn-small', onclick: () => refresh() }, icon('refresh'), 'Refresh');
  const card = el(
    'section',
    { class: 'card ow-panel', 'aria-label': 'Open windows' },
    el('div', { class: 'card-head' }, el('h3', null, 'Open windows'), el('div', { class: 'row gap' }, el('div', { class: 'seg', role: 'group', 'aria-label': 'Moment to show' }, nowBtn, curBtn), refreshBtn)),
    status,
    body,
    bar,
    dayBox,
  );
  container.appendChild(card);

  function setMode(next) {
    if (next === 'cursor' && cursor === null) return;
    mode = next;
    selected = new Set();
    refresh();
  }

  function syncButtons() {
    nowBtn.setAttribute('aria-pressed', mode === 'now' ? 'true' : 'false');
    curBtn.setAttribute('aria-pressed', mode === 'cursor' ? 'true' : 'false');
    curBtn.textContent = cursor === null ? 'At cursor' : `At ${fmtClock(cursor)}`;
    if (cursor === null) curBtn.setAttribute('disabled', '');
    else curBtn.removeAttribute('disabled');
  }

  async function create(items) {
    const descriptors = clauseDescriptors(items);
    if (!descriptors.length) return;
    const label = items.length === 1 ? items[0].label : `${descriptors.length} open windows`;
    const scope = { from: mondayOf(state.day), to: state.day };
    const res = await deps.openAssignDialog({ clauses: descriptors, ranges: null, label, seconds: 0, defaults: { persist: true }, scope });
    if (res && res.changed) {
      selected = new Set();
      render();
      if (onChange) onChange();
    }
  }

  function renderBar() {
    clear(bar);
    const { items } = selectedClauses(snapshot, selected);
    bar.hidden = items.length === 0;
    if (!items.length) return;
    bar.appendChild(el('span', { class: 'strong' }, `${items.length} selected`));
    bar.appendChild(el('button', { type: 'button', class: 'btn btn-small btn-primary', onclick: () => create(items) }, items.length === 1 ? 'Create rule' : `Create one rule from ${items.length}`));
    bar.appendChild(el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => { selected = new Set(); render(); } }, 'Clear'));
    bar.appendChild(el('span', { class: 'muted small' }, 'Several rows become one rule with an "or" between them.'));
  }

  function renderDayTabs() {
    clear(dayBox);
    dayBox.hidden = dayTabs.length === 0;
    if (!dayTabs.length) return;
    dayBox.appendChild(el('summary', null, `Browser sites seen ${dayLabel} (${dayTabs.length})`));
    dayBox.appendChild(
      el(
        'ul',
        { class: 'ow-domains' },
        dayTabs.slice(0, 40).map((d) =>
          el(
            'li',
            null,
            el('span', { title: d.domain }, d.domain),
            el(
              'span',
              { class: 'ow-domain-end' },
              el('span', { class: 'muted nowrap' }, `${d.count} tab${d.count === 1 ? '' : 's'}${d.focused_s ? ` · ${fmtDuration(d.focused_s)}` : ''}${d.audible ? ' · audio' : ''}`),
              typeof onNeverRecord === 'function'
                ? el('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Never record ${d.domain}`, title: 'Stop recording what you do on this site', onclick: () => onNeverRecord(d.domain) }, 'Never record')
                : null,
            ),
          ),
        ),
      ),
    );
  }

  function renderStatus() {
    clear(status);
    if (loaded && !error) {
      const when = mode === 'cursor' ? `at ${fmtClock(cursor)}` : snapshot.ts ? `now (${fmtClockSeconds(snapshot.ts)})` : 'now';
      status.appendChild(document.createTextNode(`Windows and browser tabs open ${when}. Tick rows to build one rule from several of them.`));
    }
  }

  function render() {
    keepFocus([body, bar, dayBox], draw);
  }

  function draw() {
    syncButtons();
    clear(body);
    if (error) {
      body.appendChild(el('p', { class: 'muted', role: 'alert' }, `Could not load the open windows: ${error}`));
    } else if (!loaded) {
      body.appendChild(loading('Loading open windows…'));
    } else if (!snapshot.groups.length) {
      body.appendChild(el('p', { class: 'muted' }, mode === 'cursor' ? 'No window information was recorded around that time.' : 'No open windows are known right now.'));
    }
    renderStatus();
    for (const g of snapshot.groups) {
      const sw = el('span', { class: 'ow-sw', 'aria-hidden': 'true' });
      sw.style.background = appColor(g.app);
      const list = el(
        'ul',
        { class: 'ow-list', 'aria-label': `${g.label} windows` },
        g.items.map((it) => {
          const id = `ow-${it.id}`.replace(/[^A-Za-z0-9_-]/g, '_');
          const box = el('input', {
            type: 'checkbox',
            id,
            checked: selected.has(it.id),
            disabled: !it.selectable,
            'aria-label': `Select ${it.label}`,
            onchange: (e) => {
              if (e.target.checked) selected.add(it.id);
              else selected.delete(it.id);
              renderBar();
            },
          });
          return el(
            'li',
            { class: 'ow-row' },
            el('label', { for: id, title: it.label }, box, el('span', { class: 'ow-label' }, it.label, it.sub ? el('span', { class: 'muted' }, ` · ${it.sub}`) : null)),
            it.count && it.count > 1 ? el('span', { class: 'badge' }, `${it.count} tabs`) : null,
            it.focused ? el('span', { class: 'badge badge-info' }, 'in front') : null,
            it.audible ? el('span', { class: 'badge' }, 'audio') : null,
            it.selectable ? el('button', { type: 'button', class: 'btn btn-small', 'aria-label': `Create rule for ${it.label}`, onclick: () => create([it]) }, 'Create rule') : null,
          );
        }),
      );
      body.appendChild(el('div', { class: 'ow-group' }, el('h4', null, sw, g.label, el('span', { class: 'ow-count' }, `(${g.items.length})`)), list));
    }
    renderBar();
    renderDayTabs();
  }

  async function refresh() {
    if (destroyed) return;
    const mine = ++seq;
    if (mode === 'cursor' && cursor === null) mode = 'now';
    syncButtons();
    const hadError = !!error;
    let sig = null;
    try {
      const resp = await deps.get('/api/open', mode === 'cursor' ? { ts: Math.round(cursor) } : undefined);
      if (destroyed || mine !== seq) return;
      snapshot = normalizeOpenSnapshot(resp);
      error = null;
      // keep only selections that still exist (the list changes while the user works)
      const ids = new Set(snapshot.groups.flatMap((g) => g.items.map((i) => i.id)));
      selected = new Set([...selected].filter((id) => ids.has(id)));
      sig = JSON.stringify([mode, mode === 'cursor' ? cursor : null, [...selected].sort(), snapshot.groups]);
    } catch (exc) {
      if (destroyed || mine !== seq) return;
      error = exc && exc.message ? String(exc.message).slice(0, 200) : 'unknown error';
    }
    const unchanged = sig !== null && sig === lastSig && loaded && !hadError;
    lastSig = sig;
    loaded = true;
    if (unchanged) renderStatus();
    else render();
  }

  render();

  return {
    node: card,
    /** The Timeline cursor (ts) or null. Switching to "At cursor" is the user's choice; "Now" stays default. */
    setCursor(ts) {
      cursor = Number.isFinite(ts) ? ts : null;
      syncButtons();
      if (mode === 'cursor') refresh();
    },
    /** `day` (YYYY-MM-DD) is the day the sites were seen on; without it the label says "today". */
    setDayTabs(openTabs, day) {
      dayTabs = mergeDayTabs(openTabs);
      dayLabel = day && day !== todayStr() ? `on ${fmtDay(day)}` : 'today';
      keepFocus([dayBox], renderDayTabs);
    },
    refresh,
    destroy() {
      destroyed = true;
      seq += 1;
      if (card.parentNode) card.parentNode.removeChild(card);
    },
  };
}

// Routable view wrapper (optional: the shell does not list it by default).
let panel = null;
export default {
  id: 'open_windows',
  title: 'Open windows',
  async render(container) {
    this.destroy();
    container.appendChild(el('div', { class: 'view-head' }, el('div', null, el('h1', { tabindex: '-1' }, 'Open windows'))));
    panel = mountOpenWindows(container, {});
    await panel.refresh();
  },
  destroy() {
    if (panel) panel.destroy();
    panel = null;
  },
};
