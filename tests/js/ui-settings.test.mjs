// Pure helpers of the Settings, Setup and Rules views, the work-package picker, the assign dialog and the shell.
// Run: node --test tests/js/ui-settings.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { installDom } from './ui-dom-stub.mjs';

const dom = installDom();
test.after(() => dom.restore());
const S = await import('../../kiply/web/views/settings.js');
const SU = await import('../../kiply/web/views/setup.js');
const R = await import('../../kiply/web/views/rules.js');
const W = await import('../../kiply/web/wp_picker.js');
const A = await import('../../kiply/web/assign_dialog.js');
const SH = await import('../../kiply/web/shell_logic.js');

// --- settings -------------------------------------------------------------------------------------------------

test('getPath and setPath walk dotted paths without inventing or clobbering anything', () => {
  const o = { a: { b: { c: 1 } }, list: [1, 2], n: null };
  assert.equal(S.getPath(o, 'a.b.c'), 1);
  assert.deepEqual(S.getPath(o, 'a.b'), { c: 1 });
  assert.equal(S.getPath(o, 'a.x.c'), undefined);
  assert.equal(S.getPath(o, 'n.x'), undefined);
  assert.equal(S.getPath(null, 'a'), undefined);
  assert.equal(S.getPath(o, 'list.length'), 2, 'arrays are objects too');
  S.setPath(o, 'a.b.d', 2);
  S.setPath(o, 'x.y.z', 3);
  S.setPath(o, 'n.k', 4);
  assert.deepEqual(o.a.b, { c: 1, d: 2 });
  assert.deepEqual(o.x, { y: { z: 3 } });
  assert.deepEqual(o.n, { k: 4 }, 'a null in the way is replaced');
});

test('safetyChanges lists exactly the weakenings that need a confirmation', () => {
  const cur = { push: { allow_weekends: false, max_hours_per_day: 8.5 }, openproject: { allowed_project_ids: [100, 200] } };
  assert.deepEqual(S.safetyChanges({}, cur), []);
  assert.deepEqual(S.safetyChanges({ push: { allow_weekends: false } }, cur), []);
  assert.equal(S.safetyChanges({ push: { allow_weekends: true } }, cur).length, 1);
  assert.deepEqual(S.safetyChanges({ push: { allow_weekends: true } }, { push: { allow_weekends: true } }), [], 'already allowed: nothing new');
  assert.equal(S.safetyChanges({ push: { max_hours_per_day: 9 } }, cur).length, 1);
  assert.match(S.safetyChanges({ push: { max_hours_per_day: 9 } }, cur)[0], /9 h.*8\.5 h/);
  assert.deepEqual(S.safetyChanges({ push: { max_hours_per_day: 8.5 } }, cur), []);
  assert.deepEqual(S.safetyChanges({ push: { max_hours_per_day: 8 } }, cur), [], 'lowering the cap is always fine');
  assert.deepEqual(S.safetyChanges({ push: { max_hours_per_day: 10 } }, { push: { max_hours_per_day: 12 } }), [], 'not higher than the current value');
  assert.equal(S.safetyChanges({ push: { max_hours_per_day: 10 } }, { push: {} }).length, 1);
  assert.deepEqual(S.safetyChanges({ openproject: { allowed_project_ids: [200, 100] } }, cur), [], 'the same set in another order is not a change');
  const widened = S.safetyChanges({ openproject: { allowed_project_ids: [100, 200, 300] } }, cur);
  assert.equal(widened.length, 1);
  assert.match(widened[0], /100, 200, 300/);
  assert.equal(S.safetyChanges({ openproject: { allowed_project_ids: [100] } }, cur).length, 1, 'narrowing the scope is also confirmed');
  const all = S.safetyChanges({ push: { allow_weekends: true, max_hours_per_day: 12 }, openproject: { allowed_project_ids: [1] } }, cur);
  assert.equal(all.length, 3);
});

test('letting Claude read the activity is confirmed once, and turning it off or leaving it on is not', () => {
  const off = { mcp: { enabled: false, exclude_apps: [] } };
  const on = S.safetyChanges({ mcp: { enabled: true } }, off);
  assert.equal(on.length, 1);
  assert.match(on[0], /Claude.*Anthropic.*only propose/);
  assert.deepEqual(S.safetyChanges({ mcp: { enabled: true } }, { mcp: { enabled: true } }), []);
  assert.deepEqual(S.safetyChanges({ mcp: { enabled: false } }, { mcp: { enabled: true } }), []);
  assert.deepEqual(S.safetyChanges({ mcp: { exclude_apps: ['slack'] } }, off), [], 'hiding more apps only narrows what Claude sees');
  assert.equal(S.safetyChanges({ mcp: { enabled: true } }, {}).length, 1);
});

test('scrubCandidates offers only strings that were just added to an ignore or redaction list', () => {
  const before = { tracking: { ignore_apps: ['keepassxc'], ignore_domains: ['bitwarden.com'], no_title_apps: ['outlook'], no_title_domains: [], redact_title_globs: ['*old secret*'] } };
  const out = S.scrubCandidates(before, { tracking: { ignore_apps: ['keepassxc', 'Signal'], ignore_domains: ['bitwarden.com', 'bank.example'], no_title_apps: ['outlook'], redact_title_globs: ['*old secret*', '*payroll 2026*'] } });
  assert.deepEqual(out.map((o) => o.match).sort(), ['Signal', 'bank.example', 'payroll 2026']);
  assert.ok(out.every((o) => o.label));
  assert.deepEqual(S.scrubCandidates(before, { tracking: { ignore_apps: ['keepassxc'] } }), [], 'nothing added');
  assert.deepEqual(S.scrubCandidates(before, {}), []);
  assert.deepEqual(S.scrubCandidates(before, { tracking: { ignore_apps: ['ab'] } }), [], 'shorter than 3 characters would scrub far too much');
  assert.deepEqual(S.scrubCandidates(before, { tracking: { redact_title_globs: ['*a*?'] } }), [], 'a glob with no literal run of 3 characters is skipped');
  assert.equal(S.scrubCandidates({}, { tracking: { ignore_apps: ['Signal', 'signal'] } }).length, 1, 'case-insensitive de-duplication');
  assert.deepEqual(S.scrubCandidates({}, { tracking: { redact_title_globs: ['*salary review*'] } }).map((o) => o.match), ['salary review']);
});

test('extractCounts accepts the plausible spellings of a purge answer and drops the rest', () => {
  assert.deepEqual(S.extractCounts({ ok: true, counts: { segments: 4, window_spans: 9 } }), { segments: 4, window_spans: 9 });
  assert.deepEqual(S.extractCounts({ deleted: { segments: 1, bad: 'x', nan: NaN } }), { segments: 1 });
  assert.deepEqual(S.extractCounts({ segments: 2, unpushed_assigned_s: 300, server_ts: 5, note: 'x' }), { segments: 2 });
  assert.deepEqual(S.extractCounts(null), {});
  assert.deepEqual(S.extractCounts('x'), {});
  assert.deepEqual(S.extractCounts({}), {});
});

test('parseIntList parses ids separated by spaces, commas or semicolons and refuses anything else', () => {
  assert.deepEqual(S.parseIntList('100, 200 300;12'), [100, 200, 300, 12]);
  assert.deepEqual(S.parseIntList(''), []);
  assert.deepEqual(S.parseIntList(null), []);
  assert.equal(S.parseIntList('100, abc'), null);
  assert.equal(S.parseIntList('1.5'), null);
  assert.equal(S.parseIntList('-3'), null);
  assert.equal(S.parseIntList('0x10'), null);
});

test('DEFAULT_LISTS only holds arrays and the PWA map', () => {
  for (const [key, value] of Object.entries(S.DEFAULT_LISTS)) {
    if (key === 'tracking.pwa_apps') assert.ok(value && typeof value === 'object' && !Array.isArray(value));
    else assert.ok(Array.isArray(value) && value.every((v) => typeof v === 'string'), key);
  }
});

// --- setup ---------------------------------------------------------------------------------------------------

test('extractCopyables finds commands, chrome pages and absolute paths, once each', () => {
  assert.deepEqual(SU.extractCopyables('Run `systemctl --user restart kiply` now'), ['systemctl --user restart kiply']);
  assert.deepEqual(SU.extractCopyables('Open chrome://extensions then load /home/me/kiply/chrome-extension'), ['chrome://extensions', '/home/me/kiply/chrome-extension']);
  assert.deepEqual(SU.extractCopyables('see ~/.config/kiply/extension.json and ~/.config/kiply/extension.json'), ['~/.config/kiply/extension.json']);
  assert.deepEqual(SU.extractCopyables('visit https://wiki.example/a/b/c'), [], 'a URL path is not a file path');
  assert.deepEqual(SU.extractCopyables('Settings → OpenProject'), []);
  assert.deepEqual(SU.extractCopyables('a/b'), [], 'a relative two-part path is not offered');
  assert.deepEqual(SU.extractCopyables(null), []);
  assert.deepEqual(SU.extractCopyables(undefined), []);
});

test('setupState: complete only when both required rows are ok', () => {
  const row = (id, state) => ({ id, state });
  const ok = SU.setupState({ setup: [row('daemon', 'ok'), row('window_source', 'ok'), row('openproject', 'ok'), row('browser_source', 'optional')] });
  assert.equal(ok.complete, true);
  assert.equal(ok.unknown, false);
  assert.equal(SU.setupState({ setup: [row('window_source', 'ok'), row('openproject', 'todo')] }).complete, false);
  assert.equal(SU.setupState({ setup: [row('window_source', 'ok')] }).complete, false, 'a required row that is missing is not complete');
  assert.equal(SU.setupState({ setup: [row('browser_source', 'ok')] }).complete, false);
  assert.equal(SU.setupState({ setup: [] }).complete, false);
  assert.equal(SU.setupState({}).rows.length, 0);
  const unknown = SU.setupState(null, new Error('down'));
  assert.equal(unknown.unknown, true);
  assert.equal(unknown.complete, false);
});

// --- rules ---------------------------------------------------------------------------------------------------

test('targetText and appliesText', () => {
  assert.equal(R.targetText({ action: 'ignore' }), 'Ignore');
  assert.equal(R.targetText({ action: 'assign', wp: { id: 1234, key: 'APEX-17', subject: 'Show it' } }), 'APEX-17 Show it');
  assert.equal(R.targetText({ action: 'assign', wp: { id: 7, subject: 'No key' } }), '#7 No key');
  assert.equal(R.targetText({ action: 'assign', wp: { id: 7 } }), '#7');
  assert.equal(R.targetText({ action: 'assign' }), '(no work package)');
  assert.equal(R.appliesText({}), 'all history');
  assert.equal(R.appliesText({ applies_from: '2026-11-30' }), 'from Mon 30 Nov 2026');
  assert.equal(R.appliesText({ applies_until: '2026-12-03' }), 'until Thu 3 Dec 2026');
  assert.equal(R.appliesText({ applies_from: '2026-11-30', applies_until: '2026-12-03' }), 'Mon 30 Nov 2026 to Thu 3 Dec 2026');
});

test('isSemanticChange: target, action or matchers close the old rule; name, switch and comment do not', () => {
  const base = { action: 'assign', wp: { id: 1 }, clauses: [{ app: 'vscode', project: 'atlas' }], name: 'n', enabled: true, comment: null };
  assert.equal(R.isSemanticChange(null, base), false, 'a new rule is not a change');
  assert.equal(R.isSemanticChange(base, { ...base, name: 'other', enabled: false, comment: 'c', priority: 5 }), false);
  assert.equal(R.isSemanticChange(base, { ...base, wp: { id: 2 } }), true);
  assert.equal(R.isSemanticChange(base, { ...base, action: 'ignore', wp: null }), true);
  assert.equal(R.isSemanticChange(base, { ...base, clauses: [{ app: 'vscode', project: 'harbor' }] }), true);
  assert.equal(R.isSemanticChange(base, { ...base, clauses: [{ project: 'ATLAS', app: 'VSCode' }] }), false, 'same matchers in another spelling');
  assert.equal(R.isSemanticChange({ ...base, wp: null }, { ...base, wp: null }), false);
});

test('recreateBody carries every field the daemon accepts on create, and nothing else', () => {
  const rule = { id: 9, name: 'N', enabled: false, action: 'assign', wp: { id: 1234, key: 'APEX-17', subject: 's' }, clauses: [{ app: 'chrome' }], priority: 2, activity_id: 3, comment: 'c',
    applies_from: '2026-11-30', applies_until: null, origin: 'suggestion', created_at: 1, stats: { seconds_30d: 5 } };
  const body = R.recreateBody(rule);
  assert.deepEqual(Object.keys(body).sort(), ['action', 'activity_id', 'applies_from', 'applies_until', 'clauses', 'comment', 'enabled', 'name', 'origin', 'priority', 'until_branch', 'wp']);
  assert.deepEqual(body.wp, { id: 1234 }, 'only the id of the work package is sent');
  assert.equal(body.enabled, false);
  assert.deepEqual(R.recreateBody({ action: 'ignore', clauses: [{ app: 'x' }] }), { name: '', enabled: true, action: 'ignore', wp: null, clauses: [{ app: 'x' }], priority: 0, activity_id: null, comment: null, applies_from: null, applies_until: null, until_branch: null, origin: 'manual' });
  // a deleted branch link comes back as a branch link (with what the git scanner recorded), not as a rule that never ends
  const ub = { repo_path: '/home/u/projects/atlas', branch: 'task/apex-17-export', base_tip: null, base_merged: null, ended_at: null, end_reason: null };
  assert.deepEqual(R.recreateBody({ ...rule, origin: 'branch', until_branch: ub }).until_branch, ub);
});

// --- work-package picker ------------------------------------------------------------------------------------

test('normalizeWp unifies /api/op/* work packages and suggestion candidates', () => {
  assert.equal(W.normalizeWp(null), null);
  assert.equal(W.normalizeWp({ subject: 'no id' }), null);
  const a = W.normalizeWp({ id: '1234', key: 'APEX-17', subject: 'S', status: 'New', in_scope: true, can_log_time: false, status_closed: true, score: 0.5, reasons: ['r'] });
  assert.deepEqual({ id: a.id, key: a.key, in_scope: a.in_scope, can_log_time: a.can_log_time, closed: a.status_closed, score: a.score, reasons: a.reasons }, { id: 1234, key: 'APEX-17', in_scope: true, can_log_time: false, closed: true, score: 0.5, reasons: ['r'] });
  const b = W.normalizeWp({ wp_id: 7, wp_key: 'X-1' });
  assert.deepEqual({ id: b.id, key: b.key, subject: b.subject, in_scope: b.in_scope, can_log_time: b.can_log_time }, { id: 7, key: 'X-1', subject: '', in_scope: undefined, can_log_time: undefined });
  assert.equal(W.wpTitle({ id: 5, key: 'A-1', subject: 'Hello' }), 'A-1 Hello');
  assert.equal(W.wpTitle({ id: 5, subject: '' }), '#5');
});

// --- assign dialog helpers ----------------------------------------------------------------------------------

test('looksNonEnglish mirrors the daemon heuristic', () => {
  for (const text of ['Revisión de la tarea', 'Reunión', 'Café con el equipo', 'trabajo en el proyecto', 'ensayo de la reunion', '日本語のコメント']) assert.equal(A.looksNonEnglish(text), true, text);
  for (const text of ['', 'Weekly team meeting', 'VS Code, Chrome, Terminal', 'Fix the CSV export', 'work on the project', 'de', 'Call with a customer', null, undefined]) assert.equal(A.looksNonEnglish(text), false, String(text));
  assert.equal(A.looksNonEnglish('el trabajo'), true, 'two stopwords are enough');
  assert.equal(A.looksNonEnglish('REUNION Y TRABAJO'), true, 'case does not matter');
  assert.equal(A.looksNonEnglish('arrow → symbol'), false, 'a non-letter non-ASCII character is not a language signal');
});

test('toLocalInput and fromLocalInput round-trip a local minute', () => {
  const ts = new Date(2026, 11, 3, 9, 41).getTime() / 1000;
  assert.equal(A.toLocalInput(ts), '2026-12-03T09:41');
  assert.equal(A.fromLocalInput('2026-12-03T09:41'), ts);
  assert.equal(A.fromLocalInput(''), null);
  assert.equal(A.fromLocalInput('nope'), null);
});

// --- shell ---------------------------------------------------------------------------------------------------

test('parseHash', () => {
  assert.deepEqual(SH.parseHash(''), { id: 'timeline', params: { sub: [] } });
  assert.deepEqual(SH.parseHash('#/'), { id: 'timeline', params: { sub: [] } });
  assert.deepEqual(SH.parseHash('#/rules'), { id: 'rules', params: { sub: [] } });
  assert.deepEqual(SH.parseHash('#/assign?from=2026-12-01&to=2026-12-03'), { id: 'assign', params: { from: '2026-12-01', to: '2026-12-03', sub: [] } });
  assert.deepEqual(SH.parseHash('#timeline?day=2026-12-03'), { id: 'timeline', params: { day: '2026-12-03', sub: [] } });
  assert.deepEqual(SH.parseHash('#/settings/data').params.sub, ['data']);
  assert.equal(SH.parseHash('#/a%20b?x=%3Cscript%3E').params.x, '<script>', 'values are decoded, never interpreted');
  assert.equal(SH.parseHash(undefined).id, 'timeline');
});

test('nonceFromHash accepts only the exact #nonce=<urlsafe token> form', () => {
  assert.equal(SH.nonceFromHash('#nonce=abcDEF12_-xyz0123456789'), 'abcDEF12_-xyz0123456789');
  for (const bad of ['', '#nonce=', '#nonce=short', '#nonce=abc def12345', '#nonce=abcdef12345&x=1', '#/timeline', 'nonce=abcdef12345', '#nonce=<script>alert(1)</script>', `#nonce=${'a'.repeat(129)}`, null, undefined]) {
    assert.equal(SH.nonceFromHash(bad), null, JSON.stringify(bad));
  }
  assert.equal(SH.nonceFromHash(`#nonce=${'a'.repeat(128)}`), 'a'.repeat(128));
});

test('trackerState: the header chip state', () => {
  const connected = { connected: true };
  const status = (t = {}, extra = {}) => ({ now: 1000, tracker: { window_source: connected, ...t }, ...extra });
  assert.equal(SH.trackerState(null, null), 'connecting');
  assert.equal(SH.trackerState(null, new Error('x')), 'offline');
  assert.equal(SH.trackerState(status(), new Error('x')), 'offline', 'a failing poll beats stale data');
  assert.equal(SH.trackerState(status()), 'tracking');
  assert.equal(SH.trackerState(status({}, { paused_until: 2000 })), 'paused');
  assert.equal(SH.trackerState(status({}, { paused_until: 500 })), 'tracking', 'a pause in the past is over');
  assert.equal(SH.trackerState(status({ locked: true })), 'locked');
  assert.equal(SH.trackerState(status({ idle: true })), 'idle');
  assert.equal(SH.trackerState(status({ idle: true, locked: true })), 'locked');
  assert.equal(SH.trackerState(status({}, { paused_until: 2000, tracker: { window_source: connected, locked: true } })), 'paused', 'paused wins over locked');
  assert.equal(SH.trackerState({ now: 1, tracker: { window_source: { connected: false } } }), 'offline');
  assert.equal(SH.trackerState({ now: 1, tracker: {} }), 'offline');
  assert.equal(SH.trackerState({ now: 1 }), 'offline');
});

test('turning screenshots on asks for a confirmation; the usage line says what is stored', () => {
  const lines = S.safetyChanges({ screenshots: { enabled: true } }, { screenshots: { enabled: false } });
  assert.equal(lines.length, 1);
  assert.match(lines[0], /screenshots of the window in front/);
  assert.deepEqual(S.safetyChanges({ screenshots: { enabled: true } }, { screenshots: { enabled: true } }), [], 'already on');
  assert.deepEqual(S.safetyChanges({ screenshots: { enabled: false } }, { screenshots: { enabled: true } }), [], 'turning off is never asked');
  assert.equal(S.screenshotUsageText({ count: 0, bytes: 0, oldest_day: null }), 'No screenshots are stored.');
  assert.equal(S.screenshotUsageText(null), 'No screenshots are stored.');
  assert.match(S.screenshotUsageText({ count: 12, bytes: 3.4 * 1024 * 1024, oldest_day: '2026-12-01' }), /^12 screenshots, 3\.4 MB, since .*2026\.$/);
  assert.match(S.screenshotUsageText({ count: 1, bytes: 300 * 1024 * 1024 }), /^1 screenshot, 300 MB\.$/);
});
