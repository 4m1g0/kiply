// Rules view: every permanent assignment rule, with its matched time, a switch, edit, delete and add.
//
// Editing a rule's target or matchers is a "semantic" change: the daemon closes the old rule and starts a new
// one at the chosen day, so history that was already resolved does not silently change. Name, switch,
// priority, comment and activity are edited in place.

import { get, post, put, del, ApiError } from '../api.js';
import { createWpPicker, normalizeWp, wpTitle } from '../wp_picker.js';
import { clauseNodes, createClauseEditor, validateClauses, clausesEqual, describeClauses } from '../clauses.js';
import { looksNonEnglish } from '../assign_dialog.js';
import {
  el, clear, icon, field, uid, loading, emptyState, errorPanel, statusMark, badge, toast, openDialog, confirmDialog, announceChange, isolate,
  fmtDuration, fmtDay, todayStr, addDays, mondayOf, shortText,
} from '../ui.js';

const SORTS = {
  seconds: (a, b) => (b.stats?.seconds_30d || 0) - (a.stats?.seconds_30d || 0),
  name: (a, b) => (a.name || '').localeCompare(b.name || ''),
  updated: (a, b) => (b.updated_at || 0) - (a.updated_at || 0),
  target: (a, b) => targetText(a).localeCompare(targetText(b)),
};

export function targetText(rule) {
  if (rule.action === 'ignore') return 'Ignore';
  const wp = rule.wp;
  const name = wp ? `${wp.key || `#${wp.id}`} ${wp.subject || ''}`.trim() : '(no work package)';
  return rule.action === 'suggest' ? `Suggest ${name}` : name;
}

export function appliesText(rule) {
  const f = rule.applies_from;
  const u = rule.applies_until;
  const ub = rule.until_branch;
  if (ub && ub.branch && !ub.ended_at && !u) {
    // a "Link this branch" rule: the git scanner closes it when the branch is merged or deleted
    return `${f ? `from ${fmtDay(f, { year: true })} ` : ''}until ${ub.branch} is merged or deleted`;
  }
  const ended = ub && ub.branch && ub.end_reason ? ` (${ub.branch} was ${ub.end_reason})` : '';
  if (f && u) return `${fmtDay(f, { year: true })} to ${fmtDay(u, { year: true })}${ended}`;
  if (f) return `from ${fmtDay(f, { year: true })}`;
  if (u) return `until ${fmtDay(u, { year: true })}${ended}`;
  return 'all history';
}

/** The rules a health answer marks as needing attention (a `warn` problem on an enabled, unexpired rule). */
export function needsAttention(entry) {
  return !!entry && entry.status === 'attention';
}

/** What the daemon treats as a semantic change (it closes the old rule and opens a new one). */
export function isSemanticChange(original, next) {
  if (!original) return false;
  if (original.action !== next.action) return true;
  if ((original.wp?.id ?? null) !== (next.wp?.id ?? null)) return true;
  return !clausesEqual(original.clauses, next.clauses);
}

/** The rule a `#/rules?edit=<id>` link names: the id must be a plain whole number (anything else is ignored). */
export function ruleToEdit(list, params) {
  const raw = params && typeof params.edit === 'string' ? params.edit : '';
  if (!/^[0-9]{1,12}$/.test(raw)) return { id: null, rule: null };
  const id = Number(raw);
  return { id, rule: (list || []).find((r) => r.id === id) || null };
}

export function recreateBody(rule) {
  return {
    name: rule.name || '',
    enabled: rule.enabled !== false,
    action: rule.action,
    wp: rule.wp ? { id: rule.wp.id } : null,
    clauses: rule.clauses,
    priority: rule.priority || 0,
    activity_id: rule.activity_id ?? null,
    comment: rule.comment ?? null,
    applies_from: rule.applies_from ?? null,
    applies_until: rule.applies_until ?? null,
    until_branch: rule.until_branch ?? null,
    origin: rule.origin || 'manual',
  };
}

function genericCallWarning(clauses) {
  for (const c of clauses || []) {
    const m = c.meeting;
    const v = (typeof m === 'string' ? m : m && m.value) || '';
    if (['call', 'meeting', 'chat'].includes(v.trim().toLowerCase())) return 'This matches every generic "Call" meeting. Such meetings carry no information about the work; prefer a more specific title.';
  }
  return null;
}

// --------------------------------------------------------------------------- edit / add dialog

function openRuleDialog(rule, onSaved) {
  const isNew = !rule;
  const original = rule || null;
  const monday = mondayOf(todayStr());
  const form = {
    name: rule?.name || '',
    action: rule?.action || 'assign',
    wp: rule?.wp ? normalizeWp({ id: rule.wp.id, key: rule.wp.key, subject: rule.wp.subject, project: rule.wp.project_name ? { name: rule.wp.project_name } : null }) : null,
    activityId: rule?.activity_id ?? null,
    comment: rule?.comment || '',
    priority: rule?.priority || 0,
    enabled: rule ? rule.enabled !== false : true,
    from: isNew ? 'monday' : 'today',
    fromDate: isNew ? monday : todayStr(),
  };
  const errorBox = el('div', { role: 'alert' });
  const nameIn = el('input', { type: 'text', maxlength: 120, value: form.name, placeholder: 'e.g. Atlas backend work', oninput: (e) => { form.name = e.target.value; } });
  const editor = createClauseEditor(rule?.clauses || [], { onChange: () => refresh() });
  const callWarn = el('div', { role: 'status' });
  const picker = createWpPicker({ selected: form.wp, onSelect: (wp) => { form.wp = wp; form.activityId = null; loadActivities(); refresh(); } });
  const pickerBox = el('div', { class: 'stack-tight' }, el('h3', null, 'Work package'), picker.node);
  const actionName = uid('ra');
  const actionRadios = el('div', { class: 'row gap', role: 'radiogroup', 'aria-label': 'Action' },
    el('label', { class: 'check' }, el('input', { type: 'radio', name: actionName, checked: form.action === 'assign', onchange: () => { form.action = 'assign'; refresh(); } }), 'Assign to a work package'),
    el('label', { class: 'check' }, el('input', { type: 'radio', name: actionName, checked: form.action === 'suggest', onchange: () => { form.action = 'suggest'; refresh(); } }), 'Suggest only (never assigns)'),
    el('label', { class: 'check' }, el('input', { type: 'radio', name: actionName, checked: form.action === 'ignore', onchange: () => { form.action = 'ignore'; refresh(); } }), 'Ignore (not work)'));
  const suggestHint = el('p', { class: 'hint' }, 'The time it matches stays unassigned and is offered in the Assign view as a suggestion for this work package, accepted with one click.');
  const ub = rule?.until_branch || null;
  const branchNote = ub && ub.branch
    ? el('div', { class: 'notice' }, icon('info'), el('p', null, ub.ended_at
      ? `This rule ended when branch ${ub.branch} was ${ub.end_reason || 'closed'}.`
      : `This rule stops applying by itself when branch ${ub.branch} of ${ub.repo_path} is merged into the default branch or deleted.`))
    : null;
  const activitySel = el('select', { 'aria-label': 'Activity', onchange: (e) => { form.activityId = e.target.value ? Number(e.target.value) : null; } }, el('option', { value: '' }, 'Automatic (decided when pushing)'));
  const commentIn = el('input', { type: 'text', maxlength: 255, value: form.comment, placeholder: 'Leave empty to generate it', oninput: (e) => { form.comment = e.target.value; clear(commentWarn); if (looksNonEnglish(form.comment)) commentWarn.append(statusMark('warn', 'This does not look English. Text sent to OpenProject must be English.')); } });
  const commentWarn = el('p', { class: 'hint', role: 'status' });
  const priorityIn = el('input', { type: 'number', step: 1, min: -100, max: 100, value: form.priority, oninput: (e) => { form.priority = Number.parseInt(e.target.value || '0', 10) || 0; } });
  const enabledIn = el('input', { type: 'checkbox', checked: form.enabled, onchange: (e) => { form.enabled = e.target.checked; } });
  const impactBox = el('div', { class: 'impact', 'aria-live': 'polite' });
  const fromName = uid('rf');
  const dateIn = el('input', { type: 'date', 'aria-label': 'Apply from date', max: todayStr(), value: form.fromDate, onchange: (e) => { form.fromDate = e.target.value; } });
  const fromBox = el('fieldset', null, el('legend', null, isNew ? 'Apply this rule from' : 'Apply this change from'),
    el('div', { class: 'stack-tight' },
      isNew
        ? el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, checked: form.from === 'monday', onchange: () => { form.from = 'monday'; refresh(); } }), `Monday of this week (${fmtDay(monday)}), recommended`)
        : el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, checked: form.from === 'today', onchange: () => { form.from = 'today'; refresh(); } }), 'Today onwards (recommended): earlier time keeps its current assignment'),
      el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, checked: form.from === 'all', onchange: () => { form.from = 'all'; refresh(); } }), 'All history: change the rule in place (every unpushed day is re-resolved)'),
      el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, checked: form.from === 'date', onchange: () => { form.from = 'date'; refresh(); } }), 'From a date', dateIn)));
  const saveBtn = el('button', { type: 'submit', class: 'btn btn-primary' }, isNew ? 'Create rule' : 'Save changes');
  let impactSeq = 0;
  let impactTimer = null;

  const root = el('form', { class: 'stack', novalidate: true, onsubmit: (e) => { e.preventDefault(); save(); } },
    el('div', { class: 'form-grid' }, field('Name', nameIn, { hint: 'Optional, shown in the list.' }), field('Action', actionRadios)),
    suggestHint,
    branchNote,
    field('Matches', editor.node, { wide: true }),
    callWarn,
    pickerBox,
    el('details', { class: 'stack-tight', open: !!(form.activityId || form.comment) },
      el('summary', null, 'Activity and comment (optional)'),
      field('Activity', activitySel),
      field('Time entry comment', commentIn, { hint: 'English only. Replaces the generated comment when set.' }), commentWarn),
    el('details', null, el('summary', null, 'Advanced'),
      field('Priority', priorityIn, { hint: 'A higher priority wins over a more specific rule. Leave at 0 unless you know you need it.' }),
      el('label', { class: 'check' }, enabledIn, 'Rule is enabled')),
    fromBox,
    impactBox,
    errorBox,
    el('div', { class: 'dlg-actions' }, el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel'), saveBtn));

  async function loadActivities() {
    clear(activitySel);
    activitySel.append(el('option', { value: '' }, 'Automatic (decided when pushing)'));
    if (!form.wp) return;
    const id = form.wp.id;
    try {
      const r = await get('/api/op/activities', { wp_id: id });
      if (!form.wp || form.wp.id !== id) return;
      (r.activities || []).forEach((a) => activitySel.append(el('option', { value: String(a.id), selected: a.id === form.activityId }, a.name)));
    } catch {
      /* falls back to automatic */
    }
  }

  function current() {
    return {
      action: form.action,
      wp: form.action !== 'ignore' && form.wp ? { id: form.wp.id } : null,
      clauses: editor.get(),
    };
  }

  function semantic() {
    return !isNew && isSemanticChange(original, current());
  }

  function refresh() {
    pickerBox.hidden = form.action === 'ignore';
    suggestHint.hidden = form.action !== 'suggest';
    dateIn.disabled = form.from !== 'date';
    fromBox.hidden = !(isNew || semantic());
    clear(callWarn);
    const warn = genericCallWarning(editor.get());
    if (warn) callWarn.append(el('div', { class: 'notice notice-warn' }, icon('alert'), el('p', null, warn)));
    clearTimeout(impactTimer);
    impactTimer = setTimeout(runImpact, 400);
  }

  async function runImpact() {
    const seq = ++impactSeq;
    clear(impactBox);
    const c = current();
    if (validateClauses(c.clauses)) {
      impactBox.hidden = true;
      return;
    }
    impactBox.hidden = false;
    if (!isNew && !semantic() && original.stats) {
      impactBox.append(icon('info'), ` In the last 30 days this rule matched ${fmtDuration(original.stats.seconds_30d || 0)}.`);
      return;
    }
    impactBox.append(loading('Calculating impact…'));
    try {
      const from = form.from === 'all' ? addDays(todayStr(), -180) : form.from === 'date' ? form.fromDate : form.from === 'monday' ? monday : todayStr();
      const r = await post('/api/rules/preview', { clauses: c.clauses, action: c.action, wp: c.wp, applies_from: from, from, to: todayStr() });
      if (seq !== impactSeq) return;
      clear(impactBox);
      const total = Number(r.seconds || 0);
      const n = Number(r.unpushed_days || Object.keys(r.days || {}).length || 0);
      const verb = c.action === 'suggest' ? 'suggest' : c.action === 'ignore' ? 'ignore' : 'assign';
      impactBox.append(icon('info'), total ? ` This would ${verb} ${fmtDuration(total)} over ${n} unpushed day${n === 1 ? '' : 's'}.` : ' It does not match any recorded time in that period.');
    } catch {
      if (seq !== impactSeq) return;
      impactBox.hidden = true; // preview endpoint unavailable: no impact line, saving still works
    }
  }

  function fail(message) {
    clear(errorBox);
    errorBox.append(el('div', { class: 'notice notice-error' }, icon('x'), el('p', null, shortText(message))));
  }

  function fromDay() {
    if (form.from === 'all') return null;
    if (form.from === 'date') return form.fromDate || todayStr();
    return form.from === 'monday' ? monday : todayStr();
  }

  async function save() {
    clear(errorBox);
    editor.showError('');
    const c = current();
    const blank = editor.incomplete();
    if (blank) {
      editor.showError(blank.message);
      editor.focusCondition(blank.match, blank.condition);
      return;
    }
    const problem = validateClauses(c.clauses);
    if (problem) {
      editor.showError(problem); // next to the fields it is about, where the focus goes: no second copy at the bottom
      editor.focusCondition(0, 0);
      return;
    }
    if (c.action !== 'ignore' && !c.wp) return fail(c.action === 'suggest' ? 'Choose the work package to suggest.' : 'Choose a work package, or switch the action to Ignore.');
    if (form.comment.length > 255) return fail('The comment is limited to 255 characters.');
    saveBtn.disabled = true;
    try {
      const common = { name: form.name.trim(), enabled: form.enabled, priority: form.priority, activity_id: c.action === 'assign' ? form.activityId : null, comment: c.action === 'assign' ? (form.comment.trim() || null) : null };
      if (isNew) {
        await post('/api/rules', { ...common, action: c.action, wp: c.wp, clauses: c.clauses, applies_from: fromDay(), applies_until: null, origin: 'manual' });
      } else {
        const body = { ...common };
        if (semantic()) {
          body.action = c.action;
          body.wp = c.wp;
          body.clauses = c.clauses;
          body.from_day = fromDay();
        }
        await put(`/api/rules/${encodeURIComponent(original.id)}`, body);
      }
      announceChange();
      toast(isNew ? 'Rule created.' : 'Rule updated.', { kind: 'success' });
      saved = true;
      handle.close();
    } catch (exc) {
      saveBtn.disabled = false;
      fail(exc.message);
    }
  }

  let saved = false;
  const handle = openDialog(root, { title: isNew ? 'Add a rule' : `Edit rule${rule.name ? `: ${rule.name}` : ''}`, wide: true, onClose: () => { clearTimeout(impactTimer); if (saved) onSaved(); } });
  loadActivities();
  refresh();
}

// --------------------------------------------------------------------------- the view

let rules = [];
let container = null;
let tableBox = null;
let healthBox = null;
let filterSel = null;
let ui = { q: '', filter: 'all', sort: 'seconds', dir: 1 };
let changeListener = null;
let alive = false;
// Rule health (GET /api/rules/health) arrives after the list: the table never waits for it. `health.byId` is empty until then.
let health = { state: 'idle', byId: new Map(), summary: null, seq: 0 };

const FILTERS = [['all', 'All rules'], ['enabled', 'Enabled'], ['disabled', 'Disabled'], ['attention', 'Need attention'], ['suggest', 'Suggest-only rules'],
  ['ignore', 'Ignore rules'], ['warnings', 'With warnings']];

function visibleRules() {
  const q = ui.q.trim().toLowerCase();
  let list = rules.filter((r) => {
    if (ui.filter === 'enabled' && !r.enabled) return false;
    if (ui.filter === 'disabled' && r.enabled) return false;
    if (ui.filter === 'ignore' && r.action !== 'ignore') return false;
    if (ui.filter === 'suggest' && r.action !== 'suggest') return false;
    if (ui.filter === 'attention' && !needsAttention(health.byId.get(r.id))) return false;
    if (ui.filter === 'warnings' && !(r.warnings && r.warnings.length)) return false;
    if (!q) return true;
    return `${r.name} ${targetText(r)} ${describeClauses(r.clauses)}`.toLowerCase().includes(q);
  });
  const cmp = SORTS[ui.sort] || SORTS.seconds;
  list = [...list].sort((a, b) => cmp(a, b) * ui.dir);
  return list;
}

async function setEnabled(rule, enabled, box) {
  box.disabled = true;
  try {
    await put(`/api/rules/${encodeURIComponent(rule.id)}`, { enabled });
    rule.enabled = enabled;
    toast(`Rule ${enabled ? 'enabled' : 'disabled'}${rule.name ? `: ${isolate(rule.name)}` : ''}.`, { kind: 'success', timeoutMs: 2500 });
    announceChange();
  } catch (exc) {
    box.checked = !enabled;
    toast(exc.message, { kind: 'error' });
  } finally {
    box.disabled = false;
    renderTable();
  }
}

async function deleteRule(rule) {
  const ok = await confirmDialog({
    title: 'Delete this rule?',
    body: el('div', null, el('p', null, `"${isolate(rule.name || targetText(rule))}" will stop matching.`), el('p', { class: 'muted' }, 'Time it covered becomes unassigned again unless another rule or a manual assignment covers it. Time that was already pushed is not affected. You can undo this right after.')),
    confirmLabel: 'Delete rule',
    danger: true,
  });
  if (!ok) return;
  try {
    await del(`/api/rules/${encodeURIComponent(rule.id)}`);
    announceChange();
    toast(`Rule deleted${rule.name ? `: ${isolate(rule.name)}` : ''}.`, {
      kind: 'success',
      actionLabel: 'Undo',
      onAction: async () => {
        try {
          await post('/api/rules', recreateBody(rule));
          toast('Rule restored.', { kind: 'success' });
          announceChange();
        } catch (exc) {
          toast(`Could not restore the rule: ${exc.message}`, { kind: 'error' });
        }
      },
    });
  } catch (exc) {
    toast(exc.message, { kind: 'error' });
  }
}

/** `dir` 1 is each column's first order: biggest/newest first for time and update, A to Z for the text columns. */
export function sortDirection(key, dir) {
  const firstIsDescending = key === 'seconds' || key === 'updated';
  return (dir === 1) === firstIsDescending ? 'descending' : 'ascending';
}

function sortHeader(label, key, extraClass) {
  const active = ui.sort === key;
  const direction = sortDirection(key, ui.dir);
  return el('th', { scope: 'col', class: extraClass, 'aria-sort': active ? direction : 'none' },
    el('button', { type: 'button', onclick: () => { if (ui.sort === key) ui.dir *= -1; else { ui.sort = key; ui.dir = 1; } renderTable(); } }, label, active ? el('span', { 'aria-hidden': 'true' }, direction === 'descending' ? '↓' : '↑') : null));
}

function ruleRef(id) {
  const other = rules.find((x) => x.id === id);
  return other && other.name ? `"${isolate(other.name)}"` : `rule #${id}`;
}

/** What the health pass says about one rule: its problems, then the rules that match the same time. */
export function healthNodes(entry, refOf = ruleRef) {
  if (!entry) return [];
  const out = (entry.problems || []).map((p) => el('div', { class: 'small' }, statusMark(p.severity === 'warn' ? 'warn' : 'info', shortText(p.text, 200))));
  const overlaps = (entry.overlaps || []).slice(0, 3);
  if (overlaps.length) {
    out.push(el('div', { class: 'muted small' }, `Also matched by ${overlaps.map((o) => `${refOf(o.rule_id)} (${fmtDuration(o.seconds)}${o.wins_s ? `, this rule wins ${fmtDuration(o.wins_s)}` : ''})`).join(', ')}.`));
  }
  return out;
}

function renderHealth() {
  if (!healthBox) return;
  clear(healthBox);
  if (!rules.length) return;
  if (health.state === 'loading') {
    healthBox.append(el('p', { class: 'muted small', role: 'status' }, 'Checking rule health…'));
    return;
  }
  if (health.state !== 'ready' || !health.summary) {
    if (health.state === 'failed') healthBox.append(el('p', { class: 'muted small' }, 'Rule health is not available right now.'));
    return;
  }
  const n = Number(health.summary.attention || 0);
  const check = el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => loadHealth(true), title: 'Reads the status and project of every rule\'s work package from OpenProject' }, icon('refresh'), 'Check work packages with OpenProject');
  if (n) {
    const show = ui.filter === 'attention' ? null : el('button', { type: 'button', class: 'btn btn-small', onclick: () => { ui.filter = 'attention'; if (filterSel) filterSel.value = 'attention'; renderTable(); renderHealth(); } }, 'Show them');
    healthBox.append(el('div', { class: 'notice notice-warn', role: 'status' }, icon('alert'),
      el('div', { class: 'row gap' }, el('span', { class: 'strong' }, `${n} rule${n === 1 ? ' needs' : 's need'} attention`), el('span', { class: 'muted small' }, `(last ${health.days || 30} days)`), show, check)));
  } else {
    healthBox.append(el('div', { class: 'row gap', role: 'status' }, statusMark('ok', `No rule needs attention (last ${health.days || 30} days).`), check));
  }
}

async function loadHealth(refresh = false) {
  if (!alive || !rules.length) return;
  const seq = ++health.seq;
  health.state = 'loading';
  renderHealth();
  try {
    const r = await get('/api/rules/health', refresh ? { refresh: 1 } : undefined);
    if (!alive || seq !== health.seq) return;
    health = { state: 'ready', byId: new Map((r.rules || []).map((h) => [h.id, h])), summary: r.summary || null, days: r.days, seq };
  } catch (exc) {
    if (!alive || seq !== health.seq) return;
    health = { state: exc instanceof ApiError && exc.status === 401 ? 'idle' : 'failed', byId: new Map(), summary: null, seq };
  }
  renderHealth();
  renderTable();
}

function renderTable() {
  if (!tableBox) return;
  clear(tableBox);
  if (!rules.length) {
    tableBox.append(emptyState('No rules yet', 'Rules appear when you assign time with "Remember for the future" ticked, or when you add one here.', el('button', { type: 'button', class: 'btn btn-primary', onclick: () => openRuleDialog(null, load) }, icon('plus'), 'Add rule')));
    return;
  }
  const list = visibleRules();
  if (!list.length) {
    tableBox.append(emptyState('No rule matches this filter', 'Clear the search or change the filter above.'));
    return;
  }
  const head = el('tr', null, sortHeader('Name', 'name'), el('th', { scope: 'col' }, 'Matches'), sortHeader('Target', 'target'), sortHeader('Last 30 days', 'seconds', 'num'), el('th', { scope: 'col' }, 'Active'), el('th', { scope: 'col' }, 'Applies'), el('th', { scope: 'col' }, el('span', { class: 'sr-only' }, 'Actions')));
  const rows = list.map((r) => {
    const box = el('input', { type: 'checkbox', checked: r.enabled, 'aria-label': `Rule ${r.name || r.id} is active` });
    box.addEventListener('change', () => setEnabled(r, box.checked, box));
    const warnings = (r.warnings || []).map((w) => el('div', null, statusMark('warn', shortText(w, 200))));
    const h = health.byId.get(r.id);
    const lastDay = h ? h.last_matched_day : null;
    const last = lastDay ? `last matched ${fmtDay(lastDay)}` : r.stats && r.stats.last_matched_ts ? `last matched ${fmtDay(todayStr(new Date(r.stats.last_matched_ts * 1000)))}` : 'never matched';
    const originLabel = { suggestion: 'from a suggestion', branch: 'branch link' }[r.origin] || r.origin;
    return el('tr', { class: r.enabled ? '' : 'is-off' },
      el('td', { 'data-label': 'Name' }, el('div', { class: 'strong break' }, r.name || el('span', { class: 'muted' }, '(unnamed)')), r.origin && r.origin !== 'manual' ? badge(originLabel, 'neutral') : null,
        needsAttention(h) ? badge('Needs attention', 'warn') : null, warnings, healthNodes(h)),
      el('td', { 'data-label': 'Matches' }, clauseNodes(r.clauses)),
      el('td', { 'data-label': 'Target' }, r.action === 'ignore' ? badge('Ignore', 'neutral') : el('div', { class: 'break' }, r.action === 'suggest' ? badge('Suggest only', 'info') : null, r.action === 'suggest' ? ' ' : null, el('span', { class: 'strong' }, r.wp ? (r.wp.key || `#${r.wp.id}`) : '-'), ' ', r.wp ? r.wp.subject : ''), r.wp && r.wp.project_name ? el('div', { class: 'muted small' }, r.wp.project_name) : null),
      el('td', { class: 'num', 'data-label': 'Last 30 days' }, el('div', { class: 'strong' }, fmtDuration(r.stats?.seconds_30d || 0)), el('div', { class: 'muted small' }, last)),
      el('td', { class: 'cell-active', 'data-label': 'Active' }, box),
      el('td', { class: 'small nowrap', 'data-label': 'Applies' }, appliesText(r)),
      el('td', { class: 'actions' }, el('button', { type: 'button', class: 'btn btn-small', onclick: () => openRuleDialog(r, load), 'aria-label': `Edit rule ${r.name || r.id}` }, icon('edit'), 'Edit'), ' ',
        el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => deleteRule(r), 'aria-label': `Delete rule ${r.name || r.id}` }, icon('trash'), 'Delete')));
  });
  tableBox.append(el('div', { class: 'table-wrap' }, el('table', { class: 'table table-stack' }, el('thead', null, head), el('tbody', null, rows))),
    el('p', { class: 'muted small', style: { marginTop: '8px' } }, `${list.length} of ${rules.length} rule${rules.length === 1 ? '' : 's'}. When two rules match, the more specific one wins; a detail rule always beats its context rule.`));
}

async function load() {
  if (!alive) return;
  try {
    const r = await get('/api/rules');
    rules = r.rules || [];
    if (!alive) return;
    renderTable();
    loadHealth(); // lazily, after the list is on screen: the table does not wait for it
  } catch (exc) {
    if (!alive || (exc instanceof ApiError && exc.status === 401)) return;
    clear(tableBox);
    tableBox.append(errorPanel(exc, () => load()));
  }
}

/** `#/rules?edit=<id>` (the timeline's "Edit rule #id" link) opens that rule's editor once the list is loaded. */
function openLinkedRule(params) {
  const { id, rule } = ruleToEdit(rules, params);
  if (id === null || !alive) return;
  // Forget the parameter so a refresh or a later route does not open the dialog again.
  if (globalThis.history && typeof globalThis.history.replaceState === 'function' && globalThis.location) {
    globalThis.history.replaceState(null, '', `${globalThis.location.pathname}${globalThis.location.search}#/rules`);
  }
  if (rule) openRuleDialog(rule, load);
  else toast(`Rule #${id} no longer exists. It may have been replaced by an edit or deleted.`, { kind: 'error' });
}

export default {
  id: 'rules',
  title: 'Rules',
  async render(el0, params = {}) {
    container = el0;
    alive = true;
    ui = { q: '', filter: 'all', sort: 'seconds', dir: 1 };
    health = { state: 'idle', byId: new Map(), summary: null, seq: health.seq + 1 };
    tableBox = el('div', { 'aria-live': 'polite' }, loading('Loading rules…'));
    healthBox = el('div', { class: 'rule-health' });
    const search = el('input', { type: 'search', 'aria-label': 'Search rules', placeholder: 'Search name, target or match', oninput: (e) => { ui.q = e.target.value; renderTable(); } });
    const filter = el('select', { 'aria-label': 'Filter rules', onchange: (e) => { ui.filter = e.target.value; renderTable(); renderHealth(); } },
      FILTERS.map(([v, t]) => el('option', { value: v }, t)));
    filterSel = filter;
    container.append(
      el('div', { class: 'view-head' },
        el('div', null, el('h1', null, 'Rules'), el('p', { class: 'view-sub' }, 'Rules decide which work package a context belongs to. Changing one re-resolves your history; time that was already pushed never changes.')),
        el('div', { class: 'row gap' }, el('button', { type: 'button', class: 'btn', onclick: () => load() }, icon('refresh'), 'Refresh'), el('button', { type: 'button', class: 'btn btn-primary', onclick: () => openRuleDialog(null, load) }, icon('plus'), 'Add rule'))),
      healthBox,
      el('div', { class: 'toolbar' }, search, filter),
      tableBox,
    );
    changeListener = () => load();
    document.addEventListener('kiply:changed', changeListener);
    await load();
    openLinkedRule(params);
  },
  destroy() {
    alive = false;
    if (changeListener) document.removeEventListener('kiply:changed', changeListener);
    changeListener = null;
    tableBox = null;
    healthBox = null;
    filterSel = null;
    health = { state: 'idle', byId: new Map(), summary: null, seq: health.seq + 1 };
    container = null;
  },
};
