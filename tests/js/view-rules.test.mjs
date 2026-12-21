// Rules view: the `#/rules?edit=<id>` deep link used by the timeline's "Edit rule #id" link.
// Run: node --test tests/js/view-rules.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const R = await import('../../kiply/web/views/rules.js');

const rule = (id, name, extra = {}) => ({
  id, name, enabled: true, action: 'assign', priority: 0, activity_id: null, comment: null, applies_from: null, applies_until: null,
  origin: 'manual', wp: { id: 4217, key: 'APEX-17', subject: 'Add CSV export to reports', project_name: 'Apex Platform' },
  clauses: [{ app: 'vscode', project: 'atlas' }], stats: { seconds_30d: 3600, last_matched_ts: null }, warnings: [], ...extra,
});

const LIST = { rules: [rule(3, 'Atlas work'), rule(7, 'Harbor work', { clauses: [{ app: 'vscode', project: 'harbor' }] })] };

async function mount(params, routes = {}) {
  resetBody();
  const calls = installFetch({ 'GET /api/rules': () => LIST, 'GET /api/op/activities': () => ({ activities: [] }), ...routes });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await R.default.render(container, params);
  return { container, calls };
}

const dialogs = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');

test('ruleToEdit accepts only a plain whole-number id', () => {
  assert.deepEqual(R.ruleToEdit(LIST.rules, { edit: '7' }), { id: 7, rule: LIST.rules[1] });
  assert.deepEqual(R.ruleToEdit(LIST.rules, { edit: '99' }), { id: 99, rule: null });
  for (const bad of [undefined, '', 'x', '7x', '-7', '7.5', '0x7', ' 7', '7 ', '1e3', '9999999999999999999999', ['7']]) {
    assert.deepEqual(R.ruleToEdit(LIST.rules, { edit: bad }), { id: null, rule: null }, String(bad));
  }
  assert.deepEqual(R.ruleToEdit(LIST.rules, undefined), { id: null, rule: null });
  assert.deepEqual(R.ruleToEdit(undefined, { edit: '7' }), { id: 7, rule: null });
});

test('#/rules?edit=<id> opens that rule in the editor once the list has loaded', async () => {
  const { container } = await mount({ edit: '7', sub: [] });
  try {
    const open = dialogs();
    assert.equal(open.length, 1, 'one editor dialog');
    assert.match(open[0].textContent, /Edit rule: Harbor work/);
    assert.ok(container.textContent.includes('Atlas work'), 'the list is rendered behind it');
  } finally {
    R.default.destroy();
  }
});

test('without the parameter no dialog opens', async () => {
  const { container } = await mount({ sub: [] });
  try {
    assert.equal(dialogs().length, 0);
    assert.ok(container.textContent.includes('Harbor work'));
  } finally {
    R.default.destroy();
  }
});

test('an unknown id opens nothing, says so, and does not break the view', async () => {
  const { container } = await mount({ edit: '99', sub: [] });
  try {
    assert.equal(dialogs().length, 0);
    assert.ok(container.textContent.includes('Atlas work'));
    const toasts = findAll(globalThis.document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast'));
    assert.equal(toasts.length, 1);
    assert.match(toasts[0].textContent, /Rule #99 no longer exists/);
    findAll(toasts[0], (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification')[0].click(); // clears its timer
  } finally {
    R.default.destroy();
  }
});

test('a hostile edit parameter opens nothing', async () => {
  const { container } = await mount({ edit: '7<img src=x onerror=alert(1)>', sub: [] });
  try {
    assert.equal(dialogs().length, 0);
    assert.equal(findAll(container, (n) => n.tagName === 'IMG').length, 0);
  } finally {
    R.default.destroy();
  }
});

// Found in the browser: the "Name" header said aria-sort="descending" (and showed a down arrow) while the rows ran A to Z.
test('sortDirection names the order of each column, not the internal direction flag', () => {
  assert.equal(R.sortDirection('seconds', 1), 'descending');
  assert.equal(R.sortDirection('seconds', -1), 'ascending');
  assert.equal(R.sortDirection('updated', 1), 'descending');
  assert.equal(R.sortDirection('name', 1), 'ascending');
  assert.equal(R.sortDirection('name', -1), 'descending');
  assert.equal(R.sortDirection('target', 1), 'ascending');
});

test('the Name header announces ascending on the first click and flips on the second, matching the rows', async () => {
  const { container } = await mount({ sub: [] });
  try {
    const th = (label) => findAll(container, (n) => n.tagName === 'TH' && n.textContent.trim().startsWith(label))[0];
    const names = () => findAll(container, (n) => n.tagName === 'TD' && n.getAttribute('data-label') === 'Name').map((n) => n.textContent.trim());
    const press = (label) => findAll(th(label), (n) => n.tagName === 'BUTTON')[0].click();
    assert.equal(th('Last 30 days').getAttribute('aria-sort'), 'descending');
    press('Name');
    assert.deepEqual(names(), ['Atlas work', 'Harbor work']);
    assert.equal(th('Name').getAttribute('aria-sort'), 'ascending');
    press('Name');
    assert.deepEqual(names(), ['Harbor work', 'Atlas work']);
    assert.equal(th('Name').getAttribute('aria-sort'), 'descending');
    assert.equal(th('Target').getAttribute('aria-sort'), 'none');
  } finally {
    R.default.destroy();
  }
});

// Found in the browser with a rule named "... \u202e evil end": the unterminated override reordered the words after the name
// ("will stop matching." read as ".gnihctam pots lliw"). The name is isolated inside the sentence now.
const OPEN_OVERRIDE = 'evil \u202e name';
const hostileList = { rules: [rule(5, OPEN_OVERRIDE)] };
const toastsOf = () => findAll(globalThis.document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast'));

test('the delete confirmation isolates the rule name so an open bidi override cannot reorder the sentence', async () => {
  const { container } = await mount({ sub: [] }, { 'GET /api/rules': () => hostileList });
  try {
    findAll(container, (n) => n.tagName === 'BUTTON' && (n.getAttribute('aria-label') || '').startsWith('Delete rule'))[0].click();
    const open = dialogs();
    assert.equal(open.length, 1);
    assert.ok(open[0].textContent.includes(`"\u2068${OPEN_OVERRIDE}\u2069" will stop matching.`), open[0].textContent);
    findAll(open[0], (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Cancel')[0].click();
  } finally {
    R.default.destroy();
  }
});

test('toasts that name a rule isolate the name from the full stop after it', async () => {
  const { container } = await mount({ sub: [] }, { 'GET /api/rules': () => hostileList, 'PUT /api/rules/5': () => ({ rule: hostileList.rules[0] }) });
  try {
    const box = findAll(container, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'checkbox')[0];
    box.checked = false;
    box.dispatchEvent(fakeEvent('change'));
    await new Promise((r) => setTimeout(r, 30));
    const t = toastsOf();
    assert.equal(t.length, 1);
    assert.ok(t[0].textContent.includes(`Rule disabled: \u2068${OPEN_OVERRIDE}\u2069.`), t[0].textContent);
    findAll(t[0], (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification')[0].click();
  } finally {
    R.default.destroy();
  }
});

// Found in the browser: a blank extra condition was dropped without a word (the rule became broader than the form), and the message
// of a refused clause stayed on screen after the clause had been corrected, next to the unrelated message that was true now.
const PICKER_ROUTES = { 'GET /api/op/work-packages': () => ({ work_packages: [] }) };
const byLabel = (root, label) => findAll(root, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === label);
const typeInto = (input, value) => { input.value = value; input.dispatchEvent(fakeEvent('input')); };
const pressButton = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === text)[0].click();
const alertTexts = (root) => findAll(root, (n) => n.getAttribute('role') === 'alert').map((n) => n.textContent.trim()).filter(Boolean);

test('saving a new rule with a blank extra condition is refused with a message and sends nothing', async () => {
  const { container, calls } = await mount({ sub: [] }, PICKER_ROUTES);
  try {
    pressButton(container, 'Add rule');
    const dlg = dialogs()[0];
    assert.ok(dlg.textContent.includes('Apply this rule from') && !dlg.textContent.includes('Apply this change from'), 'a new rule is not "a change"');
    typeInto(byLabel(dlg, 'Value')[0], 'vscode');
    pressButton(dlg, 'Add condition');
    assert.equal(byLabel(dlg, 'Value').length, 2, 'the blank second condition is there');
    findAll(dlg, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(alertTexts(dlg), ['Fill in or remove the empty condition.'], 'one message, and it is about the blank condition');
    assert.equal(calls.filter((c) => c.method === 'POST' && c.path === '/api/rules').length, 0, 'nothing was created');
    // correcting the form clears the message
    typeInto(byLabel(dlg, 'Value')[1], 'atlas');
    assert.deepEqual(alertTexts(dlg), [], 'the old message is gone once the form changes');
    findAll(dlg, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Cancel')[0].click();
  } finally {
    R.default.destroy();
  }
});

test('a refused clause is reported once, next to the fields, and not repeated at the bottom', async () => {
  const { container } = await mount({ sub: [] }, PICKER_ROUTES);
  try {
    pressButton(container, 'Add rule');
    const dlg = dialogs()[0];
    findAll(dlg, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(alertTexts(dlg), ['Add at least one match.']);
    findAll(dlg, (n) => n.tagName === 'BUTTON' && n.textContent.trim() === 'Cancel')[0].click();
  } finally {
    R.default.destroy();
  }
});

test('the list reloads when another view announces a stored change (kiply:changed), and stops listening once destroyed', async () => {
  const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
  const listCalls = (calls) => calls.filter((c) => c.method === 'GET' && c.path === '/api/rules').length;
  const { calls } = await mount({ sub: [] });
  try {
    assert.equal(listCalls(calls), 1);
    globalThis.document.dispatchEvent(fakeEvent('kiply:changed'));
    await tick();
    assert.equal(listCalls(calls), 2, 'an assign or undo elsewhere refreshes the rules list');
  } finally {
    R.default.destroy();
  }
  globalThis.document.dispatchEvent(fakeEvent('kiply:changed'));
  await tick();
  assert.equal(listCalls(calls), 2, 'destroyed: no more reloads');
});
