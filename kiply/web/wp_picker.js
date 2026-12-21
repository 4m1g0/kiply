// Work-package picker: tabs "My tasks", "Suggestions", "Search". Out-of-scope packages stay selectable
// (assigning is not a write) but are greyed and explained, because pushing them will be blocked.

import { get } from './api.js';
import { el, clear, icon, loading, statusMark, badge, uid, shortText } from './ui.js';

/** One shape for work packages coming from /api/op/* and from suggestion candidates. */
export function normalizeWp(raw) {
  if (!raw) return null;
  const id = raw.id ?? raw.wp_id;
  if (id === undefined || id === null) return null;
  return {
    id: Number(id),
    key: raw.key ?? raw.wp_key ?? null,
    subject: raw.subject ?? '',
    status: raw.status ?? null,
    status_closed: raw.status_closed === true,
    type: raw.type ?? null,
    project: raw.project ?? null,
    assignee: raw.assignee ?? null,
    due_date: raw.due_date ?? null,
    can_log_time: raw.can_log_time === undefined ? undefined : raw.can_log_time,
    in_scope: raw.in_scope === undefined ? undefined : raw.in_scope,
    score: typeof raw.score === 'number' ? raw.score : undefined,
    reasons: Array.isArray(raw.reasons) ? raw.reasons : undefined,
  };
}

export const wpTitle = (wp) => `${wp.key || `#${wp.id}`} ${wp.subject}`.trim();

/**
 * @param {{suggestions?: () => Promise<object[]>, onSelect?: (wp: object|null) => void, selected?: object|null, name?: string}} opts
 */
export function createWpPicker({ suggestions, onSelect, selected = null, name } = {}) {
  const group = name || uid('wp');
  let sel = normalizeWp(selected);
  let tab = 'mine';
  const cache = {};
  let searchTimer = null;
  let searchSeq = 0;

  const selectedLine = el('div', { class: 'row gap', 'aria-live': 'polite' });
  const searchInput = el('input', { type: 'search', placeholder: 'Search by subject, key (APEX-17) or id', 'aria-label': 'Search work packages', oninput: () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => runSearch(), 300);
  } });
  const panel = el('div', { role: 'tabpanel', class: 'stack-tight' });
  const tabsEl = el('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Where to find the work package' });
  const tabDefs = [
    ['mine', 'My tasks'],
    ['suggestions', 'Suggestions'],
    ['search', 'Search'],
  ];
  const tabBtns = {};
  for (const [id, label] of tabDefs) {
    const b = el('button', { type: 'button', role: 'tab', id: `${group}-tab-${id}`, 'aria-selected': 'false', tabindex: '-1', onclick: () => setTab(id) }, label);
    tabBtns[id] = b;
    tabsEl.append(b);
  }
  tabsEl.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    const ids = tabDefs.map((t) => t[0]);
    const i = ids.indexOf(tab);
    const next = ids[(i + (e.key === 'ArrowRight' ? 1 : ids.length - 1)) % ids.length];
    setTab(next);
    tabBtns[next].focus();
    e.preventDefault();
  });

  const node = el('div', { class: 'wp-picker' }, selectedLine, tabsEl, panel);

  function choose(wp) {
    sel = wp;
    renderSelected();
    if (onSelect) onSelect(sel);
    // keep radios in sync without a full re-render
    panel.querySelectorAll('input[type="radio"]').forEach((r) => {
      r.checked = !!sel && String(r.value) === String(sel.id);
    });
  }

  function renderSelected() {
    clear(selectedLine);
    if (!sel) {
      selectedLine.append(el('span', { class: 'muted' }, 'No work package selected yet.'));
      return;
    }
    selectedLine.append(el('span', { class: 'strong' }, 'Selected:'), el('span', { class: 'break' }, wpTitle(sel)));
    if (sel.in_scope === false) selectedLine.append(badge('Out of scope', 'warn'));
    if (sel.can_log_time === false) selectedLine.append(badge('Cannot log time', 'error'));
    selectedLine.append(el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => choose(null) }, 'Clear'));
  }

  function itemFor(wp) {
    const out = wp.in_scope === false;
    const nolog = wp.can_log_time === false;
    const input = el('input', { type: 'radio', name: group, value: String(wp.id), checked: !!sel && sel.id === wp.id, onchange: () => choose(wp) });
    const body = el('div', { class: 'grow' },
      el('div', null, el('span', { class: 'wp-key' }, wp.key || `#${wp.id}`), el('span', { class: 'break' }, wp.subject)),
      el('div', { class: 'wp-meta' },
        wp.status ? el('span', null, wp.status) : null,
        wp.type ? el('span', null, wp.type) : null,
        wp.project && wp.project.name ? el('span', null, wp.project.name) : null,
        wp.score !== undefined ? el('span', null, `${Math.round(wp.score * 100)}% match`) : null,
        wp.status_closed ? badge('Closed', 'warn') : null,
        out ? statusMark('warn', 'Out of scope: pushing is blocked') : null,
        nolog ? statusMark('error', 'No permission to log time') : null),
      wp.reasons && wp.reasons.length ? el('ul', { class: 'wp-reasons' }, wp.reasons.slice(0, 4).map((r) => el('li', null, shortText(r, 160)))) : null);
    return el('li', null, el('label', { class: ['wp-item', (out || nolog) && 'is-out'] }, input, body));
  }

  function renderList(items, emptyText) {
    const list = el('ul', { class: 'wp-list', role: 'radiogroup', 'aria-label': 'Work packages' });
    if (!items.length) return el('p', { class: 'muted' }, emptyText);
    items.forEach((wp) => list.append(itemFor(wp)));
    return list;
  }

  function failure(exc, retry) {
    return el('div', { class: 'notice notice-warn', role: 'alert' }, icon('alert'), el('div', null,
      el('p', { class: 'strong' }, exc.code === 'op_not_configured' ? 'OpenProject is not configured yet' : 'Could not reach OpenProject'),
      el('p', null, shortText(exc.message)),
      exc.code === 'op_not_configured' ? el('a', { href: '#/settings' }, 'Open Settings') : el('button', { type: 'button', class: 'btn btn-small', onclick: retry }, 'Try again')));
  }

  async function loadMine() {
    clear(panel);
    panel.append(loading('Loading your tasks…'));
    try {
      if (!cache.mine) {
        const r = await get('/api/op/work-packages', { scope: 'mine', limit: 25 });
        cache.mine = (r.work_packages || []).map(normalizeWp);
      }
      if (tab !== 'mine') return; // the user moved on while it loaded: this panel is not on screen any more
      clear(panel);
      panel.append(renderList(cache.mine, 'No tasks are assigned to you in the allowed projects.'));
    } catch (exc) {
      if (tab !== 'mine') return;
      clear(panel);
      panel.append(failure(exc, () => loadMine()));
    }
  }

  async function loadSuggestions() {
    clear(panel);
    if (!suggestions) {
      panel.append(el('p', { class: 'muted' }, 'No suggestions for this context.'));
      return;
    }
    panel.append(loading('Looking for suggestions…'));
    try {
      if (!cache.suggestions) cache.suggestions = ((await suggestions()) || []).map(normalizeWp).filter(Boolean);
      if (tab !== 'suggestions') return;
      clear(panel);
      panel.append(renderList(cache.suggestions, 'No suggestions for this context. Try My tasks or Search.'));
    } catch (exc) {
      if (tab !== 'suggestions') return;
      clear(panel);
      panel.append(failure(exc, () => loadSuggestions()));
    }
  }

  async function runSearch() {
    const q = searchInput.value.trim();
    const seq = ++searchSeq;
    const results = panel.querySelector('.search-results');
    if (!results) return;
    clear(results);
    if (q.length < 2) {
      results.append(el('p', { class: 'muted' }, 'Type at least two characters.'));
      return;
    }
    results.append(loading('Searching…'));
    try {
      const r = await get('/api/op/work-packages', { q, scope: 'all', limit: 25 });
      if (seq !== searchSeq) return;
      clear(results);
      results.append(renderList((r.work_packages || []).map(normalizeWp), 'Nothing found in the allowed projects. Check the spelling or the key.'));
    } catch (exc) {
      if (seq !== searchSeq) return;
      clear(results);
      results.append(failure(exc, () => runSearch()));
    }
  }

  function setTab(id) {
    tab = id;
    for (const [tid, btn] of Object.entries(tabBtns)) {
      btn.setAttribute('aria-selected', tid === id ? 'true' : 'false');
      btn.setAttribute('tabindex', tid === id ? '0' : '-1');
    }
    panel.setAttribute('aria-labelledby', `${group}-tab-${id}`);
    if (id === 'mine') loadMine();
    else if (id === 'suggestions') loadSuggestions();
    else {
      clear(panel);
      panel.append(searchInput, el('div', { class: 'search-results' }));
      runSearch();
      searchInput.focus();
    }
  }

  renderSelected();
  setTab(suggestions ? 'suggestions' : 'mine');
  return {
    node,
    getSelected: () => sel,
    setSelected: (wp) => choose(normalizeWp(wp)),
    currentTab: () => tab,
  };
}
