// Settings view. Every section is its own form with its own Save, so a half-edited section never blocks
// another one. The daemon validates everything again; the checks here only save a round trip.
//
// Safety rules (weekend logging, daily cap above 8.5 h, the project scope) always go through a confirmation
// dialog and are sent with confirm_safety_change, exactly as the daemon requires.

import { get, post, put, downloadFile, ApiError } from '../api.js';
import {
  el, clear, icon, field, uid, loading, errorPanel, statusMark, badge, toast, openDialog, confirmDialog, copyText, copyButton, link,
  onStatus, announceChange, fmtDuration, fmtAgo, fmtClock, fmtDay, todayStr, addDays, shortText, safeHttpUrl, forgetWeekStart,
} from '../ui.js';

const SAFE_MAX_HOURS = 8.5;

// Mirror of config.DEFAULTS for the lists the UI shows "with their defaults". tests/test_web_static.py fails
// when this drifts from the Python side.
export const DEFAULT_LISTS = {
  'tracking.ignore_apps': ['bitwarden', 'keepassxc', '1password', 'seahorse'],
  'tracking.ignore_domains': ['accounts.google.com', 'bitwarden.com'],
  'tracking.redact_title_globs': [],
  'tracking.no_title_apps': ['outlook'],
  'tracking.no_title_domains': ['outlook.office.com', 'outlook.office365.com', 'outlook.live.com', 'mail.google.com'],
  'tracking.local_hostnames': [],
  'git.roots': ['~/projects'],
  'tracking.pwa_apps': { ompifgpmddkgmclendfeacglnodjjndh: 'teams', faolnafnngnfdaknnbpnkhgohbobgegn: 'outlook' },
};

// --------------------------------------------------------------------------- pure helpers (unit tested)

export function getPath(obj, dotted) {
  let cur = obj;
  for (const part of dotted.split('.')) {
    if (cur && typeof cur === 'object' && part in cur) cur = cur[part];
    else return undefined;
  }
  return cur;
}

export function setPath(obj, dotted, value) {
  const parts = dotted.split('.');
  let cur = obj;
  for (const part of parts.slice(0, -1)) {
    if (!cur[part] || typeof cur[part] !== 'object') cur[part] = {};
    cur = cur[part];
  }
  cur[parts[parts.length - 1]] = value;
  return obj;
}

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

/** Lines describing the safety rules a patch weakens (empty = no confirmation needed). */
export function safetyChanges(patch, current) {
  const lines = [];
  if (getPath(patch, 'push.allow_weekends') === true && !getPath(current, 'push.allow_weekends')) {
    lines.push('Allow time entries on weekends. By default only working days are ever logged.');
  }
  const cap = getPath(patch, 'push.max_hours_per_day');
  const curCap = getPath(current, 'push.max_hours_per_day');
  if (typeof cap === 'number' && cap > SAFE_MAX_HOURS && cap > (curCap ?? SAFE_MAX_HOURS)) {
    lines.push(`Raise the daily cap to ${cap} h. The company rule is ${SAFE_MAX_HOURS} h per day.`);
  }
  const scope = getPath(patch, 'openproject.allowed_project_ids');
  if (Array.isArray(scope) && !same([...scope].sort((a, b) => a - b), [...(getPath(current, 'openproject.allowed_project_ids') || [])].sort((a, b) => a - b))) {
    lines.push(`Change the projects that may receive time entries to: ${scope.join(', ')} (and everything below them).`);
  }
  if (getPath(patch, 'screenshots.enabled') === true && !getPath(current, 'screenshots.enabled')) {
    lines.push('Take screenshots of the window in front now and then. They show whatever that window shows and are kept on this computer only (never pushed, exported or shown to Claude). Private time and the apps and sites you exclude are never captured.');
  }
  if (getPath(patch, 'mcp.enabled') === true && !getPath(current, 'mcp.enabled')) {
    lines.push('Let Claude read your tracked activity (app, project and site names with their times) and your OpenProject work packages. What it reads goes to Anthropic through your own Claude account. Claude can only propose: you accept or reject every proposal.');
  }
  return lines;
}

const GLOB_RUN = /[^*?[\]]{3,}/g;

/** Strings worth scrubbing from stored data after a redaction or ignore list grew. */
export function scrubCandidates(before, patch) {
  const out = [];
  const add = (label, value) => {
    const v = String(value).trim();
    if (v.length >= 3 && !out.some((o) => o.match.toLowerCase() === v.toLowerCase())) out.push({ label, match: v });
  };
  for (const key of ['tracking.ignore_apps', 'tracking.ignore_domains', 'tracking.no_title_apps', 'tracking.no_title_domains']) {
    const after = getPath(patch, key);
    if (!Array.isArray(after)) continue;
    const had = new Set((getPath(before, key) || []).map((s) => String(s).toLowerCase()));
    after.filter((v) => !had.has(String(v).toLowerCase())).forEach((v) => add(key.split('.')[1], v));
  }
  const globs = getPath(patch, 'tracking.redact_title_globs');
  if (Array.isArray(globs)) {
    const had = new Set((getPath(before, 'tracking.redact_title_globs') || []).map((s) => String(s).toLowerCase()));
    for (const g of globs.filter((v) => !had.has(String(v).toLowerCase()))) {
      const runs = String(g).match(GLOB_RUN) || [];
      const longest = runs.sort((a, b) => b.length - a.length)[0];
      if (longest) add('redact_title_globs', longest);
    }
  }
  return out;
}

/** The daemon's purge/scrub answers are a counts object; accept the plausible spellings. */
export function extractCounts(resp) {
  if (!resp || typeof resp !== 'object') return {};
  const holder = ['counts', 'deleted', 'tables', 'removed'].map((k) => resp[k]).find((v) => v && typeof v === 'object');
  const source = holder || resp;
  const out = {};
  for (const [k, v] of Object.entries(source)) {
    if (typeof v === 'number' && Number.isFinite(v) && !['unpushed_assigned_s', 'server_ts'].includes(k)) out[k] = v;
  }
  return out;
}

export function parseIntList(text) {
  const parts = String(text || '').split(/[\s,;]+/).filter(Boolean);
  const nums = parts.map((p) => (/^\d+$/.test(p) ? Number(p) : NaN));
  return nums.some(Number.isNaN) ? null : nums;
}

// --------------------------------------------------------------------------- form framework

function createForm({ getSettings, save }) {
  const fields = [];
  const status = el('span', { class: 'grow', role: 'status' });
  const saveBtn = el('button', { type: 'submit', class: 'btn btn-primary', disabled: true }, 'Save changes');
  const revertBtn = el('button', { type: 'button', class: 'btn', disabled: true, onclick: () => { fields.forEach((f) => f.reset()); refresh(); } }, 'Revert');
  const actions = el('div', { class: 'form-actions' }, saveBtn, revertBtn, status);
  let busy = false;

  function refresh() {
    const dirty = fields.filter((f) => f.isDirty());
    saveBtn.disabled = busy || dirty.length === 0;
    revertBtn.disabled = busy || dirty.length === 0;
    clear(status);
    if (dirty.length) status.append(el('span', { class: 'dirty-note' }, `${dirty.length} unsaved change${dirty.length === 1 ? '' : 's'}`));
  }
  function add(f) {
    f.onChange = refresh;
    fields.push(f);
    f.baseline();
    return f.node;
  }
  function buildPatch() {
    const patch = {};
    for (const f of fields.filter((x) => x.isDirty())) setPath(patch, f.path, f.get());
    return patch;
  }
  async function submit(e) {
    e.preventDefault();
    if (busy) return;
    for (const f of fields.filter((x) => x.isDirty())) {
      const problem = f.error();
      f.setInvalid(problem);
      if (problem) {
        clear(status);
        status.append(statusMark('error', problem));
        return;
      }
    }
    busy = true;
    refresh();
    saveBtn.textContent = 'Saving…';
    try {
      const ok = await save(buildPatch(), getSettings());
      if (ok) fields.forEach((f) => f.baseline());
    } finally {
      busy = false;
      saveBtn.textContent = 'Save changes';
      refresh();
    }
  }
  return { fields, add, actions, refresh, submit, rebase: (s) => { fields.forEach((f) => { f.set(getPath(s, f.path)); f.baseline(); }); refresh(); } };
}

function makeField(path, label, control, { getValue, setValue, hint, wide, validate }) {
  let base;
  const f = {
    path,
    node: field(label, control, { hint, wide }),
    get: getValue,
    set: setValue,
    onChange: () => {},
    baseline() { base = JSON.stringify(getValue()); },
    reset() { setValue(JSON.parse(base === undefined ? 'null' : base)); },
    isDirty() { return JSON.stringify(getValue()) !== base; },
    error: () => (validate ? validate(getValue()) : null),
    setInvalid(msg) {
      const first = Array.isArray(control) ? control[0] : control;
      if (first && first.setAttribute) {
        if (msg) first.setAttribute('aria-invalid', 'true');
        else first.removeAttribute('aria-invalid');
      }
    },
  };
  return f;
}

function boolField(path, label, current, { hint } = {}) {
  const box = el('input', { type: 'checkbox', checked: !!getPath(current, path) });
  const f = makeField(path, '', box, { getValue: () => box.checked, setValue: (v) => { box.checked = !!v; }, hint });
  box.addEventListener('change', () => f.onChange());
  f.node = el('div', { class: 'field' }, el('label', { class: 'check' }, box, el('span', { class: 'check-label' }, label, hint ? el('small', null, hint) : null)));
  return f;
}

function numberField(path, label, current, { scale = 1, unit, min = 0, max, step, integer = false, hint, nullable = false } = {}) {
  const raw = getPath(current, path);
  const input = el('input', { type: 'number', inputmode: 'decimal', min, max, step: step || (integer ? 1 : 'any'), value: raw === undefined || raw === null ? '' : raw / scale });
  const control = unit ? [input, el('span', { class: 'muted' }, unit)] : input;
  const f = makeField(path, label, control, {
    getValue: () => (input.value === '' ? null : Number(input.value) * scale),
    setValue: (v) => { input.value = v === null || v === undefined ? '' : String(v / scale); },
    hint,
    validate: (v) => {
      if (v === null && nullable) return null;
      if (v === null || !Number.isFinite(v)) return `${label}: enter a number.`;
      if (v < min * scale) return `${label}: must be at least ${min}${unit ? ` ${unit}` : ''}.`;
      if (max !== undefined && v > max * scale) return `${label}: must be at most ${max}${unit ? ` ${unit}` : ''}.`;
      if (integer && !Number.isInteger(v)) return `${label}: use a whole number.`;
      return null;
    },
  });
  input.addEventListener('input', () => f.onChange());
  return f;
}

function textField(path, label, current, { hint, placeholder, type = 'text', nullable = false } = {}) {
  const input = el('input', { type, value: getPath(current, path) ?? '', placeholder, spellcheck: 'false', autocomplete: 'off' });
  const f = makeField(path, label, input, {
    getValue: () => (nullable && input.value.trim() === '' ? null : input.value.trim()),
    setValue: (v) => { input.value = v ?? ''; },
    hint,
  });
  input.addEventListener('input', () => f.onChange());
  return f;
}

function timeField(path, label, current, { hint, fallback = '' } = {}) {
  const input = el('input', { type: 'time', step: 60, value: getPath(current, path) ?? fallback });
  const f = makeField(path, label, input, {
    getValue: () => input.value,
    setValue: (v) => { input.value = v ?? fallback; },
    hint,
    validate: (v) => (/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(v || '') ? null : `${label}: enter a time as HH:MM (24-hour clock).`),
  });
  input.addEventListener('input', () => f.onChange());
  return f;
}

function selectField(path, label, current, options, { hint } = {}) {
  const sel = el('select', null, options.map(([v, t]) => el('option', { value: v, selected: v === getPath(current, path) }, t)));
  const f = makeField(path, label, sel, { getValue: () => sel.value, setValue: (v) => { sel.value = v; }, hint });
  sel.addEventListener('change', () => f.onChange());
  return f;
}

function intListField(path, label, current, { hint } = {}) {
  const input = el('input', { type: 'text', inputmode: 'numeric', value: (getPath(current, path) || []).join(', '), placeholder: 'e.g. 100, 200, 300' });
  const f = makeField(path, label, input, {
    getValue: () => parseIntList(input.value) ?? [Number.NaN],
    setValue: (v) => { input.value = (v || []).join(', '); },
    hint,
    validate: (v) => (!v.length || v.some(Number.isNaN) ? `${label}: enter project ids separated by commas.` : null),
  });
  input.addEventListener('input', () => f.onChange());
  return f;
}

/** Tag-style editor for a list of strings that also shows the shipped defaults and can restore them. */
function listField(path, label, current, { hint, placeholder, defaults = [] } = {}) {
  let values = [...(getPath(current, path) || [])];
  const itemsEl = el('div', { class: 'list-items', role: 'list', 'aria-label': label });
  const input = el('input', { type: 'text', placeholder: placeholder || 'Add a value and press Enter', 'aria-label': `Add to ${label}`, spellcheck: 'false' });
  const f = makeField(path, label, el('div', { class: 'list-editor' }), { getValue: () => values, setValue: (v) => { values = [...(v || [])]; draw(); }, hint, wide: true });
  const defaultsRow = el('div', { class: 'hint' });
  function draw() {
    clear(itemsEl);
    if (!values.length) itemsEl.append(el('span', { class: 'muted' }, 'Nothing listed.'));
    values.forEach((v, i) => {
      const isDefault = defaults.some((d) => d.toLowerCase() === v.toLowerCase());
      itemsEl.append(el('span', { class: ['tag', isDefault && 'tag-default'], role: 'listitem', title: isDefault ? 'Shipped default' : 'Added by you' },
        el('span', { class: 'break' }, v), el('button', { type: 'button', class: 'icon-btn', 'aria-label': `Remove ${v}`, onclick: () => { values.splice(i, 1); draw(); f.onChange(); } }, icon('x'))));
    });
    clear(defaultsRow);
    if (defaults.length) {
      const missing = defaults.filter((d) => !values.some((v) => v.toLowerCase() === d.toLowerCase()));
      defaultsRow.append(`Shipped defaults (dashed): ${defaults.join(', ')}. `);
      if (missing.length) defaultsRow.append(el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => { values.push(...missing); draw(); f.onChange(); } }, `Restore ${missing.length} removed default${missing.length === 1 ? '' : 's'}`));
    } else {
      defaultsRow.append('There are no shipped defaults for this list.');
    }
  }
  function addValue() {
    const v = input.value.trim();
    if (!v) return;
    if (!values.some((x) => x.toLowerCase() === v.toLowerCase())) values.push(v);
    input.value = '';
    draw();
    f.onChange();
  }
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      addValue();
    }
  });
  const editor = f.node.querySelector('.list-editor');
  editor.append(itemsEl, el('div', { class: 'list-add' }, input, el('button', { type: 'button', class: 'btn', onclick: addValue }, 'Add')), defaultsRow);
  draw();
  return f;
}

/** key -> value editor (Chrome PWA ids, activity per project). */
function mapField(path, label, current, { hint, keyLabel, valueLabel, numeric = false, defaults = null } = {}) {
  let rows = Object.entries(getPath(current, path) || {}).map(([k, v]) => ({ k, v: String(v) }));
  const body = el('div', { class: 'stack-tight' });
  const f = makeField(path, label, el('div', { class: 'list-editor' }), {
    getValue: () => Object.fromEntries(rows.filter((r) => r.k.trim() && r.v.trim() !== '').map((r) => [r.k.trim(), numeric ? Number(r.v) : r.v.trim()])),
    setValue: (v) => { rows = Object.entries(v || {}).map(([k, val]) => ({ k, v: String(val) })); draw(); },
    hint,
    wide: true,
    validate: (v) => (numeric && Object.values(v).some((n) => !Number.isInteger(n)) ? `${label}: values must be whole numbers.` : null),
  });
  function draw() {
    clear(body);
    rows.forEach((r, i) => {
      body.append(el('div', { class: 'row gap' },
        el('input', { type: 'text', 'aria-label': keyLabel, placeholder: keyLabel, value: r.k, oninput: (e) => { r.k = e.target.value; f.onChange(); }, class: 'grow' }),
        el('input', { type: 'text', 'aria-label': valueLabel, placeholder: valueLabel, value: r.v, inputmode: numeric ? 'numeric' : 'text', oninput: (e) => { r.v = e.target.value; f.onChange(); }, class: 'grow' }),
        el('button', { type: 'button', class: 'icon-btn', 'aria-label': `Remove row ${i + 1}`, onclick: () => { rows.splice(i, 1); draw(); f.onChange(); } }, icon('x'))));
    });
    body.append(el('div', { class: 'row gap' },
      el('button', { type: 'button', class: 'btn btn-small', onclick: () => { rows.push({ k: '', v: '' }); draw(); f.onChange(); } }, icon('plus'), 'Add row'),
      defaults ? el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => { rows = Object.entries(defaults).map(([k, v]) => ({ k, v: String(v) })); draw(); f.onChange(); } }, 'Restore shipped defaults') : null));
  }
  f.node.querySelector('.list-editor').append(body);
  draw();
  return f;
}

function sectionCard(id, title, intro, ...children) {
  return el('section', { class: 'card', id: `sec-${id}`, 'aria-labelledby': `sec-${id}-h` },
    el('div', { class: 'card-head' }, el('div', null, el('h2', { id: `sec-${id}-h` }, title), intro ? el('p', { class: 'muted', style: { margin: '4px 0 0' } }, intro) : null)), children);
}

// --------------------------------------------------------------------------- state shared by the sections

let settings = null;
let alive = false;
let root = null;
let unsubStatus = null;
let latestStatus = null;
const liveUpdaters = [];

async function fetchSettings() {
  const r = await get('/api/settings');
  return r.settings && typeof r.settings === 'object' ? r.settings : r;
}

function restartNotice() {
  toast('Saved. Restart the daemon to apply this: systemctl --user restart kiply', { kind: 'info', timeoutMs: 12000 });
}

let lastSaveError = null; // the refusal of the last save, for a form that can show it at the field it names

async function saveSettings(patch) {
  lastSaveError = null;
  if (!Object.keys(patch).length) return true;
  let body = patch;
  const lines = safetyChanges(patch, settings);
  if (lines.length) {
    const ok = await confirmDialog({
      title: 'Change a safety setting?',
      body: el('div', { class: 'stack' },
        el('p', null, 'These changes loosen a protection:'),
        el('ul', null, lines.map((l) => el('li', null, l))),
        el('p', { class: 'muted' }, 'You can change them back at any time. The daemon will still check every push against the rules that remain.')),
      confirmLabel: 'Yes, change it',
      danger: true,
    });
    if (!ok) return false;
    body = { ...patch, confirm_safety_change: true };
  }
  try {
    const before = settings;
    const r = await put('/api/settings', body);
    forgetWeekStart(); // ui.week_starts_monday may have changed: the views read it again
    settings = await fetchSettings();
    toast('Settings saved.', { kind: 'success', timeoutMs: 2500 });
    if (r && r.restart_required) restartNotice();
    announceChange();
    const candidates = scrubCandidates(before, patch);
    if (candidates.length) await offerScrub(candidates);
    return true;
  } catch (exc) {
    lastSaveError = exc;
    toast(exc instanceof ApiError ? exc.message : 'Could not save the settings.', { kind: 'error' });
    return false;
  }
}

async function offerScrub(candidates) {
  const checks = candidates.map((c) => ({ c, id: uid('scrub'), box: null }));
  checks.forEach((x) => { x.box = el('input', { type: 'checkbox', id: x.id, checked: true }); });
  const content = el('div', { class: 'stack' },
    el('p', null, 'The new list applies to everything recorded from now on. Do you also want to remove data that was already stored and matches?'),
    el('ul', { class: 'ctx-list' }, checks.map((x) => el('li', { class: 'ctx-item' }, x.box, el('label', { for: x.id, class: 'grow' }, 'Titles and URLs containing "', el('bdi', null, x.c.match), '"'), el('span', { class: 'muted small' }, x.c.label.replace(/_/g, ' '))))),
    el('p', { class: 'muted small' }, 'This deletes the matching titles and URLs from segments, windows, tabs and meetings, and the screenshots, proposals from Claude and undo records that contain them. It cannot be undone. Time totals stay; only the text is removed.'));
  let go = false;
  const keep = el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Keep stored data');
  const remove = el('button', { type: 'button', class: 'btn btn-danger', onclick: () => { go = true; handle.close(); } }, 'Remove matching data');
  content.append(el('div', { class: 'dlg-actions' }, keep, remove));
  let handle = null;
  await new Promise((resolve) => {
    handle = openDialog(content, { title: 'Also remove data that is already stored?', onClose: resolve });
    keep.focus();
  });
  if (!go) return;
  const picked = checks.filter((x) => x.box.checked).map((x) => x.c.match);
  let removed = 0;
  for (const match of picked) {
    try {
      const r = await post('/api/maintenance/scrub', { match, confirm: true });
      removed += Object.values(extractCounts(r)).reduce((a, b) => a + b, 0);
    } catch (exc) {
      toast(`Could not remove "${match}": ${exc.message}`, { kind: 'error' });
    }
  }
  toast(`Removed ${removed} stored row${removed === 1 ? '' : 's'} matching your new rules.`, { kind: 'success' });
}

function newForm() {
  return createForm({ getSettings: () => settings, save: saveSettings });
}

function formEl(form, ...children) {
  return el('form', { class: 'stack', novalidate: true, onsubmit: (e) => form.submit(e) }, ...children, form.actions);
}

// --------------------------------------------------------------------------- OpenProject

const TEST_HINTS = {
  auth: 'OpenProject rejected the key. Create a new one under My account → Access tokens.',
  network: 'The server could not be reached. Check the URL and your connection.',
  untrusted_host: 'This host is not trusted. Trust it in a terminal with kiply config trust-host <host>; the key is only ever sent to trusted hosts.',
};

const KEY_SOURCE_TEXT = { secrets: 'A key is stored in Kiply’s private secrets file.', file: 'The key is read from a file configured in config.json.', env: 'The key comes from the KIPLY_OP_API_KEY environment variable.' };

function openProjectSection() {
  const cur = () => settings.openproject || {}; // always the saved state: it changes when this form is saved
  const op = cur();
  // the key field is write-only: once a save went through, nothing of the key may stay in the page
  const form = createForm({ getSettings: () => settings, save: async (patch, current) => {
    const ok = await saveSettings(patch, current);
    if (ok) {
      keyInput.value = '';
      showKeyState();
    }
    return ok;
  } });
  const urlField = textField('openproject.base_url', 'OpenProject URL', settings, { type: 'url', placeholder: 'https://openproject.acme.example', hint: 'https only. Trust the host first, in a terminal: kiply config trust-host <host>.' });
  const keyInput = el('input', { type: 'password', autocomplete: 'off', spellcheck: 'false', placeholder: op.api_key_set ? 'A key is stored. Paste a new one to replace it.' : 'Paste your API key', 'aria-label': 'OpenProject API key' });
  const keyF = makeField('openproject.api_key', 'API key', keyInput, {
    getValue: () => keyInput.value.trim(),
    setValue: (v) => { keyInput.value = v || ''; },
    hint: 'Write-only: the key is never shown again and is only sent to the OpenProject URL above.',
  });
  keyF.baseline = () => { keyF.base = ''; };
  keyF.isDirty = () => keyInput.value.trim() !== '';
  keyF.reset = () => { keyInput.value = ''; };
  keyInput.addEventListener('input', () => keyF.onChange());
  const result = el('div', { role: 'status', class: 'stack-tight' });
  const keyState = el('p', { class: 'hint' });
  const showKeyState = () => {
    const now = cur();
    keyInput.setAttribute('placeholder', now.api_key_set ? 'A key is stored. Paste a new one to replace it.' : 'Paste your API key');
    clear(keyState);
    keyState.append(now.api_key_set ? statusMark('ok', KEY_SOURCE_TEXT[now.api_key_source] || 'A key is configured.') : statusMark('todo', 'No API key yet.'));
    clearBtn.hidden = now.api_key_source !== 'secrets';
  };
  const showResult = (ok, text, hint) => {
    clear(result);
    result.append(statusMark(ok ? 'ok' : 'error', shortText(text)));
    if (hint) result.append(el('p', { class: 'hint' }, hint));
  };
  const testBtn = el('button', { type: 'button', class: 'btn', onclick: async () => {
    const key = keyInput.value.trim();
    const typedUrl = urlInput().value.trim();
    const body = {};
    if (key) {
      body.api_key = key;
      if (typedUrl && typedUrl !== cur().base_url) body.base_url = typedUrl;
    } else if (typedUrl && typedUrl !== cur().base_url) {
      showResult(false, 'To test a different URL, paste the API key for that server as well.');
      return;
    }
    testBtn.disabled = true;
    try {
      const r = await post('/api/op/test', body);
      if (r && r.ok) showResult(true, `Connected as ${r.user?.name || 'unknown user'}${r.user?.login ? ` (${r.user.login})` : ''}.`);
      else showResult(false, (r && r.message) || 'The connection test failed.', TEST_HINTS[r && r.code]);
    } catch (exc) {
      showResult(false, exc.message, exc.code === 'op_not_configured' ? 'Save the URL and a key first, or paste a key and test again.' : null);
    } finally {
      testBtn.disabled = false;
    }
  } }, 'Test connection');
  const clearBtn = el('button', { type: 'button', class: 'btn btn-quiet', hidden: op.api_key_source !== 'secrets', onclick: async () => {
    const ok = await confirmDialog({ title: 'Remove the stored API key?', body: 'Kiply will no longer be able to read OpenProject or push time until you add a key again.', confirmLabel: 'Remove key', danger: true });
    if (!ok) return;
    if (await saveSettings({ openproject: { api_key: '' } })) rebuild();
  } }, 'Remove stored key');
  const urlInput = () => urlField.node.querySelector('input');
  const urlFieldNode = form.add(urlField);
  const originWarn = el('p', { class: 'hint' });
  showKeyState();
  urlInput().addEventListener('input', () => {
    clear(originWarn);
    try {
      if (cur().base_url && new URL(urlInput().value).origin !== new URL(cur().base_url).origin) originWarn.append(statusMark('warn', 'A different server: the stored key is removed on save unless you paste a key for the new server.'));
    } catch { /* invalid while typing */ }
  });
  const scopeF = intListField('openproject.allowed_project_ids', 'Allowed projects (scope)', settings, { hint: 'Ids of the root projects you work in; everything below them is included. Required: time can only be pushed to work packages inside this scope. Changing it asks for confirmation.' });
  const actF = numberField('openproject.default_activity_id', 'Default activity id', settings, { integer: true, nullable: true, min: 1, hint: 'Used when neither a rule nor the project says otherwise. Empty means "ask me in the Push preview".' });
  const actPick = activityLookup(actF);
  const byProject = mapField('openproject.activity_by_project', 'Activity per project', settings, { keyLabel: 'Project id', valueLabel: 'Activity id', numeric: true, hint: 'Overrides the default for one project.' });
  const timeoutF = numberField('openproject.request_timeout_s', 'Request timeout', settings, { unit: 'seconds', min: 1, max: 30, integer: true, hint: 'Per call to OpenProject (at most 30).' });
  return sectionCard('openproject', 'OpenProject', 'Where time entries go. Kiply only ever writes after you press Send on a previewed plan.',
    formEl(form, urlFieldNode, originWarn, form.add(keyF), keyState, el('div', { class: 'row gap' }, testBtn, clearBtn), result,
      el('hr', { class: 'sep' }), form.add(scopeF), form.add(actF), actPick, form.add(byProject),
      el('details', null, el('summary', null, 'Advanced'), form.add(timeoutF))));
}

/**
 * The activities OpenProject offers, listed without asking for a work package: pick one to fill the numeric field. The list loads
 * when the section opens (and again on demand, e.g. after the URL and key were saved). The same ids work in "Activity per project".
 */
function activityLookup(targetField) {
  const sel = el('select', { 'aria-label': 'Activities in OpenProject', disabled: true, onchange: () => {
    const input = targetField.node.querySelector('input');
    if (sel.value && input) { input.value = sel.value; targetField.onChange(); }
  } }, el('option', { value: '' }, 'Loading activities…'));
  const msg = el('span', { class: 'hint', role: 'status' });
  async function load() {
    clear(sel);
    clear(msg);
    sel.disabled = true;
    sel.append(el('option', { value: '' }, 'Loading activities…'));
    try {
      const r = await get('/api/op/activities');
      const list = r.activities || [];
      clear(sel);
      if (!list.length) {
        sel.append(el('option', { value: '' }, 'No activities found'));
        msg.append(statusMark('warn', 'OpenProject lists no time activity that is enabled in a project.'));
        return;
      }
      sel.append(el('option', { value: '' }, 'Pick an activity…'), ...list.map((a) => el('option', { value: String(a.id) }, `${a.name} (id ${a.id})`)));
      sel.disabled = false;
      msg.append('Picking one fills the id above. The same ids work in "Activity per project".');
    } catch (exc) {
      clear(sel);
      sel.append(el('option', { value: '' }, 'Could not load activities'));
      msg.append(statusMark(exc && exc.code && String(exc.code).startsWith('op_') ? 'warn' : 'error', shortText(exc.message, 160)));
    }
  }
  const reload = el('button', { type: 'button', class: 'btn btn-small', onclick: load }, icon('refresh'), 'Reload');
  load();
  return el('div', { class: 'field' }, el('span', { class: 'field-label' }, 'Pick from OpenProject'), el('div', { class: 'field-control' }, sel, reload), msg);
}

// --------------------------------------------------------------------------- Tracking

// --------------------------------------------------------------------------- tracking schedule (tracking.schedule)
//
// When samples are recorded at all. The daemon owns the gate (outside the hours a sample is dropped exactly like one during a
// pause) and validates the object again on save; this editor only builds it and explains it in plain words.

export const SCHEDULE_DAYS = [['mon', 'Mon'], ['tue', 'Tue'], ['wed', 'Wed'], ['thu', 'Thu'], ['fri', 'Fri'], ['sat', 'Sat'], ['sun', 'Sun']];
export const SCHEDULE_DEFAULT = { enabled: false, days: ['mon', 'tue', 'wed', 'thu', 'fri'], start: '08:00', end: '19:00' }; // config.DEFAULTS
const HHMM = /^([01][0-9]|2[0-3]):[0-5][0-9]$/;

/** One sentence that says what the schedule does, shown (and updated) under the controls. */
export function scheduleSummary(value) {
  const v = { ...SCHEDULE_DEFAULT, ...(value || {}) };
  if (!v.enabled) return 'Off: Kiply records whenever the collectors report and you have not paused it.';
  const days = SCHEDULE_DAYS.filter(([d]) => (v.days || []).includes(d)).map(([, name]) => name);
  if (!days.length) return 'Choose at least one day.';
  const list = days.length === 7 ? 'every day' : days.join(', ');
  if (v.start === v.end) return `Records ${list} for 24 hours from ${v.start}, nothing at other times.`;
  const overnight = v.end < v.start ? ', ending the next morning' : '';
  return `Records ${list} from ${v.start} to ${v.end}${overnight}. Nothing is recorded outside those hours.`;
}

/** What the daemon would refuse, said before the round trip (null when fine). */
export function scheduleProblem(value) {
  const v = value || {};
  if (!HHMM.test(v.start || '') || !HHMM.test(v.end || '')) return 'Tracking schedule: enter both times as HH:MM (24-hour clock).';
  if (v.enabled && !(v.days || []).length) return 'Tracking schedule: choose at least one day, or turn the schedule off.';
  return null;
}

const SCHEDULE_HINT = 'Off by default. When it is on, nothing is recorded outside these hours, exactly as during a pause: no windows, '
  + 'sites, meetings or screenshots, and the header says "Outside schedule". The days are the days the hours start on. When '
  + '"Until" is earlier than "From" the hours run past midnight (22:00 until 06:00 on Mon is Monday night until Tuesday 06:00); '
  + 'the same time in both means 24 hours. The times follow your computer\'s clock, also on the days the clock changes. Resume does '
  + 'not start recording outside the hours: change or turn off the schedule here.';

function scheduleField(path, current) {
  const start = el('input', { type: 'time', step: 60, 'aria-label': 'Record from' });
  const end = el('input', { type: 'time', step: 60, 'aria-label': 'Record until' });
  const enabled = el('input', { type: 'checkbox' });
  const days = SCHEDULE_DAYS.map(([d, name]) => [d, el('input', { type: 'checkbox', 'aria-label': name })]);
  const summary = el('p', { class: 'hint', role: 'status' });
  const getValue = () => ({ enabled: enabled.checked, days: days.filter(([, box]) => box.checked).map(([d]) => d), start: start.value, end: end.value });
  const draw = () => { summary.textContent = scheduleSummary(getValue()); };
  const setValue = (value) => {
    const v = { ...SCHEDULE_DEFAULT, ...(value || {}) };
    enabled.checked = v.enabled === true;
    days.forEach(([d, box]) => { box.checked = (v.days || []).includes(d); });
    start.value = v.start;
    end.value = v.end;
    draw();
  };
  setValue(getPath(current, path));
  const f = makeField(path, 'Tracking schedule', enabled, { getValue, setValue, validate: scheduleProblem });
  const changed = () => { draw(); f.onChange(); };
  enabled.addEventListener('change', changed);
  days.forEach(([, box]) => box.addEventListener('change', changed));
  start.addEventListener('input', changed);
  end.addEventListener('input', changed);
  f.node = el('fieldset', { class: 'stack-tight' }, el('legend', null, 'Tracking schedule'),
    el('label', { class: 'check' }, enabled, el('span', { class: 'check-label' }, 'Only record during set hours', el('small', null, SCHEDULE_HINT))),
    el('div', { class: 'row gap', role: 'group', 'aria-label': 'Days' }, days.map(([d, box]) => el('label', { class: 'check' }, box, el('span', { class: 'check-label' }, SCHEDULE_DAYS.find(([x]) => x === d)[1])))),
    el('div', { class: 'form-grid' }, field('From', start), field('Until', end)),
    summary);
  return f;
}

function trackingSection() {
  const form = newForm();
  const D = DEFAULT_LISTS;
  return sectionCard('tracking', 'Tracking and privacy', 'What is recorded, what is never stored, and for how long. Ignored apps and sites are recorded as "Private": time counts, nothing else is kept.',
    formEl(form,
      form.add(scheduleField('tracking.schedule', settings)),
      el('div', { class: 'form-grid' },
        form.add(numberField('tracking.idle_threshold_s', 'Idle after', settings, { scale: 60, unit: 'minutes', min: 1, integer: true, hint: 'No keyboard or mouse for this long counts as idle (never billable).' })),
        form.add(numberField('tracking.retention_days', 'Keep detailed data', settings, { unit: 'days', min: 1, integer: true, hint: 'Older rows are purged daily. Pushed entries stay in the ledger.' })),
        form.add(numberField('tracking.inventory_retention_days', 'Keep window and tab inventory', settings, { unit: 'days', min: 1, integer: true }))),
      form.add(listField('tracking.ignore_apps', 'Ignored apps', settings, { defaults: D['tracking.ignore_apps'], hint: 'Part of the window class or app id (e.g. keepassxc). Recorded as Private.', placeholder: 'App name, then Enter' })),
      form.add(listField('tracking.ignore_domains', 'Ignored sites', settings, { defaults: D['tracking.ignore_domains'], hint: 'Domain suffixes: bitwarden.com also covers vault.bitwarden.com.', placeholder: 'example.com' })),
      form.add(listField('tracking.redact_title_globs', 'Redact titles matching', settings, { defaults: D['tracking.redact_title_globs'], hint: 'Patterns with * and ? (no regular expressions). A window whose title matches becomes Private.', placeholder: '*payroll*' })),
      form.add(listField('tracking.no_title_apps', 'Never store titles of apps', settings, { defaults: D['tracking.no_title_apps'], hint: 'Only the app is recorded, never what is in the title. The mail you have open has its own switch under Options.' })),
      form.add(listField('tracking.no_title_domains', 'Never store page titles on sites', settings, { defaults: D['tracking.no_title_domains'], hint: 'Only the domain is recorded, never the path or the page title.' })),
      el('fieldset', null, el('legend', null, 'Options'),
        form.add(boolField('tracking.mail_details', 'Record the subject and recipients of the mail I have open', settings, { hint: 'Every mail client: Outlook and Gmail on the web (the subject, and the recipients read by the Chrome extension; never the body) and Thunderbird, Evolution and Geary (the subject, from the window title). Shown as "Subject (To: name@example.com)". Off: only the section (Mail, Calendar…) is recorded and the extension stops sending it. Messages already recorded stay until they are purged or scrubbed.' })),
        form.add(boolField('tracking.store_unmatched_browser_titles', 'Store titles of Chrome windows the extension cannot match', settings, { hint: 'Off by default: such windows are recorded as "Chrome (unmatched)" without a title.' })),
        form.add(boolField('tracking.track_open_windows', 'Keep an inventory of open windows', settings)),
        form.add(boolField('tracking.track_tabs', 'Keep an inventory of browser tabs (domain only unless active)', settings))),
      el('details', null, el('summary', null, 'Advanced'),
        form.add(numberField('tracking.max_gap_s', 'Treat silence longer than this as "tracker not running"', settings, { unit: 'seconds', min: 5, integer: true })),
        form.add(mapField('tracking.pwa_apps', 'Chrome app (PWA) ids', settings, { keyLabel: 'Chrome app id', valueLabel: 'App (teams, outlook...)', defaults: D['tracking.pwa_apps'], hint: 'Maps an installed web app to a known app so its windows are classified properly.' })),
        form.add(listField('tracking.local_hostnames', 'Host names that are this computer', settings, { defaults: D['tracking.local_hostnames'], hint: 'A terminal prompt (user@host:folder) on one of these hosts counts as local, so its folder is used. This computer, Toolbx and your Podman (Distrobox) containers are already known.', placeholder: 'Host name, then Enter' })))));
}

// --------------------------------------------------------------------------- Teams / Outlook title patterns
//
// A pattern is a regular expression the daemon matches, ignoring case and from the start, against the text of a Teams or
// Outlook window title. The daemon decides what is allowed (grammar, size, a timing check when it saves); the page only
// checks what it can know without asking, builds a starting point from a real title and shows each refusal at the row it
// names. Titles are untrusted text: they reach the page as text only, and a pattern built from one treats it as fixed
// text (everything that is syntax in a pattern is escaped).

export const PATTERN_LIMITS = { entries: 20, length: 300 }; // config.MAX_TITLE_PATTERNS / MAX_TITLE_PATTERN_LEN; tests/test_web_static.py fails on drift
export const PATTERN_KINDS = { teams: ['chat', 'channel', 'meeting', 'section', 'app', 'other'], outlook: ['section', 'app', 'other'] };
// The named groups the classifier needs from a pattern of each kind (enrich.teams.teams_facets / outlook_facets).
export const KIND_GROUPS = { chat: ['chat'], channel: ['channel', 'team'], meeting: ['meeting'], section: ['section'], app: [], other: [] };
const KIND_TEXT = {
  chat: ['Chat', 'The name of the chat goes in (?P<chat>…). The window is labelled “Teams · name”.'],
  channel: ['Team channel', 'The channel goes in (?P<channel>…) and the team in (?P<team>…). Labelled “Teams · team/channel”.'],
  meeting: ['Meeting or call', 'The name of the meeting goes in (?P<meeting>…).'],
  section: ['Section (Calendar, Mail…)', 'The section word goes in (?P<section>…): a word such as Chat, Calendar or Correo.'],
  app: ['The app itself', 'No groups needed. The window is the app, with no detail.'],
  other: ['Something else', 'No groups needed. The window is recognised and labelled Other.'],
};
const PART_NOUN = { chat: 'chat name', meeting: 'meeting name', section: 'section', channel: 'channel' };
const APP_NAME = { teams: 'Teams', outlook: 'Outlook' };
const PATTERN_SEP = { teams: ' | ', outlook: ' - ' }; // what separates the parts of a title of each app
const STRENGTHS = [['', 'Normal'], ['strong', 'Counts as a meeting by itself']];
// Characters the daemon refuses inside a pattern (config._TITLE_CTRL_RE): a pattern built from a title writes "." for them.
const UNSAFE_PATTERN_CHAR = /[\u0000-\u001f\u007f-\u009f\ud800-\udfff\u2028\u2029\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/u;
const PATTERN_SYNTAX = '\\.^$*+?{}[]|()';
const PATTERN_ERROR = /^meetings\.(teams|outlook)_title_patterns(?:\[(\d{1,3})\])?: ([\s\S]*)$/;

/** `text` as a pattern that matches exactly that text: every character that is syntax is escaped. */
export function escapePatternText(text) {
  let out = '';
  for (const ch of String(text ?? '')) { // by code point: an astral character stays one character
    if (UNSAFE_PATTERN_CHAR.test(ch)) out += '.';
    else out += PATTERN_SYNTAX.includes(ch) ? `\\${ch}` : ch;
  }
  return out;
}

/** The parts of a window title, split where the app puts its separator (` | ` in Teams, ` - ` in Outlook). */
export function titleParts(app, text) {
  return String(text ?? '').split(PATTERN_SEP[app] || ' | ');
}

/**
 * A starting pattern for a title: `{pattern, problem, exact}`. The part that changes (`part`, and `teamPart` for a channel) is written
 * as a named group. It is matched loosely (`.+?`) only when fixed text stands beside it: on its own it would match every
 * Teams window, and user patterns are tried before the built-in ones. A section word is always fixed text.
 * A title with no separator is a single part, so there is nothing beside the group and it would stay fixed text, matching that one
 * title only (`exact`). `name` is the text inside the chosen part that changes (a chat or meeting name): it becomes the loose group
 * and the text around it stays fixed, which is what makes such a title usable.
 */
export function patternFromTitle(app, kind, text, { part = 0, teamPart = 1, name = '' } = {}) {
  const none = (problem) => ({ pattern: null, problem, exact: false });
  const groups = KIND_GROUPS[kind];
  if (!groups) return none('Choose what the pattern recognises.');
  const parts = titleParts(app, text);
  const roles = new Map();
  if (kind === 'channel') {
    if (parts.length < 2) return none('A channel window has a channel and a team separated by " | ", and this title has only one part.');
    if (part === teamPart) return none('The channel and the team must be different parts of the title.');
    roles.set(part, 'channel');
    roles.set(teamPart, 'team');
  } else if (groups.length) {
    roles.set(part, groups[0]);
  }
  if ([...roles.keys()].some((i) => !Number.isInteger(i) || i < 0 || i >= parts.length)) return none('That part is not in the title.');
  const loose = kind !== 'section' && parts.some((_, i) => !roles.has(i));
  // the changing text only refines the one group of a kind that has exactly one and is not a fixed word
  const changing = typeof name === 'string' && name.trim() && groups.length === 1 && kind !== 'section' ? name : '';
  let around = null;
  if (changing) {
    const at = parts[part].indexOf(changing);
    if (at < 0) return none('That text is not in the title.');
    around = [parts[part].slice(0, at), parts[part].slice(at + changing.length)];
    if (parts.length === 1 && !around[0].trim() && !around[1].trim()) return none(`Keep some fixed text around it: on its own it would match every ${APP_NAME[app]} window.`);
  }
  const body = parts.map((p, i) => {
    if (!roles.has(i)) return escapePatternText(p);
    if (around && i === part) return `${escapePatternText(around[0])}(?P<${roles.get(i)}>.+?)${escapePatternText(around[1])}`;
    return `(?P<${roles.get(i)}>${loose ? '.+?' : escapePatternText(p)})`;
  });
  const pattern = `^${body.join(escapePatternText(PATTERN_SEP[app] || ' | '))}$`;
  if (pattern.length > PATTERN_LIMITS.length) return none(`This title makes a pattern of ${pattern.length} characters and the limit is ${PATTERN_LIMITS.length}. Write a shorter one in the list.`);
  return { pattern, problem: null, exact: groups.length > 0 && kind !== 'section' && !loose && !around };
}

/** How to widen a pattern that can match only the title it came from: the named groups of its kind as loose groups. */
const exactGroups = (kind) => KIND_GROUPS[kind].map((g) => `(?P<${g}>.+?)`).join(' and ');
const exactRowNote = (kind) => `Matches only the exact title it was made from. Replace the part that changes with ${exactGroups(kind)} so that it matches other titles too.`;

/** What the page can know about an entry without asking the daemon; null when nothing is wrong. */
export function patternProblem(app, entry) {
  const e = entry && typeof entry === 'object' ? entry : {};
  if (typeof e.kind !== 'string' || !Object.hasOwn(KIND_GROUPS, e.kind)) return 'Choose what the pattern recognises.';
  if (typeof e.pattern !== 'string' || !e.pattern.trim()) return 'Write a pattern.';
  if (e.pattern.length > PATTERN_LIMITS.length) return `A pattern may have at most ${PATTERN_LIMITS.length} characters (this one has ${e.pattern.length}).`;
  const missing = KIND_GROUPS[e.kind].find((g) => !e.pattern.includes(`(?P<${g}>`));
  if (missing) return `A “${KIND_TEXT[e.kind][0]}” pattern needs (?P<${missing}>…) around the part that changes.`;
  return null;
}

/** `{app, index, text}` of a daemon refusal such as `meetings.teams_title_patterns[1]: ...`, or null for any other message. */
export function parsePatternError(message) {
  const m = PATTERN_ERROR.exec(String(message ?? ''));
  return m ? { app: m[1], index: m[2] === undefined ? null : Number(m[2]), text: m[3] } : null;
}

const canonicalEntry = (e) => {
  const o = e && typeof e === 'object' ? e : {};
  const text = (v) => (typeof v === 'string' ? v : '');
  return { kind: text(o.kind), pattern: text(o.pattern), strength: text(o.strength) };
};

const setDisabled = (node, on) => {
  if (on) node.setAttribute('disabled', '');
  else node.removeAttribute('disabled');
};

/** Row editor of one list of title patterns (`app` is teams or outlook): a form field like the others, with extra methods. */
function patternEditorField(app, path, current, { hint } = {}) {
  const name = APP_NAME[app];
  const label = `${name} title patterns`;
  let rows = (getPath(current, path) || []).map(canonicalEntry);
  let errors = new Map(); // row index -> message (the page's own checks, then the daemon's refusal)
  let listError = '';
  let inputs = [];
  let messages = [];
  let noteSlots = [];
  const notes = new WeakMap(); // row -> {pattern, text}: a note on a row the page generated, kept out of the row so it is never saved
  const body = el('div', { class: 'stack-tight' });
  const listMsg = el('div', { class: 'pattern-list-msg', role: 'alert' });
  const busySlot = el('div', { role: 'status' });
  const count = el('span', { class: 'muted small' });
  const addBtn = el('button', { type: 'button', class: 'btn btn-small', onclick: () => addEntry({ kind: PATTERN_KINDS[app][0], pattern: '', strength: '' }) }, icon('plus'), 'Add pattern');
  const control = el('div', { class: 'list-editor pattern-editor', role: 'group', 'aria-label': label }, body, listMsg, el('div', { class: 'row gap' }, addBtn, count), busySlot);
  const f = makeField(path, label, control, {
    getValue: () => rows.map((r) => ({ ...r })),
    setValue: (v) => { rows = (v || []).map(canonicalEntry); errors = new Map(); listError = ''; draw(); },
    hint,
    wide: true,
  });

  /** The note under a row shows only while its pattern is still the one the page generated. */
  function paintNote(i) {
    clear(noteSlots[i]);
    const n = notes.get(rows[i]);
    if (n && n.pattern === rows[i].pattern) noteSlots[i].append(n.text);
  }

  function paint() {
    clear(listMsg);
    if (listError) listMsg.append(statusMark('error', shortText(listError)));
    rows.forEach((_, i) => {
      clear(messages[i]);
      if (errors.has(i)) {
        messages[i].append(statusMark('error', shortText(errors.get(i))));
        inputs[i].setAttribute('aria-invalid', 'true');
      } else {
        inputs[i].removeAttribute('aria-invalid');
      }
      paintNote(i);
    });
    clear(count);
    count.append(`${rows.length} of ${PATTERN_LIMITS.entries} patterns`);
    setDisabled(addBtn, rows.length >= PATTERN_LIMITS.entries || control.getAttribute('aria-busy') === 'true');
  }

  function draw() {
    clear(body);
    inputs = [];
    messages = [];
    noteSlots = [];
    if (!rows.length) body.append(el('p', { class: 'muted' }, 'No patterns yet: only the built-in ones are used.'));
    rows.forEach((r, i) => {
      const n = i + 1;
      const kinds = !r.kind || PATTERN_KINDS[app].includes(r.kind) ? PATTERN_KINDS[app] : [...PATTERN_KINDS[app], r.kind]; // a kind this list does not offer (hand-edited) stays selectable
      const helpText = () => (KIND_TEXT[r.kind] ? KIND_TEXT[r.kind][1] : '');
      const help = el('p', { class: 'hint pattern-help' }, helpText());
      const kindSel = el('select', { 'aria-label': `Kind of ${name} pattern ${n}`, value: r.kind, onchange: (e) => {
        r.kind = e.target.value;
        clear(help);
        help.append(helpText());
        errors.delete(i);
        paint();
        f.onChange();
      } }, kinds.map((k) => el('option', { value: k }, KIND_TEXT[k] ? `${KIND_TEXT[k][0]}${PATTERN_KINDS[app].includes(k) ? '' : ` (not used by ${name})`}` : k)));
      const input = el('input', { type: 'text', class: 'grow pattern-input', value: r.pattern, spellcheck: 'false', autocomplete: 'off', 'aria-label': `${name} pattern ${n}`,
        placeholder: app === 'teams' ? '^(?P<chat>.+?) \\| Microsoft Teams$' : '^(?P<section>Calendar) - Robin Lee - Outlook$',
        oninput: (e) => {
          r.pattern = e.target.value;
          if (errors.delete(i)) paint();
          else paintNote(i);
          f.onChange();
        } });
      const strengths = r.strength && !STRENGTHS.some(([v]) => v === r.strength) ? [...STRENGTHS, [r.strength, r.strength]] : STRENGTHS;
      const strengthSel = app === 'teams'
        ? el('select', { 'aria-label': `Strength of ${name} pattern ${n}`, title: 'Whether a Teams window that matches counts as a meeting by itself', value: r.strength, onchange: (e) => { r.strength = e.target.value; f.onChange(); } },
          strengths.map(([v, t]) => el('option', { value: v }, t)))
        : null;
      const remove = el('button', { type: 'button', class: 'icon-btn', 'aria-label': `Remove ${name} pattern ${n}`, onclick: () => {
        rows.splice(i, 1);
        errors = new Map(); // the rows after this one change number
        listError = '';
        draw();
        f.onChange();
      } }, icon('x'));
      const msg = el('div', { class: 'pattern-msg', role: 'alert' });
      const note = el('p', { class: 'hint pattern-note' });
      inputs.push(input);
      messages.push(msg);
      noteSlots.push(note);
      body.append(el('div', { class: 'pattern-row', role: 'group', 'aria-label': `${name} pattern ${n}` }, el('div', { class: 'row gap' }, kindSel, input, strengthSel, remove), help, note, msg));
    });
    paint();
  }

  function addEntry(entry, { note = '' } = {}) {
    if (rows.length >= PATTERN_LIMITS.entries) return false;
    rows.push(canonicalEntry(entry));
    if (note) notes.set(rows[rows.length - 1], { pattern: rows[rows.length - 1].pattern, text: note });
    draw();
    f.onChange();
    inputs[rows.length - 1].focus();
    return true;
  }

  f.error = () => {
    errors = new Map();
    listError = '';
    rows.forEach((r, i) => {
      const problem = patternProblem(app, r);
      if (problem) errors.set(i, problem);
    });
    paint();
    const first = [...errors][0];
    return first ? `${label}, pattern ${first[0] + 1}: ${first[1]}` : null;
  };
  f.setInvalid = () => {}; // error() already marks the rows
  f.addEntry = addEntry;
  f.count = () => rows.length;
  /** Show a daemon refusal at the row it names (true when it was about this list). */
  f.showServerError = (message) => {
    const parsed = parsePatternError(message);
    if (!parsed || parsed.app !== app) return false;
    if (parsed.index !== null && parsed.index < rows.length) errors.set(parsed.index, parsed.text);
    else listError = parsed.text;
    paint();
    return true;
  };
  f.clearServerErrors = () => {
    errors = new Map();
    listError = '';
    paint();
  };
  /** The daemon takes about 50 ms to check a list and up to 5 s for a pattern it has to time: freeze the rows and say so. */
  f.setBusy = (on) => {
    if (on) control.setAttribute('aria-busy', 'true');
    else control.removeAttribute('aria-busy');
    clear(busySlot);
    if (on) busySlot.append(el('p', { class: 'hint' }, 'Checking the patterns with the daemon…'));
    control.querySelectorAll('input, select, button').forEach((node) => setDisabled(node, on));
    paint();
  };
  draw();
  return f;
}

// --------------------------------------------------------------------------- Meetings

let titlesBox = null;
const patternEditors = new Map(); // 'teams' | 'outlook' -> editor field of the Meetings form that is on screen

async function appColorFn() {
  try {
    const m = await import('../charts.js');
    return typeof m.appColor === 'function' ? m.appColor : null;
  } catch {
    return null; // charts.js ships separately: the legend dot is optional
  }
}

async function loadTitles() {
  if (!titlesBox) return;
  clear(titlesBox);
  titlesBox.append(loading('Loading window titles…'));
  try {
    const [r, colorOf] = await Promise.all([get('/api/diagnostics/titles'), appColorFn()]);
    if (!alive || !titlesBox) return;
    clear(titlesBox);
    const list = r.titles || [];
    if (!list.length) {
      titlesBox.append(el('p', { class: 'muted' }, 'Nothing to tune: every Teams, Outlook and meeting window seen so far was recognised.'));
      return;
    }
    const rows = list.map((t) => {
      const text = typeof t.match_text === 'string' && t.match_text ? t.match_text : t.title; // what a pattern is matched against
      return el('tr', null,
        el('td', null, colorOf ? el('span', { class: 'swatch', style: { background: colorOf(t.app) } }) : null, t.app),
        el('td', { class: 'break' }, el('bdi', null, t.title), text !== t.title ? el('div', { class: 'muted small' }, 'Pattern text: ', el('bdi', null, text)) : null),
        el('td', { class: 'num' }, String(t.count)),
        el('td', null, fmtAgo(Date.now() / 1000 - t.last_ts)),
        el('td', null, t.classified_as || 'unknown'),
        el('td', { class: 'actions' },
          patternEditors.has(t.app) ? el('button', { type: 'button', class: 'btn btn-small btn-primary', title: 'Start a pattern from this window title', onclick: () => startPatternDialog(t) }, 'Start pattern') : null, ' ',
          copyButton(text, 'Copy', { what: 'Title copied' }), ' ',
          el('button', { type: 'button', class: 'btn btn-small', title: 'Stop storing titles for this app', onclick: () => neverStoreTitles(t.app) }, 'Never store titles')));
    });
    titlesBox.append(el('div', { class: 'table-wrap' }, el('table', { class: 'table' },
      el('thead', null, el('tr', null, ['App', 'Window title', 'Seen', 'Last seen', 'Classified as', ''].map((h) => el('th', { scope: 'col' }, h)))), el('tbody', null, rows))));
  } catch (exc) {
    if (!alive || !titlesBox) return;
    clear(titlesBox);
    titlesBox.append(errorPanel(exc, loadTitles));
  }
}

/** Build a pattern from a recently seen title in a dialog and add it to the list as an unsaved row. */
async function startPatternDialog(t) {
  const target = patternEditors.get(t.app);
  if (!target) return;
  const app = t.app;
  const text = typeof t.match_text === 'string' && t.match_text ? t.match_text : String(t.title || '');
  const parts = titleParts(app, text);
  let kind = PATTERN_KINDS[app][0];
  let part = 0;
  let teamPart = parts.length > 1 ? 1 : 0;
  const shown = el('input', { type: 'text', class: 'grow pattern-input', readonly: true, 'aria-label': 'Generated pattern', spellcheck: 'false' });
  const problem = el('p', { class: 'hint', role: 'status' });
  const kindHelp = el('p', { class: 'hint' });
  const partsBox = el('div', { class: 'stack-tight' });
  // a title with no separator is one part: the user says which text in it changes. Its own element, so typing does not rebuild it.
  const changing = el('input', { type: 'text', class: 'grow', 'aria-label': 'Part of the title that changes', spellcheck: 'false', autocomplete: 'off', oninput: () => refresh() });
  const changingField = field('Part of the title that changes (optional)', changing, { hint: 'Copy the name or other text that differs from one window to the next, so that the pattern matches any title like this one.' });
  let built = null;
  const add = el('button', { type: 'button', class: 'btn btn-primary', onclick: () => { go = true; handle.close(); } }, 'Add to list');
  const cancel = el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel');
  let go = false;
  let handle = null;
  const partSelect = (labelText, value, onPick) => field(labelText, el('select', { 'aria-label': labelText, value: String(value), onchange: (e) => { onPick(Number(e.target.value)); refresh(); } },
    parts.map((p, i) => el('option', { value: String(i) }, `${i + 1}. ${shortText(p, 60)}`))));
  function refresh() {
    clear(partsBox);
    if (KIND_GROUPS[kind].length) partsBox.append(partSelect(`Part that is the ${PART_NOUN[kind]}`, part, (v) => { part = v; }));
    if (kind === 'channel') partsBox.append(partSelect('Part that is the team', teamPart, (v) => { teamPart = v; }));
    clear(kindHelp);
    kindHelp.append(KIND_TEXT[kind][1]);
    changingField.hidden = !(parts.length === 1 && KIND_GROUPS[kind].length === 1 && kind !== 'section');
    built = patternFromTitle(app, kind, text, { part, teamPart, name: changingField.hidden ? '' : changing.value });
    shown.value = built.pattern || '';
    clear(problem);
    const full = target.count() >= PATTERN_LIMITS.entries;
    if (full) problem.append(`The ${APP_NAME[app]} list already has ${PATTERN_LIMITS.entries} patterns. Remove one first.`);
    else if (built.problem) problem.append(built.problem);
    else if (built.exact) problem.append(`This pattern matches only this exact title. To match other titles too, ${changingField.hidden ? '' : 'type the part that changes above, or '}edit it in the list and write ${exactGroups(kind)} in place of the part that changes.`);
    setDisabled(add, !built.pattern || full);
  }
  const kindSel = el('select', { 'aria-label': 'What this pattern recognises', value: kind, onchange: (e) => { kind = e.target.value; refresh(); } },
    PATTERN_KINDS[app].map((k) => el('option', { value: k }, KIND_TEXT[k][0])));
  const content = el('div', { class: 'stack' },
    el('p', null, 'Patterns are matched from the start of this text, ignoring case. This is a starting point: you can edit the pattern in the list before you save it.'),
    el('p', { class: 'break' }, el('bdi', null, text)),
    field('What does this window show?', kindSel), kindHelp, partsBox, changingField,
    field('Pattern', shown), problem,
    el('div', { class: 'dlg-actions' }, cancel, add));
  refresh();
  await new Promise((resolve) => {
    handle = openDialog(content, { title: `Start a ${APP_NAME[app]} pattern`, onClose: resolve });
    kindSel.focus();
  });
  const exact = !!(built && built.exact);
  if (go && shown.value && target.addEntry({ kind, pattern: shown.value, strength: '' }, { note: exact ? exactRowNote(kind) : '' })) {
    toast(exact
      ? `Pattern added to the ${APP_NAME[app]} list. It matches only the exact title: edit it as the note under the row says, then press Save changes.`
      : `Pattern added to the ${APP_NAME[app]} list. Check it, then press Save changes.`, { kind: 'success' });
  }
}

async function neverStoreTitles(app) {
  const cur = settings.tracking?.no_title_apps || [];
  if (cur.some((a) => a.toLowerCase() === String(app).toLowerCase())) {
    toast(`Titles of ${app} are already not stored.`, { kind: 'info' });
    return;
  }
  if (await saveSettings({ tracking: { no_title_apps: [...cur, app] } })) rebuild();
}

function feedHint() {
  const feeds = settings.meetings?.calendar_ics_display || [];
  return feeds.length ? `${feeds.length} configured (${feeds.join(', ')}). Feed addresses are secret, so they are never shown. Entering any here replaces the whole list; leave empty to keep them.` : 'Names meetings and suggests blocks over idle time. https links or a local .ics file; only titles and times are read, never attendees or descriptions.';
}

function meetingsSection() {
  // the feed addresses are secret: after a save the textarea is emptied and only the host summary remains
  const form = createForm({ getSettings: () => settings, save: async (patch, current) => {
    const editors = [...patternEditors.values()];
    editors.forEach((e) => { e.clearServerErrors(); e.setBusy(true); });
    let ok = false;
    try {
      ok = await saveSettings(patch, current);
    } finally {
      editors.forEach((e) => e.setBusy(false));
    }
    if (ok) {
      feedsIn.value = '';
      const hint = feedF.node.querySelector('.hint');
      if (hint) hint.textContent = feedHint();
    } else {
      editors.forEach((e) => e.showServerError(lastSaveError && lastSaveError.message));
    }
    return ok;
  } });
  const feedsIn = el('textarea', { rows: 3, placeholder: 'A link to an .ics file (https only) or ~/calendar.ics, one per line', 'aria-label': 'Replace calendar feeds', spellcheck: 'false' });
  const feedF = makeField('meetings.calendar_ics', 'Calendar feeds (optional)', feedsIn, {
    getValue: () => feedsIn.value.split('\n').map((l) => l.trim()).filter(Boolean),
    setValue: (v) => { feedsIn.value = (v || []).join('\n'); },
    hint: feedHint(),
    wide: true,
  });
  feedF.baseline = () => { feedF.base = ''; };
  feedF.isDirty = () => feedsIn.value.trim() !== '';
  feedF.reset = () => { feedsIn.value = ''; };
  feedsIn.addEventListener('input', () => feedF.onChange());
  titlesBox = el('div', { 'aria-live': 'polite' });
  patternEditors.clear();
  patternEditors.set('teams', patternEditorField('teams', 'meetings.teams_title_patterns', settings, { hint: 'Tried before the built-in patterns, top to bottom; the first that matches decides. “Counts as a meeting by itself” is for a call whose window title never says so.' }));
  patternEditors.set('outlook', patternEditorField('outlook', 'meetings.outlook_title_patterns', settings, { hint: 'Tried before the built-in patterns, top to bottom; the first that matches decides.' }));
  const detection = el('div', { class: 'stack' },
    el('h3', null, 'Detection'),
    el('p', { class: 'muted' }, 'Teams and Outlook window titles come in formats and languages that were never checked against the real apps, so you can teach Kiply yours. A pattern is a regular expression matched, ignoring case, from the start of the window title (the part after the browser name is removed). The daemon checks every pattern when you save and says which row it refuses; a complicated pattern can take a few seconds to check.'),
    form.add(patternEditors.get('teams')),
    form.add(patternEditors.get('outlook')),
    el('h4', null, 'Window titles seen recently'),
    el('p', { class: 'muted' }, 'Teams and Outlook window titles that no known pattern recognised. Their text is kept only in memory (up to 200 entries, lost on restart); it is never written to disk. Start a pattern from one of them.'),
    el('div', { class: 'row gap' }, el('button', { type: 'button', class: 'btn btn-small', onclick: loadTitles }, icon('refresh'), 'Refresh list')),
    titlesBox);
  const section = sectionCard('meetings', 'Meetings', 'A meeting is an overlapping track that starts on strong evidence (a Teams call window, then microphone and speaker activity) and ends after a short grace period.',
    formEl(form,
      el('div', { class: 'form-grid' },
        form.add(numberField('meetings.min_duration_s', 'Ignore meetings shorter than', settings, { unit: 'seconds', min: 1, integer: true })),
        form.add(numberField('meetings.end_grace_s', 'End a meeting after silence of', settings, { unit: 'seconds', min: 1, integer: true }))),
      form.add(boolField('meetings.enabled', 'Detect meetings', settings)),
      form.add(boolField('meetings.meeting_overrides_foreground', 'A detected meeting overrides the window in front', settings, { hint: 'When on, what is in front during a meeting is part of the meeting and is assigned with it. When off, detected meetings are informational and never billable, and the window in front is assigned on its own; manual blocks still count.' })),
      form.add(boolField('meetings.count_while_locked', 'Count meetings while the screen is locked', settings)),
      form.add(feedF),
      detection));
  loadTitles();
  return section;
}

// --------------------------------------------------------------------------- Push, Git, Appearance

function pushSection() {
  const form = newForm();
  return sectionCard('push', 'Push rules', 'How tracked time becomes OpenProject time entries. The preview always shows the result before anything is written.',
    formEl(form,
      el('div', { class: 'form-grid' },
        form.add(numberField('push.round_minutes', 'Round to', settings, { unit: 'minutes', min: 1, integer: true })),
        form.add(selectField('push.round_mode', 'Rounding', settings, [['nearest', 'Nearest (half up)'], ['up', 'Always up'], ['down', 'Always down']])),
        form.add(numberField('push.min_entry_minutes', 'Smallest entry', settings, { unit: 'minutes', min: 1, integer: true, hint: 'Smaller amounts are carried over to the next push.' })),
        form.add(numberField('push.max_hours_per_day', 'Daily cap', settings, { unit: 'hours', min: 0.25, max: 24, hint: `Company rule: ${SAFE_MAX_HOURS} h. Raising it asks for confirmation.` })),
        form.add(selectField('push.comment_detail', 'Default comment style', settings, [['none', 'No comment'], ['apps', 'Apps used (VS Code, Chrome)'], ['contexts', 'Contexts (VS Code: atlas; Chrome: github.com)']]))),
      form.add(boolField('push.allow_weekends', 'Allow time entries on weekends', settings, { hint: 'Off by default. Turning it on asks for confirmation.' })),
      form.add(boolField('push.include_today', 'Include today in the default push range', settings, { hint: 'Off by default: today is still running.' }))));
}

function notificationsSection() {
  const form = newForm();
  return sectionCard('notifications', 'Notifications', 'Desktop notifications from the daemon (through notify-send).',
    formEl(form,
      form.add(boolField('notifications.daily_digest', 'Send a summary of my day', settings, { hint: 'Off by default. Once a day at the time below: the hours tracked, how much of it is assigned and unassigned, the three contexts you spent most time on, and whether anything is ready to push. Not sent on a day with nothing tracked or on a day your tracking schedule does not include; while the screen is locked it waits until you unlock (until midnight).' })),
      el('div', { class: 'form-grid' }, form.add(timeField('notifications.daily_digest_time', 'At', settings, { fallback: '18:00', hint: 'Your local time, 24-hour clock.' })))));
}

function gitSection() {
  const form = newForm();
  return sectionCard('git', 'Git evidence', 'Commits and branch switches in your repositories help suggest work packages. Only metadata is read, offline, and never file contents.',
    formEl(form,
      form.add(boolField('git.enabled', 'Use git history as evidence', settings)),
      form.add(listField('git.roots', 'Repository folders', settings, { defaults: DEFAULT_LISTS['git.roots'], hint: 'Folders that contain your repositories (searched a few levels deep).', placeholder: '~/code' })),
      el('div', { class: 'form-grid' }, form.add(numberField('git.max_depth', 'Search depth', settings, { min: 1, max: 6, integer: true }))),
      form.add(listField('git.author_emails', 'Your commit e-mail addresses', settings, { hint: 'Leave empty to use git user.email of each repository.', placeholder: 'you@example.com' })),
      form.add(boolField('github.enabled', 'Look up GitHub pull requests with the gh tool', settings, { hint: 'Only for pull request pages you visited; uses your existing gh login.' }))));
}

function appearanceSection() {
  const form = newForm();
  const theme = selectField('ui.theme', 'Theme', settings, [['auto', 'Follow the system'], ['light', 'Light'], ['dark', 'Dark']]);
  const node = form.add(theme);
  theme.node.querySelector('select').addEventListener('change', (e) => document.dispatchEvent(new CustomEvent('kiply:set-theme', { detail: { mode: e.target.value } })));
  return sectionCard('appearance', 'Appearance', null, formEl(form, node, form.add(boolField('ui.week_starts_monday', 'Weeks start on Monday', settings))));
}

// --------------------------------------------------------------------------- Claude

export const CLAUDE_CODE_COMMAND = 'claude mcp add --scope user kiply -- kiply mcp';

function claudeSection() {
  const form = newForm();
  const on = getPath(settings, 'mcp.enabled') === true;
  const connect = el('div', { class: 'stack-tight' },
    el('h3', null, 'Connect Claude'),
    el('p', { class: 'muted' }, 'Kiply never contacts Anthropic. Your Claude app starts ', el('code', null, 'kiply mcp'), ' on this computer and talks to it over a pipe, with a token that opens only the Claude routes (never the web UI, never a push). Use your own Claude account in the app.'),
    el('ol', { class: 'steps' },
      el('li', null, 'Turn the switch above on and save.'),
      el('li', null, 'Claude Code: run this once in a terminal.', el('div', { class: 'row gap', style: { marginTop: '6px' } }, el('code', { class: 'break' }, CLAUDE_CODE_COMMAND), copyButton(CLAUDE_CODE_COMMAND, 'Copy', { what: 'Command copied' }))),
      el('li', null, 'Claude Desktop: run ', el('code', null, 'kiply mcp --config'), ', paste the JSON it prints into claude_desktop_config.json and restart the app.'),
      el('li', null, 'Ask Claude, for example: "Propose how to assign my tracked time of yesterday" (or use the prompt kiply_assign_day). Its proposals appear in Assign, where you accept, edit or reject each one.')),
    on ? null : el('p', { class: 'status-warn small' }, 'Claude access is off, so Claude will answer that Kiply is switched off.'));
  const seen = el('details', null,
    el('summary', { class: 'muted', style: { cursor: 'pointer' } }, 'What Claude can and cannot do'),
    el('ul', null,
      el('li', null, 'It can read: the activity tree of a day or range (apps, projects, site and page names, times), what earlier days were assigned to, your rules and suggestions, your OpenProject work packages, and a preview of a push.'),
      el('li', null, 'It cannot: assign anything, change a rule or a setting, ignore time, write to OpenProject or push. Its proposals wait in Assign, and a push proposal only fills in the range in Push.'),
      el('li', null, 'It never sees: the OpenProject key, the tokens, or the titles of Teams and Outlook windows (those are never stored). Apps listed above are hidden from it entirely.'),
      el('li', null, 'Everything it reads is sent to Anthropic by the Claude app, under the terms of your Claude account. Turn the switch off to stop it at once.')));
  return sectionCard('claude', 'Claude', 'Let Claude look at your activity and your work packages and propose the assignments. Off until you turn it on; started by you, never in the background.',
    formEl(form,
      form.add(boolField('mcp.enabled', 'Let Claude read my activity and my OpenProject work packages', settings, { hint: 'Claude can only propose. Turning it on asks for confirmation.' })),
      form.add(listField('mcp.exclude_apps', 'Apps hidden from Claude', settings, { hint: 'The activity of these apps is never shown to Claude, and it cannot propose anything for them.', placeholder: 'e.g. slack', defaults: [] }))),
    el('hr', { class: 'sep' }), connect, el('hr', { class: 'sep' }), seen);
}

// --------------------------------------------------------------------------- Screenshots

/** "12 screenshots, 3.4 MB, since 2026-12-01" */
export function screenshotUsageText(usage) {
  const n = Number(usage?.count) || 0;
  if (!n) return 'No screenshots are stored.';
  const mb = (Number(usage.bytes) || 0) / (1024 * 1024);
  const size = mb >= 100 ? `${Math.round(mb)} MB` : `${mb.toFixed(1)} MB`;
  return `${n === 1 ? '1 screenshot' : `${n} screenshots`}, ${size}${usage.oldest_day ? `, since ${fmtDay(usage.oldest_day, { year: true })}` : ''}.`;
}

function screenshotsSection() {
  const form = newForm();
  const usageLine = el('p', { class: 'muted', role: 'status' }, 'Counting the stored screenshots…');
  const refresh = async () => {
    try {
      const r = await get('/api/screenshots');
      usageLine.textContent = screenshotUsageText(r && r.usage);
    } catch (exc) {
      usageLine.textContent = `The stored screenshots could not be counted: ${exc.message}`;
    }
  };
  const today = todayStr();
  const before = el('input', { type: 'date', max: today, value: addDays(today, -7), 'aria-label': 'Delete screenshots taken before' });
  const remove = async (body, question) => {
    const ok = await confirmDialog({ title: 'Delete screenshots', body: question, confirmLabel: 'Delete', danger: true });
    if (!ok) return;
    try {
      const r = await post('/api/screenshots/delete', body);
      toast(r.deleted === 1 ? '1 screenshot deleted.' : `${r.deleted} screenshots deleted.`, { kind: 'success' });
      usageLine.textContent = screenshotUsageText(r.usage);
    } catch (exc) {
      toast(exc.message, { kind: 'error' });
    }
  };
  const beforeBtn = el('button', { type: 'button', class: 'btn', onclick: () => {
    if (!before.value) return toast('Choose a day.', { kind: 'error' });
    return remove({ before: before.value }, `Delete every screenshot taken before ${fmtDay(before.value, { year: true })}? This cannot be undone.`);
  } }, 'Delete older ones…');
  const allBtn = el('button', { type: 'button', class: 'btn btn-danger', onclick: () => remove({ all: true }, 'Delete every stored screenshot? This cannot be undone.') }, 'Delete all…');
  refresh();
  return sectionCard('screenshots', 'Screenshots', 'A screenshot of the window in front now and then, to remember what you were doing. You see them on the Timeline, next to the block they belong to. Off until you turn it on.',
    formEl(form,
      form.add(boolField('screenshots.enabled', 'Take a screenshot of the window in front now and then', settings, { hint: 'One about 30 seconds after you start on something, then again at the interval below while it stays in front (never two within 2 minutes). Never of private time, while you are idle, the screen is locked or tracking is paused. Needs the Kiply GNOME extension (log out and in once after updating it).' })),
      el('div', { class: 'form-grid' },
        form.add(numberField('screenshots.interval_min', 'Again every', settings, { unit: 'minutes', min: 1, integer: true, hint: 'While the same activity stays in front.' })),
        form.add(numberField('screenshots.retention_days', 'Keep screenshots', settings, { unit: 'days', min: 1, integer: true, hint: 'Older ones are deleted daily.' })),
        form.add(numberField('screenshots.max_total_mb', 'Use at most', settings, { unit: 'MB', min: 20, integer: true, hint: 'The oldest go first. A screenshot takes about 100 to 300 KB.' }))),
      form.add(listField('screenshots.exclude_apps', 'Never capture these apps', settings, { hint: 'Part of the window class or app id, or a Kiply app name (e.g. teams). Their time is still tracked.', placeholder: 'App name, then Enter', defaults: [] })),
      form.add(listField('screenshots.exclude_domains', 'Never capture these sites', settings, { hint: 'Domain suffixes: example.com also covers mail.example.com.', placeholder: 'example.com', defaults: [] })),
      form.add(boolField('screenshots.in_meetings', 'Also during meetings', settings, { hint: 'Off by default: a call shows other people.' }))),
    el('hr', { class: 'sep' }),
    el('div', { class: 'stack-tight' }, el('h3', null, 'Stored screenshots'), usageLine,
      el('p', { class: 'muted small' }, 'They are files on this computer (in the data directory, readable only by you). They are never pushed to OpenProject, exported or shown to Claude.'),
      el('div', { class: 'row gap' }, field('Delete screenshots taken before', before), el('div', { style: { marginBottom: '14px' }, class: 'row gap' }, beforeBtn, allBtn))));
}

// --------------------------------------------------------------------------- Integrations

function dlRow(label, value) {
  return [el('dt', null, label), el('dd', null, value)];
}

function chromeBlock() {
  const dir = settings.integrations?.chrome_extension_dir;
  const live = el('dl', { class: 'kv', 'aria-live': 'polite' });
  const reveal = el('code', { class: 'break' });
  let shown = false;
  async function connection() {
    try {
      return await get('/api/settings/connection-info');
    } catch (exc) {
      toast(`Could not read the connection info: ${exc.message}`, { kind: 'error' });
      return null;
    }
  }
  const showBtn = el('button', { type: 'button', class: 'btn btn-small', onclick: async () => {
    if (shown) { shown = false; reveal.textContent = ''; showBtn.textContent = 'Show token'; return; }
    const info = await connection();
    if (!info) return;
    shown = true;
    reveal.textContent = info.token;
    showBtn.textContent = 'Hide token';
  } }, 'Show token');
  liveUpdaters.push((status) => {
    clear(live);
    const b = status?.tracker?.browser_source;
    if (!b) return;
    live.append(...dlRow('State', b.connected ? statusMark('ok', `Connected (last report ${fmtAgo(b.last_sample_age_s)})`) : statusMark('optional', 'Not connected')));
    (b.instances || []).forEach((i) => live.append(...dlRow(`Browser profile${i.label ? `: ${i.label}` : ''}`, `reported ${fmtAgo(i.age_s)}`)));
  });
  return el('div', { class: 'stack-tight' },
    el('h3', null, 'Chrome extension'),
    el('p', { class: 'muted' }, 'Adds the site and page title of the active tab. Without it a Chrome window is recorded as "Chrome (unmatched)".'),
    dir
      ? el('p', null, 'Install: ', el('code', null, 'chrome://extensions'), ' → Developer mode → Load unpacked → ', el('code', { class: 'break' }, dir), ' ', copyButton('chrome://extensions', 'Copy page', { what: 'Copied chrome://extensions' }), ' ', copyButton(dir, 'Copy folder', { what: 'Folder path copied' }))
      : el('p', { class: 'muted' }, 'The installer has not recorded where the extension lives yet. Run ./install.sh, or load the chrome-extension folder from the project.'),
    live,
    el('p', { class: 'hint' }, 'The extension pairs itself from a file the daemon writes. These buttons are only a manual fallback for its options page; the token is never shown unless you press Show.'),
    el('div', { class: 'row gap' },
      el('button', { type: 'button', class: 'btn btn-small', onclick: async () => { const i = await connection(); if (i) copyText(i.url, 'Extension URL copied'); } }, icon('copy'), 'Copy extension URL'),
      el('button', { type: 'button', class: 'btn btn-small', onclick: async () => { const i = await connection(); if (i) copyText(i.token, 'Token copied'); } }, icon('copy'), 'Copy token'),
      showBtn),
    reveal);
}

function gnomeBlock() {
  const live = el('dl', { class: 'kv', 'aria-live': 'polite' });
  liveUpdaters.push((status) => {
    clear(live);
    const w = status?.tracker?.window_source;
    const row = (status?.setup || []).find((r) => r.id === 'window_source');
    if (!w) return;
    live.append(...dlRow('State', w.connected ? statusMark('ok', `Connected (last sample ${fmtAgo(w.last_sample_age_s)})`) : statusMark(row?.state === 'error' ? 'error' : 'todo', 'Not connected')));
    if (row && row.detail) live.append(...dlRow('Detail', shortText(row.detail)));
    if (!w.connected && row && row.action) live.append(...dlRow('What to do', shortText(row.action)));
  });
  return el('div', { class: 'stack-tight' },
    el('h3', null, 'GNOME extension (window collector)'),
    el('p', { class: 'muted' }, 'Reports which window has focus. GNOME Shell only discovers extensions when a session starts, so after installing you must log out and back in once.'),
    live);
}

function signalsBlock() {
  const live = el('dl', { class: 'kv', 'aria-live': 'polite' });
  liveUpdaters.push((status) => {
    clear(live);
    const t = status?.tracker;
    if (!t) return;
    const describe = (s) => (s && s.active ? statusMark('info', `In use by ${(s.apps || []).map((a) => a.name).join(', ') || 'an app'}`) : 'Not in use');
    live.append(...dlRow('Microphone', describe(t.mic)), ...dlRow('Camera', describe(t.camera)));
  });
  return el('div', { class: 'stack-tight' },
    el('h3', null, 'Microphone and camera'),
    el('p', { class: 'muted' }, 'Used only as evidence that a meeting is happening. Kiply reads which application holds the device, never audio or video.'),
    live);
}

let vscodeApplied = false; // "Set up VS Code" succeeded while this Settings page was open: its follow-up stays on screen

function vscodeBlock() {
  const box = el('div', { class: 'stack-tight', 'aria-live': 'polite' }, loading('Checking VS Code…'));
  async function load() {
    try {
      const v = await get('/api/integrations/vscode');
      if (!alive) return;
      clear(box);
      const done = v.configured || v.has_window_title;
      box.append(...[ // append() writes a null child as the text "null": leave the absent ones out
        el('p', null, done ? statusMark('ok', 'VS Code already shows the folder name in its window title.') : statusMark('todo', 'VS Code does not show the folder name in its window title yet.')),
        el('p', { class: 'muted' }, `Settings file: ${v.settings_path}`),
        done ? null : el('button', { type: 'button', class: 'btn', style: { alignSelf: 'flex-start' }, onclick: () => confirmApply(v) }, 'Set up VS Code…'),
        // window.title only fixes future samples: say where the time recorded before it can be assigned
        done && vscodeApplied ? el('div', { class: 'notice vscode-followup', role: 'note' }, icon('info'),
          el('p', null, 'Time already recorded in untitled VS Code windows stays unassigned as “VS Code · (none)”. To assign it, open the Assign view and search for “(none)”. ', el('a', { class: 'btn btn-small', href: '#/assign' }, 'Open the Assign view'))) : null].filter(Boolean));
    } catch (exc) {
      if (!alive) return;
      clear(box);
      box.append(el('p', null, statusMark('error', shortText(exc.message))), el('button', { type: 'button', class: 'btn btn-small', style: { alignSelf: 'flex-start' }, onclick: load }, 'Try again'));
    }
  }
  async function confirmApply(v) {
    const ok = await confirmDialog({
      title: 'Set up VS Code?',
      body: el('div', { class: 'stack' },
        el('p', null, 'Kiply will add only the missing window.title setting to your VS Code settings.json, keeping your comments and formatting. A timestamped backup is written next to the file, and an existing window.title is never overwritten.'),
        el('pre', { 'aria-label': 'Proposed change' }, v.diff_preview || JSON.stringify(v.proposed || {}, null, 2)),
        el('p', { class: 'muted' }, 'This only changes the titles of new windows. Time already recorded in untitled VS Code windows stays as it is, under “VS Code · (none)”.')),
      confirmLabel: 'Apply this change',
    });
    if (!ok) return;
    try {
      const r = await post('/api/integrations/vscode/apply', { confirm: true });
      vscodeApplied = true;
      toast(r && r.backup ? `VS Code set up. Backup: ${String(r.backup).split('/').pop()}` : 'VS Code set up.', { kind: 'success' });
      load();
    } catch (exc) {
      toast(exc.message, { kind: 'error' });
    }
  }
  load();
  return el('div', { class: 'stack-tight' },
    el('h3', null, 'VS Code'),
    el('p', { class: 'muted' }, 'A multi-root VS Code window does not say which repository you are in. Adding the folder name to the window title fixes that; nothing changes until you confirm.'),
    box);
}

/**
 * "Set up Claude Code": the daemon reads ~/.claude/settings.json and shows the exact change, but never writes it (its systemd
 * sandbox does not grant that file, on purpose: Claude Code runs what it names outside any sandbox). The change is made by
 * `kiply hook install` in a terminal, which shows the same change and asks first; `kiply hook uninstall` removes it.
 */
function claudeCodeBlock() {
  const box = el('div', { class: 'stack-tight', 'aria-live': 'polite' }, loading('Checking Claude Code…'));
  async function load() {
    try {
      const c = await get('/api/integrations/claude-code');
      if (!alive) return;
      clear(box);
      const state = c.installed
        ? statusMark('ok', 'The Claude Code hooks are installed: Claude Code sessions show on the Timeline.')
        : c.partial
          ? statusMark('todo', 'Some Kiply hooks in the Claude Code settings are missing or out of date.')
          : c.can_apply
            ? statusMark('optional', 'Claude Code sessions are not recorded.')
            : statusMark('optional', shortText(c.reason || 'The Claude Code settings could not be read.'));
      box.append(...[
        el('p', null, state),
        el('p', { class: 'muted' }, `Settings file: ${c.settings_path}`),
        c.last_event_age_s !== null && c.last_event_age_s !== undefined ? el('p', { class: 'muted' }, `Last event from Claude Code: ${fmtAgo(c.last_event_age_s)}`) : null,
        c.ignored ? el('p', { class: 'notice notice-warn' }, icon('alert'), el('span', null, 'Settings → Tracking → Ignore apps names Claude Code, so its events are not stored.')) : null,
        el('div', { class: 'row gap' }, ...[
          c.can_apply ? el('button', { type: 'button', class: 'btn', onclick: () => showCommand(c, 'install') }, 'Set up Claude Code…') : null,
          c.can_uninstall ? el('button', { type: 'button', class: 'btn btn-small', onclick: () => showCommand(c, 'uninstall') }, 'Remove…') : null,
          el('button', { type: 'button', class: 'btn btn-small', onclick: load }, 'Check again'),
        ].filter(Boolean)),
      ].filter(Boolean));
    } catch (exc) {
      if (!alive) return;
      clear(box);
      box.append(el('p', null, statusMark('error', shortText(exc.message))), el('button', { type: 'button', class: 'btn btn-small', style: { alignSelf: 'flex-start' }, onclick: load }, 'Try again'));
    }
  }
  async function showCommand(c, action) {
    const install = action === 'install';
    const command = install ? c.install_command : c.uninstall_command;
    const ok = await confirmDialog({
      title: install ? 'Set up Claude Code' : 'Remove the Claude Code hooks',
      body: el('div', { class: 'stack' },
        install
          ? el('p', null, 'Kiply adds one hook entry per Claude Code event to your Claude Code settings. Your own hooks stay as they are, in their order. The hook sends Kiply only the time, the event, the folder and a salted hash of the session id: never your prompts, the transcript or what the tools read or write.')
          : el('p', null, 'Kiply removes only its own “kiply hook” entries from your Claude Code settings. Your own hooks stay as they are. Sessions already recorded stay on the Timeline.'),
        install ? el('pre', { 'aria-label': 'Proposed change' }, c.diff_preview || '') : null,
        el('p', null, 'Kiply’s background service is not allowed to change that file (its sandbox protects it on purpose), so run this in a terminal. It shows this change again and asks before writing, and keeps a backup:'),
        el('p', null, el('code', { class: 'break' }, command)),
        c.reformats && install ? el('p', { class: 'muted' }, 'The file will be rewritten with 2-space indentation; its other settings do not change.') : null),
      confirmLabel: 'Copy the command',
    });
    if (ok) copyText(command, 'Command copied');
  }
  load();
  return el('div', { class: 'stack-tight' },
    el('h3', null, 'Claude Code'),
    el('p', { class: 'muted' }, 'Shows on the Timeline when Claude Code was working and in which project and branch, and offers it as evidence in suggestions. Informative only: it adds no time.'),
    box);
}

function integrationsSection() {
  return sectionCard('integrations', 'Integrations', 'Collectors and signals that feed the timeline.',
    el('div', { class: 'stack' }, gnomeBlock(), el('hr', { class: 'sep' }), chromeBlock(), el('hr', { class: 'sep' }), signalsBlock(), el('hr', { class: 'sep' }), vscodeBlock(), el('hr', { class: 'sep' }), claudeCodeBlock()));
}

// --------------------------------------------------------------------------- Data

// What the counts of a purge or scrub answer are called in the table (other keys: the name with spaces).
const COUNT_LABELS = { proposals: 'proposals from Claude', undo_log: 'undo records of new rules' };

function countsTable(resp) {
  const counts = extractCounts(resp);
  const entries = Object.entries(counts);
  if (!entries.length) return el('p', { class: 'muted' }, 'Nothing matched.');
  return el('div', { class: 'table-wrap' }, el('table', { class: 'table' }, el('tbody', null,
    entries.map(([k, v]) => el('tr', null, el('th', { scope: 'row' }, COUNT_LABELS[k] || k.replace(/_/g, ' ')), el('td', { class: 'num' }, String(v)))))));
}

function dataSection() {
  const paths = el('dl', { class: 'kv' });
  liveUpdaters.push((status) => {
    clear(paths);
    const p = status?.paths;
    if (!p) return;
    for (const [label, key] of [['Configuration', 'config_dir'], ['Data', 'data_dir'], ['Database', 'db']]) {
      if (p[key]) paths.append(...dlRow(label, el('span', { class: 'row gap' }, el('code', { class: 'break' }, p[key]), copyButton(p[key], 'Copy', { what: 'Path copied' }))));
    }
  });
  // export
  const today = todayStr();
  const exFrom = el('input', { type: 'date', value: addDays(today, -6), max: today });
  const exTo = el('input', { type: 'date', value: today, max: today });
  const exFmt = el('select', null, el('option', { value: 'csv' }, 'CSV (spreadsheet)'), el('option', { value: 'json' }, 'JSON'));
  const exportBtn = el('button', { type: 'button', class: 'btn', onclick: async () => {
    if (!exFrom.value || !exTo.value || exFrom.value > exTo.value) return toast('Choose a valid date range.', { kind: 'error' });
    exportBtn.disabled = true;
    try {
      const name = await downloadFile('/api/export', { from: exFrom.value, to: exTo.value, format: exFmt.value }, `kiply-${exFrom.value}_${exTo.value}.${exFmt.value}`);
      toast(`Saved ${name}.`, { kind: 'success' });
    } catch (exc) {
      toast(exc.message, { kind: 'error' });
    } finally {
      exportBtn.disabled = false;
    }
  } }, 'Download');
  // purge
  const yesterday = addDays(today, -1);
  const retention = Number(settings.tracking?.retention_days) || 180;
  const before = el('input', { type: 'date', max: yesterday, value: addDays(today, -retention) });
  const purgeOut = el('div', { class: 'stack-tight', role: 'status' });
  let previewed = null;
  const deleteBtn = el('button', { type: 'button', class: 'btn btn-danger', disabled: true }, 'Delete…');
  // a new day invalidates the preview (typing in a date field fires input, picking one change)
  const changed = () => { previewed = null; deleteBtn.disabled = true; clear(purgeOut); };
  before.addEventListener('input', changed);
  before.addEventListener('change', changed);
  const dryBtn = el('button', { type: 'button', class: 'btn', onclick: async () => {
    clear(purgeOut);
    // the day this preview is for, read once: the field can change while the daemon answers, and then the counts,
    // the label and what "Delete" deletes would describe different days
    const day = before.value;
    if (!day || day > yesterday) return purgeOut.append(statusMark('error', 'Choose a day up to yesterday.'));
    dryBtn.disabled = true;
    try {
      const r = await post('/api/maintenance/purge', { before: day, confirm: false });
      if (before.value !== day) return; // changed meanwhile: this preview is for a day no longer chosen
      previewed = day;
      deleteBtn.disabled = false;
      purgeOut.append(el('p', { class: 'strong' }, `Dry run: this is what deleting everything before ${fmtDay(day, { year: true })} would remove.`), countsTable(r));
      const lost = Number(r && r.unpushed_assigned_s);
      if (lost > 0) purgeOut.append(el('div', { class: 'notice notice-warn' }, icon('alert'), el('p', null, `${fmtDuration(lost)} of assigned time in that period has not been pushed to OpenProject yet and would be lost for good.`)));
      else purgeOut.append(el('p', { class: 'muted' }, 'No unpushed assigned time would be lost.'));
    } catch (exc) {
      purgeOut.append(statusMark('error', exc.message));
    } finally {
      dryBtn.disabled = false;
    }
  } }, 'Preview (dry run)');
  deleteBtn.addEventListener('click', async () => {
    const day = previewed; // exactly the day the preview showed
    if (!day) return;
    const ok = await confirmDialog({ title: `Delete data before ${fmtDay(day, { year: true })}?`, body: 'Detailed tracking data older than that day is deleted for good, then the database is compacted. Rules, manual assignments and the push ledger are kept. This cannot be undone.', confirmLabel: 'Delete data', danger: true });
    if (!ok || previewed !== day || before.value !== day) return;
    deleteBtn.disabled = true;
    try {
      const r = await post('/api/maintenance/purge', { before: day, confirm: true });
      clear(purgeOut);
      purgeOut.append(el('p', { class: 'strong' }, 'Deleted.'), countsTable(r));
      toast('Old data deleted.', { kind: 'success' });
      announceChange();
      previewed = null;
    } catch (exc) {
      purgeOut.append(statusMark('error', exc.message));
      deleteBtn.disabled = false;
    }
  });
  // scrub
  const match = el('input', { type: 'text', placeholder: 'Text to remove from stored titles and URLs', 'aria-label': 'Text to scrub', spellcheck: 'false', autocomplete: 'off' });
  const scrubOut = el('div', { role: 'status', class: 'stack-tight' });
  const scrubBtn = el('button', { type: 'button', class: 'btn btn-danger', onclick: async () => {
    clear(scrubOut);
    const text = match.value.trim();
    if (text.length < 3) return scrubOut.append(statusMark('error', 'Enter at least three characters.'));
    const ok = await confirmDialog({ title: 'Remove matching text?', body: el('div', null, el('p', null, 'Every stored window title and URL that contains "', el('bdi', null, text), '" is deleted.'), el('p', { class: 'muted' }, 'Time totals stay, only the text goes. This cannot be undone.')), confirmLabel: 'Remove matching rows', danger: true });
    if (!ok) return;
    try {
      const r = await post('/api/maintenance/scrub', { match: text, confirm: true });
      scrubOut.append(el('p', { class: 'strong' }, 'Done.'), countsTable(r));
      match.value = '';
    } catch (exc) {
      scrubOut.append(statusMark('error', exc.message));
    }
  } }, 'Remove matching rows');
  return sectionCard('data', 'Data', 'Everything Kiply stores lives on this computer.',
    el('div', { class: 'stack' },
      el('div', null, el('h3', null, 'Where it is stored'), paths),
      el('div', { class: 'stack-tight' }, el('h3', null, 'Export'), el('div', { class: 'row gap' }, field('From', exFrom), field('To', exTo), field('Format', exFmt), el('div', { style: { marginBottom: '14px' } }, exportBtn))),
      el('hr', { class: 'sep' }),
      el('div', { class: 'stack-tight' }, el('h3', null, 'Delete old data'),
        el('p', { class: 'muted' }, 'Deletes detailed tracking data before a day, so you can keep the database small. A dry run comes first.'),
        el('div', { class: 'row gap' }, field('Delete everything before', before), el('div', { style: { marginBottom: '14px' }, class: 'row gap' }, dryBtn, deleteBtn)), purgeOut),
      el('hr', { class: 'sep' }),
      el('div', { class: 'stack-tight' }, el('h3', null, 'Remove a piece of text'),
        el('p', { class: 'muted' }, 'If something sensitive ended up in a title or URL, remove every stored occurrence.'),
        el('div', { class: 'row gap' }, el('div', { class: 'grow' }, match), scrubBtn), scrubOut)));
}

// --------------------------------------------------------------------------- the view

const SECTIONS = [
  ['openproject', 'OpenProject', openProjectSection],
  ['tracking', 'Tracking', trackingSection],
  ['meetings', 'Meetings', meetingsSection],
  ['push', 'Push rules', pushSection],
  ['notifications', 'Notifications', notificationsSection],
  ['git', 'Git', gitSection],
  ['screenshots', 'Screenshots', screenshotsSection],
  ['claude', 'Claude', claudeSection],
  ['integrations', 'Integrations', integrationsSection],
  ['appearance', 'Appearance', appearanceSection],
  ['data', 'Data', dataSection],
];

let content = null;

function build() {
  if (!content) return;
  const y = window.scrollY;
  liveUpdaters.length = 0;
  clear(content);
  const nav = el('div', { class: 'settings-nav', role: 'navigation', 'aria-label': 'Settings sections' },
    SECTIONS.map(([id, label]) => el('a', { href: '#/settings', onclick: (e) => { e.preventDefault(); document.getElementById(`sec-${id}`)?.scrollIntoView({ block: 'start' }); } }, label)));
  const grid = el('div', { class: 'section-grid' });
  for (const [, , make] of SECTIONS) grid.append(make());
  content.append(nav, grid);
  if (latestStatus) liveUpdaters.forEach((fn) => fn(latestStatus));
  window.scrollTo(0, y);
}

function rebuild() {
  build();
}

export default {
  id: 'settings',
  title: 'Settings',
  async render(container, params) {
    root = container;
    alive = true;
    content = el('div', null, loading('Loading settings…'));
    container.append(
      el('div', { class: 'view-head' }, el('div', null, el('h1', null, 'Settings'), el('p', { class: 'view-sub' }, 'Everything stays on this computer. The OpenProject key is write-only.'))),
      content);
    try {
      settings = await fetchSettings();
    } catch (exc) {
      if (!alive) return;
      clear(content);
      content.append(errorPanel(exc, () => { clear(root); this.destroy(); this.render(root); }));
      return;
    }
    if (!alive) return;
    build();
    // #/settings/<section> (the Finish-setup card links here): only a name of one of our own sections is followed
    const wanted = params && Array.isArray(params.sub) ? params.sub[0] : null;
    if (SECTIONS.some(([id]) => id === wanted)) document.getElementById(`sec-${wanted}`)?.scrollIntoView({ block: 'start' });
    unsubStatus = onStatus((status) => {
      latestStatus = status;
      liveUpdaters.forEach((fn) => fn(status));
    });
  },
  destroy() {
    alive = false;
    vscodeApplied = false;
    if (unsubStatus) unsubStatus();
    unsubStatus = null;
    liveUpdaters.length = 0;
    content = null;
    titlesBox = null;
    root = null;
  },
};
