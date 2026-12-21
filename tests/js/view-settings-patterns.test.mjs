// G6: the Teams / Outlook title patterns are edited in Settings > Meetings > Detection (a row editor fed by the recently seen
// window titles), against a fake daemon that answers like the real one (docs: api engineer contract).
//  * rows: add, edit, remove, revert; one PUT with the whole canonical list; [] clears
//  * validation: what the page can know (empty, too long, a kind without its named groups) blocks the save; what only the
//    daemon knows comes back as a 400 whose message names the row, and it is shown at that row
//  * titles: untrusted text rendered inert; "Start pattern" builds a pattern that is anchored and never a catch-all
//  * nothing tells the user to edit config.json by hand any more
// Run: node --test tests/js/view-settings-patterns.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const SettingsMod = await import('../../kiply/web/views/settings.js');
const Settings = SettingsMod.default;

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const hasClass = (n, c) => (n.attrs.get('class') || '').split(/\s+/).includes(c);
const byClass = (root, c) => findAll(root, (n) => hasClass(n, c));
const buttons = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim().startsWith(text));
const dialogs = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');
const labelled = (root, tag, label) => findAll(root, (n) => n.tagName === tag && n.getAttribute('aria-label') === label)[0];

const TEAMS = (extra = []) => [{ kind: 'chat', pattern: '^Chat - (?P<chat>.+?) - Teams$', strength: '' }, ...extra];
const SETTINGS = (teams = [], outlook = []) => ({
  openproject: { base_url: 'https://op.example.org', api_key_set: false, api_key_source: null, allowed_project_ids: [100, 200, 300], trusted_hosts: ['op.example.org'] },
  tracking: { ignore_apps: [], ignore_domains: [], redact_title_globs: [], no_title_apps: [], no_title_domains: [], pwa_apps: {} },
  meetings: { calendar_ics_display: [], calendar_ics: [], teams_title_patterns: teams, outlook_title_patterns: outlook },
  push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {},
});
const TITLES = () => [
  { app: 'teams', title: 'Conversación con Ana Torres | Microsoft Teams - Google Chrome', match_text: 'Conversación con Ana Torres | Microsoft Teams', count: 9, last_ts: Date.now() / 1000 - 300, classified_as: 'other' },
  { app: 'outlook', title: 'Calendar - Robin Lee - Outlook', match_text: 'Calendar - Robin Lee - Outlook', count: 22, last_ts: Date.now() / 1000 - 90, classified_as: 'other' },
  { app: 'zoom', title: 'Zoom Workplace', match_text: 'Zoom Workplace', count: 2, last_ts: Date.now() / 1000 - 86400, classified_as: 'other' },
];

async function mountSettings({ teams = [], outlook = [], titles = TITLES(), reject = null, put = null } = {}) {
  resetBody();
  let current = SETTINGS(teams, outlook);
  const puts = [];
  const calls = installFetch({
    'GET /api/settings': () => JSON.parse(JSON.stringify(current)),
    'PUT /api/settings': async (q, body) => {
      puts.push(body);
      const refused = reject ? reject(body) : null;
      if (refused) return { __status: 400, json: { error: { code: 'bad_settings', message: refused, details: {} } } };
      if (put) await put(body);
      if (body.meetings) current = { ...current, meetings: { ...current.meetings, ...Object.fromEntries(Object.entries(body.meetings).filter(([k]) => /title_patterns/.test(k))) } };
      return { restart_required: false };
    },
    'GET /api/diagnostics/titles': () => ({ titles }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-meetings')[0];
  return {
    container, sec, calls, puts,
    editor: (app) => labelled(sec, 'DIV', `${app} title patterns`),
    form: findAll(sec, (n) => n.tagName === 'FORM')[0],
    save: () => findAll(sec, (n) => n.tagName === 'BUTTON' && n.getAttribute('type') === 'submit')[0],
  };
}

const rowsOf = (editor) => byClass(editor, 'pattern-row');
const patternInput = (row) => findAll(row, (n) => n.tagName === 'INPUT')[0];
const typeInto = (input, text) => { input.value = text; input.dispatchEvent(fakeEvent('input')); };
const chooseIn = (select, value) => { select.value = value; select.dispatchEvent(fakeEvent('change')); };
const submit = async (ctx) => { ctx.form.dispatchEvent(fakeEvent('submit')); await tick(40); };

// --------------------------------------------------------------------------------------------- pure helpers

test('the kinds and limits the page knows are the ones of the contract', () => {
  assert.deepEqual(SettingsMod.PATTERN_KINDS.teams, ['chat', 'channel', 'meeting', 'section', 'app', 'other']);
  assert.deepEqual(SettingsMod.PATTERN_KINDS.outlook, ['section', 'app', 'other']);
  assert.deepEqual(SettingsMod.KIND_GROUPS, { chat: ['chat'], channel: ['channel', 'team'], meeting: ['meeting'], section: ['section'], app: [], other: [] });
  assert.deepEqual(SettingsMod.PATTERN_LIMITS, { entries: 20, length: 300 });
});

test('escapePatternText writes a literal the daemon grammar accepts and never lets hostile text through as syntax', () => {
  const esc = SettingsMod.escapePatternText;
  assert.equal(esc('Weekly sync | Microsoft Teams'), 'Weekly sync \\| Microsoft Teams');
  assert.equal(esc('a.b*c+d?e(f)g[h]i{j}k^l$m\\n'), 'a\\.b\\*c\\+d\\?e\\(f\\)g\\[h\\]i\\{j\\}k\\^l\\$m\\\\n');
  assert.equal(esc('Reunión de equipo — 3/4 (ñ) #1 & co.'), 'Reunión de equipo — 3/4 \\(ñ\\) #1 & co\\.', 'letters, accents and ordinary punctuation stay as they are');
  assert.equal(esc('a\u202eb\u0000c\nd\u2066e'), 'a.b.c.d.e', 'control and bidi characters become "." (the daemon refuses them in a pattern; "." still matches them)');
  assert.equal(esc('smile 😀 now'), 'smile 😀 now', 'an astral character is one character, not two');
  assert.equal(esc(''), '');
});

test('titleParts splits on the separator of the app and joins back to the same text', () => {
  assert.deepEqual(SettingsMod.titleParts('teams', 'Chat | Ana | Microsoft Teams'), ['Chat', 'Ana', 'Microsoft Teams']);
  assert.deepEqual(SettingsMod.titleParts('outlook', 'Mail - Robin Lee - Outlook'), ['Mail', 'Robin Lee', 'Outlook']);
  assert.deepEqual(SettingsMod.titleParts('teams', 'No separator'), ['No separator']);
  assert.deepEqual(SettingsMod.titleParts('teams', ''), ['']);
  assert.deepEqual(SettingsMod.titleParts('teams', null), ['']);
});

test('patternFromTitle: the part that changes is loose only when fixed text stands next to it', () => {
  const P = SettingsMod.patternFromTitle;
  const title = 'Conversación con Ana Torres | Microsoft Teams';
  assert.deepEqual(P('teams', 'chat', title), { pattern: '^(?P<chat>.+?) \\| Microsoft Teams$', problem: null, exact: false });
  assert.deepEqual(P('teams', 'meeting', title), { pattern: '^(?P<meeting>.+?) \\| Microsoft Teams$', problem: null, exact: false });
  assert.equal(P('teams', 'chat', 'Chat | Ana | Microsoft Teams', { part: 1 }).pattern, '^Chat \\| (?P<chat>.+?) \\| Microsoft Teams$');
  assert.equal(P('teams', 'channel', 'General | Lab team | Microsoft Teams').pattern, '^(?P<channel>.+?) \\| (?P<team>.+?) \\| Microsoft Teams$');
  assert.equal(P('teams', 'channel', 'General | Lab team | Microsoft Teams', { part: 1, teamPart: 0 }).pattern, '^(?P<team>.+?) \\| (?P<channel>.+?) \\| Microsoft Teams$');
  assert.equal(P('teams', 'section', 'Calendario | Microsoft Teams').pattern, '^(?P<section>Calendario) \\| Microsoft Teams$', 'a section word is a fixed word, never loose');
  assert.equal(P('teams', 'app', 'Microsoft Teams').pattern, '^Microsoft Teams$');
  assert.equal(P('teams', 'other', 'Weekly (x) | Microsoft Teams').pattern, '^Weekly \\(x\\) \\| Microsoft Teams$');
  assert.equal(P('outlook', 'section', 'Calendar - Robin Lee - Outlook').pattern, '^(?P<section>Calendar) - Robin Lee - Outlook$');
  // alone, a loose part would match every window: its text stays fixed
  assert.equal(P('teams', 'chat', 'Ana Torres').pattern, '^(?P<chat>Ana Torres)$');
  assert.equal(P('teams', 'channel', 'General | Lab team').pattern, '^(?P<channel>General) \\| (?P<team>Lab team)$', 'both parts are groups: they stay fixed');
});

test('patternFromTitle says why it cannot build a pattern instead of building a wrong one', () => {
  const P = SettingsMod.patternFromTitle;
  assert.equal(P('teams', 'channel', 'Only one part').pattern, null);
  assert.match(P('teams', 'channel', 'Only one part').problem, /channel and a team/);
  assert.equal(P('teams', 'channel', 'A | B | C', { part: 1, teamPart: 1 }).pattern, null);
  assert.equal(P('teams', 'chat', 'A | B', { part: 5 }).pattern, null);
  assert.equal(P('teams', 'nonsense', 'A | B').pattern, null);
  const long = P('teams', 'other', 'x |'.repeat(120));
  assert.equal(long.pattern, null);
  assert.match(long.problem, /300/);
});

test('patternProblem: what the page can check before asking the daemon', () => {
  const ok = { kind: 'chat', pattern: '^(?P<chat>.+?) \\| Microsoft Teams$', strength: '' };
  assert.equal(SettingsMod.patternProblem('teams', ok), null);
  assert.match(SettingsMod.patternProblem('teams', { ...ok, pattern: '' }), /Write a pattern/);
  assert.match(SettingsMod.patternProblem('teams', { ...ok, pattern: '   ' }), /Write a pattern/);
  assert.match(SettingsMod.patternProblem('teams', { ...ok, pattern: 'x'.repeat(301) }), /at most 300 characters.*301/);
  assert.equal(SettingsMod.patternProblem('teams', { ...ok, pattern: 'x'.repeat(300), kind: 'other' }), null);
  assert.match(SettingsMod.patternProblem('teams', { ...ok, pattern: '^Chat$' }), /\(\?P<chat>/);
  assert.match(SettingsMod.patternProblem('teams', { kind: 'channel', pattern: '^(?P<channel>.+?)$', strength: '' }), /\(\?P<team>/);
  assert.equal(SettingsMod.patternProblem('teams', { kind: 'channel', pattern: '^(?P<channel>.+?) x (?P<team>.+?)$', strength: '' }), null);
  assert.equal(SettingsMod.patternProblem('outlook', { kind: 'app', pattern: '^Outlook$', strength: '' }), null);
  assert.match(SettingsMod.patternProblem('teams', { kind: '', pattern: 'x', strength: '' }), /Choose/);
  assert.match(SettingsMod.patternProblem('teams', { kind: 'bogus', pattern: 'x', strength: '' }), /Choose/);
});

test('parsePatternError reads the row of a daemon message and nothing else', () => {
  const P = SettingsMod.parsePatternError;
  assert.deepEqual(P('meetings.teams_title_patterns[2]: pattern not allowed: back-references'), { app: 'teams', index: 2, text: 'pattern not allowed: back-references' });
  assert.deepEqual(P('meetings.outlook_title_patterns[0]: kind must be one of a, b'), { app: 'outlook', index: 0, text: 'kind must be one of a, b' });
  assert.deepEqual(P('meetings.teams_title_patterns: at most 20 patterns'), { app: 'teams', index: null, text: 'at most 20 patterns' });
  assert.equal(P('push.round_minutes must be a number'), null);
  assert.equal(P(''), null);
  assert.equal(P(null), null);
  assert.equal(P('xmeetings.teams_title_patterns[1]: nope'), null);
});

// --------------------------------------------------------------------------------------------- the editor

test('the Detection text no longer sends the user to config.json, and both editors are there', async () => {
  const ctx = await mountSettings();
  try {
    assert.doesNotMatch(ctx.sec.textContent, /config\.json/);
    assert.doesNotMatch(ctx.sec.textContent, /by hand/i);
    assert.ok(ctx.editor('Teams'), 'a Teams editor');
    assert.ok(ctx.editor('Outlook'), 'an Outlook editor');
    assert.equal(rowsOf(ctx.editor('Teams')).length, 0);
    assert.match(ctx.editor('Teams').textContent, /No patterns yet/);
    assert.ok(buttons(ctx.editor('Teams'), 'Add pattern')[0]);
  } finally {
    Settings.destroy();
  }
});

test('saved patterns are shown as rows with kind, pattern and strength (strength for Teams only)', async () => {
  const ctx = await mountSettings({ teams: TEAMS([{ kind: 'meeting', pattern: '^(?P<meeting>.+?) \\| Teams$', strength: 'strong' }]), outlook: [{ kind: 'app', pattern: '^Outlook$', strength: '' }] });
  try {
    const rows = rowsOf(ctx.editor('Teams'));
    assert.equal(rows.length, 2);
    assert.equal(patternInput(rows[0]).value, '^Chat - (?P<chat>.+?) - Teams$');
    assert.equal(labelled(rows[1], 'SELECT', 'Kind of Teams pattern 2').value, 'meeting');
    assert.equal(labelled(rows[1], 'SELECT', 'Strength of Teams pattern 2').value, 'strong');
    const out = rowsOf(ctx.editor('Outlook'));
    assert.equal(out.length, 1);
    assert.equal(labelled(out[0], 'SELECT', 'Strength of Outlook pattern 1'), undefined, 'Outlook has no strength');
    const kinds = findAll(labelled(out[0], 'SELECT', 'Kind of Outlook pattern 1'), (n) => n.tagName === 'OPTION').map((o) => o.getAttribute('value'));
    assert.deepEqual(kinds, ['section', 'app', 'other']);
    const teamsKinds = findAll(labelled(rows[0], 'SELECT', 'Kind of Teams pattern 1'), (n) => n.tagName === 'OPTION').map((o) => o.getAttribute('value'));
    assert.deepEqual(teamsKinds, ['chat', 'channel', 'meeting', 'section', 'app', 'other']);
    assert.equal(ctx.save().disabled, true, 'nothing to save yet');
  } finally {
    Settings.destroy();
  }
});

test('add a pattern, fill it in and save: one PUT with the whole list and nothing else', async () => {
  const ctx = await mountSettings({ teams: TEAMS() });
  try {
    buttons(ctx.editor('Teams'), 'Add pattern')[0].click();
    const rows = rowsOf(ctx.editor('Teams'));
    assert.equal(rows.length, 2);
    assert.equal(ctx.save().disabled, false, 'a new row is an unsaved change');
    assert.match(ctx.sec.textContent, /1 unsaved change/);
    chooseIn(labelled(rows[1], 'SELECT', 'Kind of Teams pattern 2'), 'meeting');
    typeInto(patternInput(rows[1]), '^(?P<meeting>.+?) \\| Microsoft Teams$');
    chooseIn(labelled(rows[1], 'SELECT', 'Strength of Teams pattern 2'), 'strong');
    await submit(ctx);
    assert.equal(ctx.puts.length, 1);
    assert.deepEqual(ctx.puts[0], { meetings: { teams_title_patterns: [
      { kind: 'chat', pattern: '^Chat - (?P<chat>.+?) - Teams$', strength: '' },
      { kind: 'meeting', pattern: '^(?P<meeting>.+?) \\| Microsoft Teams$', strength: 'strong' },
    ] } });
    assert.equal(ctx.save().disabled, true, 'saved: nothing left to save');
    assert.equal(rowsOf(ctx.editor('Teams')).length, 2, 'the rows stay');
  } finally {
    Settings.destroy();
  }
});

test('the Outlook editor sends its own key and keeps a strength it was given', async () => {
  const ctx = await mountSettings({ outlook: [{ kind: 'section', pattern: '^(?P<section>Correo) - x$', strength: 'weak' }] });
  try {
    buttons(ctx.editor('Outlook'), 'Add pattern')[0].click();
    const rows = rowsOf(ctx.editor('Outlook'));
    chooseIn(labelled(rows[1], 'SELECT', 'Kind of Outlook pattern 2'), 'app');
    typeInto(patternInput(rows[1]), '^Outlook$');
    await submit(ctx);
    assert.deepEqual(ctx.puts[0], { meetings: { outlook_title_patterns: [
      { kind: 'section', pattern: '^(?P<section>Correo) - x$', strength: 'weak' },
      { kind: 'app', pattern: '^Outlook$', strength: '' },
    ] } });
  } finally {
    Settings.destroy();
  }
});

test('removing the last pattern saves an empty list, and Revert brings a removed row back', async () => {
  const ctx = await mountSettings({ teams: TEAMS() });
  try {
    const remove = findAll(ctx.editor('Teams'), (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Remove Teams pattern 1')[0];
    remove.click();
    assert.equal(rowsOf(ctx.editor('Teams')).length, 0);
    assert.equal(ctx.save().disabled, false);
    const revert = buttons(ctx.sec, 'Revert')[0];
    revert.click();
    assert.equal(rowsOf(ctx.editor('Teams')).length, 1, 'Revert restores the saved list');
    assert.equal(ctx.save().disabled, true);
    findAll(ctx.editor('Teams'), (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Remove Teams pattern 1')[0].click();
    await submit(ctx);
    assert.deepEqual(ctx.puts[0], { meetings: { teams_title_patterns: [] } });
  } finally {
    Settings.destroy();
  }
});

test('an empty row, a kind without its groups and a long pattern are stopped on the page and say which row', async () => {
  const ctx = await mountSettings({ teams: TEAMS() });
  try {
    buttons(ctx.editor('Teams'), 'Add pattern')[0].click();
    await submit(ctx);
    assert.equal(ctx.puts.length, 0, 'nothing was sent');
    const rows = rowsOf(ctx.editor('Teams'));
    assert.match(byClass(rows[1], 'pattern-msg')[0].textContent, /Write a pattern/);
    assert.equal(byClass(rows[0], 'pattern-msg')[0].textContent, '', 'the good row says nothing');
    assert.equal(patternInput(rows[1]).getAttribute('aria-invalid'), 'true');
    assert.match(ctx.sec.textContent, /Teams title patterns, pattern 2: Write a pattern/);
    typeInto(patternInput(rows[1]), '^Chat$');
    assert.equal(byClass(rows[1], 'pattern-msg')[0].textContent, '', 'typing clears the message of that row');
    assert.equal(patternInput(rows[1]).getAttribute('aria-invalid'), null);
    await submit(ctx);
    assert.equal(ctx.puts.length, 0);
    assert.match(byClass(rows[1], 'pattern-msg')[0].textContent, /\(\?P<chat>/);
    typeInto(patternInput(rows[1]), `^(?P<chat>${'x'.repeat(300)})$`);
    await submit(ctx);
    assert.equal(ctx.puts.length, 0);
    assert.match(byClass(rows[1], 'pattern-msg')[0].textContent, /at most 300 characters/);
    typeInto(patternInput(rows[1]), '^(?P<chat>.+?) - Teams$');
    await submit(ctx);
    assert.equal(ctx.puts.length, 1, 'fixed: it is sent');
  } finally {
    Settings.destroy();
  }
});

test('a 400 from the daemon is shown at the row it names, the list stays editable and nothing is lost', async () => {
  const ctx = await mountSettings({
    teams: TEAMS(),
    reject: (body) => ((body.meetings?.teams_title_patterns || []).some((e) => e.pattern.includes('\\1')) ? 'meetings.teams_title_patterns[1]: pattern not allowed: back-references are not supported' : null),
  });
  try {
    buttons(ctx.editor('Teams'), 'Add pattern')[0].click();
    const rows = rowsOf(ctx.editor('Teams'));
    chooseIn(labelled(rows[1], 'SELECT', 'Kind of Teams pattern 2'), 'other');
    typeInto(patternInput(rows[1]), '^(a)\\1$');
    await submit(ctx);
    assert.equal(ctx.puts.length, 1, 'the daemon was asked');
    assert.match(byClass(rows[1], 'pattern-msg')[0].textContent, /back-references are not supported/);
    assert.equal(byClass(rows[0], 'pattern-msg')[0].textContent, '');
    assert.equal(patternInput(rows[1]).value, '^(a)\\1$', 'the text the user typed is still there');
    assert.equal(patternInput(rows[1]).getAttribute('aria-invalid'), 'true');
    assert.equal(ctx.save().disabled, false, 'still unsaved, still savable');
    typeInto(patternInput(rows[1]), '^Other$');
    assert.equal(byClass(rows[1], 'pattern-msg')[0].textContent, '');
    await submit(ctx);
    assert.equal(ctx.puts.length, 2);
    assert.equal(ctx.save().disabled, true);
  } finally {
    Settings.destroy();
  }
});

test('a daemon message about the list as a whole, or about the other list, is shown where it belongs', async () => {
  const ctx = await mountSettings({
    teams: TEAMS(),
    outlook: [{ kind: 'app', pattern: '^Outlook$', strength: '' }],
    reject: (body) => (body.meetings?.outlook_title_patterns ? 'meetings.outlook_title_patterns[0]: pattern not allowed: too slow on long titles' : 'meetings.teams_title_patterns: at most 20 patterns'),
  });
  try {
    buttons(ctx.editor('Teams'), 'Add pattern')[0].click();
    typeInto(patternInput(rowsOf(ctx.editor('Teams'))[1]), 'x');
    chooseIn(labelled(rowsOf(ctx.editor('Teams'))[1], 'SELECT', 'Kind of Teams pattern 2'), 'other');
    await submit(ctx);
    assert.match(byClass(ctx.editor('Teams'), 'pattern-list-msg')[0].textContent, /at most 20 patterns/);
    assert.equal(byClass(ctx.editor('Outlook'), 'pattern-list-msg')[0].textContent, '');
    chooseIn(labelled(rowsOf(ctx.editor('Outlook'))[0], 'SELECT', 'Kind of Outlook pattern 1'), 'other');
    await submit(ctx);
    assert.match(byClass(rowsOf(ctx.editor('Outlook'))[0], 'pattern-msg')[0].textContent, /too slow/);
  } finally {
    Settings.destroy();
  }
});

test('a daemon message with markup in it is plain text', async () => {
  const ctx = await mountSettings({ reject: () => 'meetings.teams_title_patterns[0]: <img src=x onerror=alert(1)> <b>bold</b>' });
  try {
    buttons(ctx.editor('Teams'), 'Add pattern')[0].click();
    chooseIn(labelled(rowsOf(ctx.editor('Teams'))[0], 'SELECT', 'Kind of Teams pattern 1'), 'other');
    typeInto(patternInput(rowsOf(ctx.editor('Teams'))[0]), 'x');
    await submit(ctx);
    const msg = byClass(rowsOf(ctx.editor('Teams'))[0], 'pattern-msg')[0];
    assert.ok(msg.textContent.includes('<img src=x onerror=alert(1)>'));
    assert.equal(findAll(ctx.sec, (n) => n.tagName === 'IMG' || n.tagName === 'B').length, 0);
  } finally {
    Settings.destroy();
  }
});

test('the editor is busy while the daemon checks the patterns, and free again afterwards', async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  const ctx = await mountSettings({ teams: TEAMS(), put: () => gate });
  try {
    buttons(ctx.editor('Teams'), 'Add pattern')[0].click();
    chooseIn(labelled(rowsOf(ctx.editor('Teams'))[1], 'SELECT', 'Kind of Teams pattern 2'), 'other');
    typeInto(patternInput(rowsOf(ctx.editor('Teams'))[1]), 'x');
    ctx.form.dispatchEvent(fakeEvent('submit'));
    await tick(30);
    assert.equal(ctx.editor('Teams').getAttribute('aria-busy'), 'true');
    assert.equal(patternInput(rowsOf(ctx.editor('Teams'))[1]).disabled, true, 'typing is frozen while the list is checked');
    assert.match(ctx.editor('Teams').textContent, /Checking the patterns/);
    assert.equal(ctx.save().textContent, 'Saving…');
    release();
    await tick(40);
    assert.equal(ctx.editor('Teams').getAttribute('aria-busy'), null);
    assert.equal(patternInput(rowsOf(ctx.editor('Teams'))[1]).disabled, false);
    assert.doesNotMatch(ctx.editor('Teams').textContent, /Checking the patterns/);
  } finally {
    Settings.destroy();
  }
});

test('twenty patterns is the end of the list: Add is off and says why', async () => {
  const many = Array.from({ length: 20 }, (_, i) => ({ kind: 'other', pattern: `^Title ${i}$`, strength: '' }));
  const ctx = await mountSettings({ teams: many });
  try {
    const add = buttons(ctx.editor('Teams'), 'Add pattern')[0];
    assert.equal(add.disabled, true);
    assert.match(ctx.editor('Teams').textContent, /20 of 20/);
    findAll(ctx.editor('Teams'), (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Remove Teams pattern 20')[0].click();
    assert.equal(buttons(ctx.editor('Teams'), 'Add pattern')[0].disabled, false);
    assert.match(ctx.editor('Teams').textContent, /19 of 20/);
  } finally {
    Settings.destroy();
  }
});

test('a hand-edited entry the page has no kind for is kept as it is, not changed behind the user', async () => {
  const ctx = await mountSettings({ outlook: [{ kind: 'chat', pattern: '^odd$', strength: '' }] });
  try {
    const row = rowsOf(ctx.editor('Outlook'))[0];
    const select = labelled(row, 'SELECT', 'Kind of Outlook pattern 1');
    assert.equal(select.value, 'chat');
    assert.ok(findAll(select, (n) => n.tagName === 'OPTION' && n.getAttribute('value') === 'chat').length === 1, 'its own kind is an option');
    assert.equal(ctx.save().disabled, true, 'looking at it changes nothing');
  } finally {
    Settings.destroy();
  }
});

// --------------------------------------------------------------------------------------------- the titles list

test('recent titles: the text the pattern is matched against is shown, hostile text is inert, Start pattern only for Teams and Outlook', async () => {
  const evil = '<img src=x onerror=alert(1)> \u202e evil | Microsoft Teams';
  const ctx = await mountSettings({ titles: [{ app: 'teams', title: `${evil} - Google Chrome`, match_text: evil, count: 1, last_ts: Date.now() / 1000, classified_as: 'other' }, ...TITLES()] });
  try {
    const table = findAll(ctx.sec, (n) => n.tagName === 'TABLE')[0];
    const bodyRows = findAll(table, (n) => n.tagName === 'TR').slice(1);
    assert.equal(bodyRows.length, 4);
    assert.equal(findAll(table, (n) => n.tagName === 'IMG').length, 0);
    assert.ok(bodyRows[0].textContent.includes('<img src=x onerror=alert(1)>'));
    assert.ok(findAll(bodyRows[0], (n) => n.tagName === 'BDI').length >= 1, 'untrusted text is isolated from the words around it');
    assert.match(bodyRows[1].textContent, /Pattern text/, 'a title with a browser suffix also shows what the pattern sees');
    assert.match(bodyRows[1].textContent, /Conversación con Ana Torres \| Microsoft Teams/);
    assert.doesNotMatch(bodyRows[2].textContent, /Pattern text/, 'nothing to add when both are the same');
    assert.equal(buttons(bodyRows[0], 'Start pattern').length, 1);
    assert.equal(buttons(bodyRows[1], 'Start pattern').length, 1);
    assert.equal(buttons(bodyRows[2], 'Start pattern').length, 1, 'Outlook has patterns too');
    assert.equal(buttons(bodyRows[3], 'Start pattern').length, 0, 'a Zoom window has no editor');
  } finally {
    Settings.destroy();
  }
});

test('Start pattern: pick what it recognises and which part changes, see the pattern, add it as an unsaved row', async () => {
  const ctx = await mountSettings({ teams: TEAMS() });
  try {
    const row = findAll(ctx.sec, (n) => n.tagName === 'TR').find((r) => /Conversación/.test(r.textContent));
    buttons(row, 'Start pattern')[0].click();
    await tick();
    const dlg = dialogs()[0];
    assert.ok(dlg, 'a dialog opened');
    assert.equal(findAll(dlg, (n) => n.tagName === 'BDI')[0].textContent, 'Conversación con Ana Torres | Microsoft Teams', 'it starts from the text a pattern is matched against');
    const shown = labelled(dlg, 'INPUT', 'Generated pattern');
    assert.equal(shown.value, '^(?P<chat>.+?) \\| Microsoft Teams$');
    assert.equal(shown.getAttribute('readonly') !== null || shown.readOnly === true, true);
    chooseIn(labelled(dlg, 'SELECT', 'What this pattern recognises'), 'meeting');
    assert.equal(labelled(dlg, 'INPUT', 'Generated pattern').value, '^(?P<meeting>.+?) \\| Microsoft Teams$');
    chooseIn(labelled(dlg, 'SELECT', 'What this pattern recognises'), 'channel');
    assert.equal(labelled(dlg, 'INPUT', 'Generated pattern').value, '^(?P<channel>Conversación con Ana Torres) \\| (?P<team>Microsoft Teams)$', 'two parts, both of them groups: both stay fixed text');
    assert.ok(labelled(dlg, 'SELECT', 'Part that is the team'), 'a channel pattern asks for the team part too');
    chooseIn(labelled(dlg, 'SELECT', 'What this pattern recognises'), 'meeting');
    assert.equal(ctx.puts.length, 0);
    buttons(dlg, 'Add to list')[0].click();
    await tick();
    assert.equal(dialogs().length, 0, 'the dialog closed');
    const rows = rowsOf(ctx.editor('Teams'));
    assert.equal(rows.length, 2);
    assert.equal(patternInput(rows[1]).value, '^(?P<meeting>.+?) \\| Microsoft Teams$');
    assert.equal(labelled(rows[1], 'SELECT', 'Kind of Teams pattern 2').value, 'meeting');
    assert.equal(ctx.puts.length, 0, 'nothing is saved until Save changes');
    assert.equal(ctx.save().disabled, false);
    await submit(ctx);
    assert.equal(ctx.puts[0].meetings.teams_title_patterns[1].pattern, '^(?P<meeting>.+?) \\| Microsoft Teams$');
  } finally {
    Settings.destroy();
  }
});

test('Start pattern on an Outlook title adds the row to the Outlook list; the part that is the section can be chosen', async () => {
  const ctx = await mountSettings();
  try {
    const row = findAll(ctx.sec, (n) => n.tagName === 'TR').find((r) => /Calendar - Robin Lee/.test(r.textContent));
    buttons(row, 'Start pattern')[0].click();
    await tick();
    const dlg = dialogs()[0];
    assert.deepEqual(findAll(labelled(dlg, 'SELECT', 'What this pattern recognises'), (n) => n.tagName === 'OPTION').map((o) => o.getAttribute('value')), ['section', 'app', 'other']);
    assert.equal(labelled(dlg, 'INPUT', 'Generated pattern').value, '^(?P<section>Calendar) - Robin Lee - Outlook$');
    chooseIn(labelled(dlg, 'SELECT', 'Part that is the section'), '1');
    assert.equal(labelled(dlg, 'INPUT', 'Generated pattern').value, '^Calendar - (?P<section>Robin Lee) - Outlook$');
    chooseIn(labelled(dlg, 'SELECT', 'Part that is the section'), '0');
    buttons(dlg, 'Add to list')[0].click();
    await tick();
    assert.equal(rowsOf(ctx.editor('Outlook')).length, 1);
    assert.equal(rowsOf(ctx.editor('Teams')).length, 0);
    assert.equal(patternInput(rowsOf(ctx.editor('Outlook'))[0]).value, '^(?P<section>Calendar) - Robin Lee - Outlook$');
  } finally {
    Settings.destroy();
  }
});

test('Start pattern cannot add what it could not build, and a full list says so', async () => {
  const many = Array.from({ length: 20 }, (_, i) => ({ kind: 'other', pattern: `^T${i}$`, strength: '' }));
  const ctx = await mountSettings({ teams: many, titles: [{ app: 'teams', title: 'Only one part', match_text: 'Only one part', count: 1, last_ts: Date.now() / 1000, classified_as: 'other' }] });
  try {
    buttons(findAll(ctx.sec, (n) => n.tagName === 'TR')[1], 'Start pattern')[0].click();
    await tick();
    const dlg = dialogs()[0];
    assert.match(dlg.textContent, /already has 20 patterns/);
    assert.equal(buttons(dlg, 'Add to list')[0].disabled, true);
    buttons(dlg, 'Add to list')[0].click(); // a click that gets through a disabled button (the fake DOM delivers it) still adds nothing
    await tick();
    assert.equal(rowsOf(ctx.editor('Teams')).length, 20, 'the list never goes past 20');
    assert.equal(dialogs().length, 0);
    findAll(ctx.editor('Teams'), (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Remove Teams pattern 20')[0].click();
    buttons(findAll(ctx.sec, (n) => n.tagName === 'TR')[1], 'Start pattern')[0].click();
    await tick();
    const dlg2 = dialogs()[0];
    chooseIn(labelled(dlg2, 'SELECT', 'What this pattern recognises'), 'channel');
    assert.match(dlg2.textContent, /channel and a team/);
    assert.equal(buttons(dlg2, 'Add to list')[0].disabled, true, 'no pattern, nothing to add');
    assert.equal(labelled(dlg2, 'INPUT', 'Generated pattern').value, '');
    buttons(dlg2, 'Cancel')[0].click();
  } finally {
    Settings.destroy();
  }
});

test('Copy copies the text a pattern is matched against; Never store titles is still offered', async () => {
  const ctx = await mountSettings();
  try {
    const row = findAll(ctx.sec, (n) => n.tagName === 'TR').find((r) => /Conversación/.test(r.textContent));
    assert.equal(buttons(row, 'Never store titles').length, 1);
    let copied = null;
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard: { writeText: async (t) => { copied = t; } } } });
    buttons(row, 'Copy')[0].click();
    await tick();
    assert.equal(copied, 'Conversación con Ana Torres | Microsoft Teams');
  } finally {
    Reflect.deleteProperty(globalThis, 'navigator');
    Settings.destroy();
  }
});

// --------------------------------------------------------------------------------------------- DEF-6: a title with no separator
// A title such as "Llamada con Ana Torres (Teams)" has no " | " to cut at, so the whole title became the chat name and the
// pattern matched that one title only. The dialog now asks which part changes (the name) and builds the lazy group around it;
// when nobody says, it keeps the exact-title pattern and says plainly that it matches only that title.

const SPANISH = 'Llamada con Ana Torres (Teams)';
const SPANISH_TITLES = () => [{ app: 'teams', title: `${SPANISH} - Google Chrome`, match_text: SPANISH, count: 3, last_ts: Date.now() / 1000 - 60, classified_as: 'other' }, ...TITLES()];

test('patternFromTitle: the part that changes can be named, and it becomes a lazy group between the fixed text around it', () => {
  const P = SettingsMod.patternFromTitle;
  assert.deepEqual(P('teams', 'chat', SPANISH, { name: 'Ana Torres' }), { pattern: '^Llamada con (?P<chat>.+?) \\(Teams\\)$', problem: null, exact: false });
  assert.deepEqual(P('teams', 'meeting', SPANISH, { name: 'Ana Torres' }), { pattern: '^Llamada con (?P<meeting>.+?) \\(Teams\\)$', problem: null, exact: false });
  assert.equal(P('teams', 'chat', 'Chat | Llamada con Ana | Microsoft Teams', { part: 1, name: 'Ana' }).pattern, '^Chat \\| Llamada con (?P<chat>.+?) \\| Microsoft Teams$', 'it narrows the chosen part of a title that has separators');
  assert.equal(P('teams', 'chat', 'Hola Ana', { name: 'Ana' }).pattern, '^Hola (?P<chat>.+?)$', 'fixed text on one side is enough');
  assert.equal(P('teams', 'chat', 'Ana: resumen', { name: 'Ana' }).pattern, '^(?P<chat>.+?): resumen$');
  assert.equal(P('teams', 'chat', 'Call (a.b) Ana [x]', { name: 'Ana' }).pattern, '^Call \\(a\\.b\\) (?P<chat>.+?) \\[x\\]$', 'the fixed text around it is escaped; the name itself is not written into the pattern');
  assert.equal(P('teams', 'chat', 'Llamada con (?P<chat>x) Ana', { name: 'Ana' }).pattern, '^Llamada con \\(\\?P<chat>x\\) (?P<chat>.+?)$', 'a title that looks like a pattern stays fixed text');
  // blank means "not said"
  assert.equal(P('teams', 'chat', SPANISH, { name: '' }).pattern, '^(?P<chat>Llamada con Ana Torres \\(Teams\\))$');
  assert.equal(P('teams', 'chat', SPANISH, { name: '   ' }).pattern, '^(?P<chat>Llamada con Ana Torres \\(Teams\\))$');
});

test('patternFromTitle: a name that is not in the title, or that would leave no fixed text, is explained and builds nothing', () => {
  const P = SettingsMod.patternFromTitle;
  const missing = P('teams', 'chat', SPANISH, { name: 'Juan' });
  assert.equal(missing.pattern, null);
  assert.match(missing.problem, /not in the title/);
  const all = P('teams', 'chat', SPANISH, { name: SPANISH });
  assert.equal(all.pattern, null, 'the whole title as the name would match every Teams window');
  assert.match(all.problem, /fixed text/);
  assert.equal(P('teams', 'chat', 'Ana Torres', { name: 'Ana Torres' }).pattern, null);
  assert.equal(P('teams', 'chat', ' Ana ', { name: 'Ana' }).pattern, null, 'blanks around the name are not fixed text');
});

test('patternFromTitle: exact says when the pattern can match only the title it came from', () => {
  const P = SettingsMod.patternFromTitle;
  assert.equal(P('teams', 'chat', SPANISH).exact, true);
  assert.equal(P('teams', 'chat', 'Ana Torres').exact, true);
  assert.equal(P('teams', 'channel', 'General | Lab team').exact, true, 'both parts are groups, written as fixed text');
  assert.equal(P('teams', 'chat', 'Conversación con Ana Torres | Microsoft Teams').exact, false, 'loose: fixed text stands beside the group');
  assert.equal(P('teams', 'section', 'Calendario').exact, false, 'a section word is meant to be fixed');
  assert.equal(P('teams', 'app', 'Microsoft Teams').exact, false);
  assert.equal(P('teams', 'other', SPANISH).exact, false);
  assert.equal(P('teams', 'chat', SPANISH, { name: 'Ana Torres' }).exact, false);
  assert.equal(P('teams', 'chat', 'A | B', { part: 9 }).exact, false, 'no pattern, nothing to say about it');
  // the name only refines one group of one part: it is ignored where it cannot apply
  assert.equal(P('teams', 'section', 'Calendario | Teams', { name: 'Calendario' }).pattern, '^(?P<section>Calendario) \\| Teams$');
  assert.equal(P('teams', 'app', SPANISH, { name: 'Ana' }).pattern, '^Llamada con Ana Torres \\(Teams\\)$');
});

const noteText = (row) => byClass(row, 'pattern-note').map((n) => n.textContent).join('');
const hiddenUp = (node) => { for (let n = node; n; n = n.parentNode) if (n.hidden === true) return true; return false; };
const startOn = async (ctx, needle) => {
  buttons(findAll(ctx.sec, (n) => n.tagName === 'TR').find((r) => r.textContent.includes(needle)), 'Start pattern')[0].click();
  await tick();
  return dialogs()[0];
};

test('Start pattern on a title with no separator: say which part changes and the pattern matches every name', async () => {
  const ctx = await mountSettings({ teams: TEAMS(), titles: SPANISH_TITLES() });
  try {
    const dlg = await startOn(ctx, 'Llamada con Ana Torres');
    const name = labelled(dlg, 'INPUT', 'Part of the title that changes');
    assert.ok(name && !hiddenUp(name), 'the dialog asks for the part that changes');
    const shown = labelled(dlg, 'INPUT', 'Generated pattern');
    assert.equal(shown.value, '^(?P<chat>Llamada con Ana Torres \\(Teams\\))$', 'until it is told, the exact title');
    assert.match(dlg.textContent, /only this exact title/);
    typeInto(name, 'Ana Torres');
    assert.equal(shown.value, '^Llamada con (?P<chat>.+?) \\(Teams\\)$');
    assert.doesNotMatch(dlg.textContent, /only this exact title/, 'the warning goes with the problem');
    assert.equal(buttons(dlg, 'Add to list')[0].disabled, false);
    typeInto(name, 'Juan');
    assert.equal(shown.value, '', 'a name that is not in the title builds nothing');
    assert.match(dlg.textContent, /not in the title/);
    assert.equal(buttons(dlg, 'Add to list')[0].disabled, true);
    typeInto(name, 'Ana Torres');
    chooseIn(labelled(dlg, 'SELECT', 'What this pattern recognises'), 'section');
    assert.ok(hiddenUp(name), 'a section word is fixed text by design: nothing to ask');
    assert.doesNotMatch(dlg.textContent, /only this exact title/);
    chooseIn(labelled(dlg, 'SELECT', 'What this pattern recognises'), 'meeting');
    assert.equal(hiddenUp(name), false);
    assert.equal(shown.value, '^Llamada con (?P<meeting>.+?) \\(Teams\\)$', 'the name typed so far is kept when the kind changes');
    chooseIn(labelled(dlg, 'SELECT', 'What this pattern recognises'), 'chat');
    buttons(dlg, 'Add to list')[0].click();
    await tick();
    const rows = rowsOf(ctx.editor('Teams'));
    assert.equal(patternInput(rows[1]).value, '^Llamada con (?P<chat>.+?) \\(Teams\\)$');
    assert.equal(noteText(rows[1]), '', 'a pattern that matches more than one title needs no warning');
    await submit(ctx);
    assert.deepEqual(ctx.puts[0].meetings.teams_title_patterns[1], { kind: 'chat', pattern: '^Llamada con (?P<chat>.+?) \\(Teams\\)$', strength: '' });
  } finally {
    Settings.destroy();
  }
});

test('Start pattern with no name given: the exact-title pattern is added with a note under its row until the user edits it, and the note is never saved', async () => {
  const ctx = await mountSettings({ teams: TEAMS(), titles: SPANISH_TITLES() });
  try {
    const dlg = await startOn(ctx, 'Llamada con Ana Torres');
    buttons(dlg, 'Add to list')[0].click();
    await tick();
    const rows = rowsOf(ctx.editor('Teams'));
    assert.equal(patternInput(rows[1]).value, '^(?P<chat>Llamada con Ana Torres \\(Teams\\))$');
    assert.match(noteText(rows[1]), /only the exact title/i, 'a note under the row');
    assert.match(noteText(rows[1]), /\(\?P<chat>\.\+\?\)/, 'and what to write instead');
    assert.equal(noteText(rows[0]), '', 'the other rows have none');
    await submit(ctx);
    const sent = ctx.puts[0].meetings.teams_title_patterns[1];
    assert.deepEqual(Object.keys(sent).sort(), ['kind', 'pattern', 'strength'], 'only the three fields of the entry are stored');
    assert.equal(JSON.stringify(ctx.puts[0]).includes('exact'), false);
    // editing the pattern is the user taking care of it
    typeInto(patternInput(rowsOf(ctx.editor('Teams'))[1]), '^Llamada con (?P<chat>.+?) \\(Teams\\)$');
    assert.equal(noteText(rowsOf(ctx.editor('Teams'))[1]), '', 'the note is gone once the pattern is no longer the exact one');
  } finally {
    Settings.destroy();
  }
});

test('Start pattern on a title with separators needs no name and carries no note', async () => {
  const ctx = await mountSettings({ titles: SPANISH_TITLES() });
  try {
    const dlg = await startOn(ctx, 'Conversación con Ana Torres');
    assert.ok(hiddenUp(labelled(dlg, 'INPUT', 'Part of the title that changes')), 'the loose group already has fixed text beside it');
    assert.doesNotMatch(dlg.textContent, /only this exact title/);
    buttons(dlg, 'Add to list')[0].click();
    await tick();
    assert.equal(noteText(rowsOf(ctx.editor('Teams'))[0]), '');
  } finally {
    Settings.destroy();
  }
});
