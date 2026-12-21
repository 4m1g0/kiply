// Clause helpers shared by the Rules view and the assign dialog.
//
// A clause is {facet: matcher}; a matcher is a string (case-insensitive equality) or {op, value}. A rule
// holds a list of clauses (OR). The limits below mirror SPEC section 3 so that mistakes are caught before
// the request; the daemon stays the authority and validates again.

import { el, clear, icon, field, uid } from './ui.js';

export const FACETS = [
  'app', 'track', 'project', 'domain', 'chat', 'channel', 'cwd', 'wm_class', 'pwa', 'section', 'meeting_app',
  'branch', 'team', 'repo_path', 'host', 'browser_label', 'url', 'file', 'page_title', 'title', 'meeting', 'command',
  'app_id', 'profile', 'remote', 'subject', 'to',
];
export const OPS = ['equals', 'prefix', 'contains', 'glob'];
export const LIMITS = { clauses: 20, conditions: 8, value: 200, minPattern: 2 };

const FACET_LABEL = {
  app: 'App', track: 'Track', project: 'Project', domain: 'Site', chat: 'Teams chat', channel: 'Teams channel', cwd: 'Terminal folder',
  wm_class: 'Window class', pwa: 'PWA', section: 'Section', meeting_app: 'Meeting app', branch: 'Git branch', team: 'Teams team',
  repo_path: 'Repository', host: 'Host', browser_label: 'Browser profile', url: 'Page URL', file: 'File', page_title: 'Page title',
  title: 'Window title', meeting: 'Meeting title', command: 'Command', app_id: 'Application id', profile: 'Profile', remote: 'Remote host',
  subject: 'Mail subject', to: 'Mail recipients',
};
const APP_NAME = {
  vscode: 'VS Code', ide: 'IDE', chrome: 'Chrome', firefox: 'Firefox', teams: 'Teams', outlook: 'Outlook', gmail: 'Gmail', thunderbird: 'Thunderbird',
  evolution: 'Evolution', geary: 'Geary', terminal: 'Terminal', other: 'Other app', private: 'Private', meeting: 'Meeting', files: 'Files',
};
const OP_TEXT = { equals: 'is', prefix: 'starts with', contains: 'contains', glob: 'matches' };

export const facetLabel = (f) => FACET_LABEL[f] || f;

export function matcherOf(m) {
  if (typeof m === 'string') return { op: 'equals', value: m };
  if (m && typeof m === 'object') return { op: String(m.op || 'equals'), value: String(m.value ?? '') };
  return { op: 'equals', value: String(m ?? '') };
}

/** equals is stored as a bare string (what the classifier itself produces), other operators as objects. */
export function normalizeMatcher(op, value) {
  return op === 'equals' ? value : { op, value };
}

export function describeCondition(facet, matcher) {
  const m = matcherOf(matcher);
  if (facet === 'app') return APP_NAME[m.value.toLowerCase()] || m.value;
  return `${facetLabel(facet).toLowerCase()} ${OP_TEXT[m.op] || m.op} "${m.value}"`;
}

/** "VS Code, project is "atlas"". The app comes first, as it does in every label the UI shows. */
export function describeClause(clause) {
  const entries = Object.entries(clause || {});
  entries.sort(([a], [b]) => (a === 'app' ? -1 : b === 'app' ? 1 : 0));
  return entries.map(([f, m]) => describeCondition(f, m)).join(', ') || '(matches nothing specific)';
}

export function describeClauses(clauses) {
  return (clauses || []).map(describeClause).join('  or  ');
}

/** Chips for a rules table cell; alternatives are separated by a visible "or". */
export function clauseNodes(clauses) {
  const out = [];
  (clauses || []).forEach((c, i) => {
    if (i) out.push(el('span', { class: 'clause-or' }, 'or'));
    out.push(el('span', { class: 'clause-chip' }, describeClause(c)));
  });
  return out;
}

function canon(clause) {
  const out = {};
  for (const key of Object.keys(clause || {}).sort()) {
    const m = matcherOf(clause[key]);
    out[key] = { op: m.op, value: m.value.toLowerCase() };
  }
  return out;
}

export function clausesEqual(a, b) {
  const norm = (list) => JSON.stringify((list || []).map(canon).map((c) => JSON.stringify(c)).sort());
  return norm(a) === norm(b);
}

/** @returns {string|null} a human message for the first problem, else null */
export function validateClauses(clauses) {
  if (!Array.isArray(clauses) || clauses.length === 0) return 'Add at least one match.';
  if (clauses.length > LIMITS.clauses) return `A rule can have at most ${LIMITS.clauses} alternatives.`;
  for (const clause of clauses) {
    const keys = Object.keys(clause || {});
    if (keys.length === 0) return 'Every match needs at least one condition.';
    if (keys.length > LIMITS.conditions) return `A match can have at most ${LIMITS.conditions} conditions.`;
    for (const key of keys) {
      if (!FACETS.includes(key)) return `Unknown field "${key}".`;
      const m = matcherOf(clause[key]);
      if (!OPS.includes(m.op)) return `Unknown operator "${m.op}".`;
      if (!m.value.trim()) return `The value for ${facetLabel(key).toLowerCase()} cannot be empty.`;
      if (m.value.length > LIMITS.value) return `Values are limited to ${LIMITS.value} characters.`;
      if ((m.op === 'contains' || m.op === 'glob') && m.value.trim().length < LIMITS.minPattern) {
        return `"contains" and "matches" values need at least ${LIMITS.minPattern} characters.`;
      }
    }
  }
  return null;
}

/**
 * Editor for a list of clauses. Rows are kept in a plain model and re-rendered on structural changes only,
 * so typing never loses focus.
 * @returns {{node: HTMLElement, get: () => object[], set: (c: object[]) => void}}
 */
export function createClauseEditor(initial = [], { onChange } = {}) {
  let model = [];
  const root = el('div', { class: 'clause-editor' });
  const errorLine = el('p', { class: 'hint', role: 'alert' });

  const toModel = (clauses) =>
    (clauses || []).map((c) => Object.entries(c).map(([facet, m]) => ({ facet, ...matcherOf(m) })));
  const changed = () => {
    errorLine.textContent = ''; // the message was about an earlier state of the form
    if (onChange) onChange(get());
  };
  const inputs = new Map(); // "match:condition" -> the value input, so a problem can take the focus

  function get() {
    const out = [];
    for (const rows of model) {
      const clause = {};
      for (const r of rows) {
        if (!r.facet || (r.value ?? '') === '') continue;
        clause[r.facet] = normalizeMatcher(r.op, r.value);
      }
      if (Object.keys(clause).length) out.push(clause);
    }
    return out;
  }

  /**
   * A match with some conditions filled and another left blank. get() leaves the blank one out, which would save a broader rule
   * than the form shows (every VS Code window instead of one project), so the caller has to stop and ask.
   * @returns {{message: string, match: number, condition: number}|null}
   */
  function incomplete() {
    for (let ci = 0; ci < model.length; ci += 1) {
      const rows = model[ci];
      const blank = rows.findIndex((r) => !String(r.value ?? '').trim());
      if (blank !== -1 && rows.some((r) => String(r.value ?? '').trim())) {
        return { message: `Fill in or remove the empty condition${model.length > 1 ? ` in match ${ci + 1}` : ''}.`, match: ci, condition: blank };
      }
    }
    return null;
  }

  function render() {
    clear(root);
    inputs.clear();
    model.forEach((rows, ci) => {
      const box = el('div', { class: 'clause-box', role: 'group', 'aria-label': `Match ${ci + 1}` });
      box.append(el('div', { class: 'row between', style: { marginBottom: '8px' } }, el('strong', null, model.length > 1 ? `Match ${ci + 1}${ci ? ' (or)' : ''}` : 'Match'),
        model.length > 1 ? el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => { model.splice(ci, 1); render(); changed(); } }, icon('trash'), 'Remove') : null));
      rows.forEach((r, ri) => {
        const idf = uid('cf');
        const facetSel = el('select', { 'aria-label': 'Field', onchange: (e) => { r.facet = e.target.value; changed(); } },
          FACETS.map((f) => el('option', { value: f, selected: f === r.facet }, facetLabel(f))));
        const opSel = el('select', { 'aria-label': 'Operator', onchange: (e) => { r.op = e.target.value; changed(); } },
          OPS.map((o) => el('option', { value: o, selected: o === r.op }, OP_TEXT[o])));
        const valueInput = el('input', { type: 'text', id: idf, 'aria-label': 'Value', maxlength: LIMITS.value, value: r.value, placeholder: 'value', oninput: (e) => { r.value = e.target.value; changed(); } });
        const rm = el('button', { type: 'button', class: 'icon-btn', 'aria-label': 'Remove condition', onclick: () => { rows.splice(ri, 1); if (!rows.length) model.splice(ci, 1); render(); changed(); } }, icon('x'));
        inputs.set(`${ci}:${ri}`, valueInput);
        box.append(el('div', { class: 'cond-row' }, facetSel, opSel, valueInput, rm));
      });
      if (rows.length < LIMITS.conditions) {
        box.append(el('button', { type: 'button', class: 'btn btn-small', onclick: () => { rows.push({ facet: 'title', op: 'contains', value: '' }); render(); changed(); } }, icon('plus'), 'Add condition'));
      }
      root.append(box);
    });
    if (model.length < LIMITS.clauses) {
      root.append(el('button', { type: 'button', class: 'btn btn-small', onclick: () => { model.push([{ facet: 'app', op: 'equals', value: '' }]); render(); changed(); } }, icon('plus'), 'Add alternative match (or)'));
    }
    root.append(el('p', { class: 'hint' }, 'All conditions of a match must hold; any one match is enough. Text matching ignores case. "matches" accepts * and ? wildcards. Regular expressions are not supported on purpose.'), errorLine);
  }

  function set(clauses) {
    model = toModel(clauses);
    if (!model.length) model = [[{ facet: 'app', op: 'equals', value: '' }]];
    render();
  }
  set(initial);
  return {
    node: root,
    get,
    set,
    incomplete,
    showError(message) { errorLine.textContent = message || ''; },
    focusCondition(match, condition) {
      const input = inputs.get(`${match}:${condition}`);
      if (input) input.focus();
    },
    labelled: (label) => field(label, root, { wide: true }),
  };
}
