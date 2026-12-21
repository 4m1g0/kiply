// The Finish-setup card on the fake DOM against a fake daemon.
//  * G2: the daemon's new `vscode` row of status.setup is listed, with its action and a link to the Settings section that holds it
//  * G10: rows appear in the order of value, whatever order the daemon sends, and the card says what the user will see when it is done
//  * the Settings view opens the section named in its route (#/settings/integrations)
// Run: node --test tests/js/view-setup.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const Setup = (await import('../../kiply/web/views/setup.js')).default;
const SetupMod = await import('../../kiply/web/views/setup.js');
const Settings = (await import('../../kiply/web/views/settings.js')).default;

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const hasClass = (n, c) => (n.attrs.get('class') || '').split(/\s+/).includes(c);
const byClass = (root, c) => findAll(root, (n) => hasClass(n, c));

// the order the daemon sends: calendar before vscode (api engineer contract: daemon, window_source, browser_source, openproject, git_roots, calendar, vscode)
const DAEMON_ORDER = () => [
  { id: 'daemon', state: 'ok', detail: '', action: null },
  { id: 'window_source', state: 'todo', detail: 'GNOME extension not connected', action: 'Log out and back in once, then check this card' },
  { id: 'browser_source', state: 'optional', detail: 'Chrome extension not connected', action: 'chrome://extensions → Developer mode → Load unpacked → /home/me/tt/chrome-extension' },
  { id: 'openproject', state: 'todo', detail: 'API key missing', action: 'Settings → OpenProject' },
  { id: 'git_roots', state: 'ok', detail: '12 repos' },
  { id: 'calendar', state: 'optional', detail: '' },
  { id: 'vscode', state: 'optional', detail: 'window.title is not set: VS Code projects are harder to recognise', action: 'Settings → Integrations → Set up VS Code' },
];

const statusOf = (setup) => ({ version: 'x', now: 1_800_000_000, tracker: { window_source: { connected: false } }, openproject: { configured: false, base_url: 'https://op.example.org' }, setup, paths: {}, warnings: [] });

async function mountSetup(setupRows) {
  resetBody();
  let current = setupRows;
  const calls = installFetch({ 'GET /api/status': () => statusOf(current) });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Setup.render(container);
  await tick();
  return { container, calls, set: (rows) => { current = rows; } };
}

const titles = (container) => byClass(container, 'setup-title').map((n) => n.textContent);

test('orderedRows puts the rows in the order of value and keeps unknown ids last, without touching the input', () => {
  const input = DAEMON_ORDER();
  const before = JSON.stringify(input);
  const out = SetupMod.orderedRows([...input, { id: 'zzz_new', state: 'optional' }]);
  assert.deepEqual(out.map((r) => r.id), ['daemon', 'window_source', 'browser_source', 'openproject', 'git_roots', 'vscode', 'calendar', 'zzz_new']);
  assert.equal(JSON.stringify(input), before);
  assert.deepEqual(SetupMod.orderedRows([]), []);
  assert.deepEqual(SetupMod.orderedRows(null), []);
});

test('G2: the vscode row is listed with its detail, its action and a link to the Integrations settings', async () => {
  const { container } = await mountSetup(DAEMON_ORDER());
  try {
    const rows = byClass(container, 'setup-row');
    const row = rows.find((r) => /VS Code/.test(byClass(r, 'setup-title')[0]?.textContent || ''));
    assert.ok(row, 'a row for VS Code is in the card');
    assert.match(row.textContent, /Optional/);
    assert.match(row.textContent, /window\.title is not set/);
    assert.match(row.textContent, /Settings → Integrations → Set up VS Code/);
    const links = findAll(row, (n) => n.tagName === 'A');
    assert.equal(links.length, 1);
    assert.equal(links[0].getAttribute('href'), '#/settings/integrations');
    assert.equal(links[0].getAttribute('target'), null, 'an in-app link, not a new tab');
    assert.ok(hasClass(row, 'setup-optional'));
  } finally {
    Setup.destroy();
  }
});

test('G2: once VS Code is set up the row says Done and offers no action', async () => {
  const rows = DAEMON_ORDER().map((r) => (r.id === 'vscode' ? { id: 'vscode', state: 'ok', detail: 'window.title is set', action: null } : r));
  const { container } = await mountSetup(rows);
  try {
    const row = byClass(container, 'setup-row').find((r) => /VS Code/.test(r.textContent));
    assert.match(row.textContent, /Done/);
    assert.equal(byClass(row, 'setup-action').length, 0);
    assert.equal(findAll(row, (n) => n.tagName === 'A').length, 0, 'nothing left to open');
  } finally {
    Setup.destroy();
  }
});

test('G10: the card lists daemon, window collector, browser collector, OpenProject, git, VS Code, calendar whatever order the daemon sends', async () => {
  const { container } = await mountSetup(DAEMON_ORDER());
  try {
    assert.deepEqual(titles(container), [
      'Daemon', 'Window collector (GNOME extension)', 'Browser collector (Chrome extension)', 'OpenProject connection', 'Git repositories', 'VS Code window title', 'Calendar',
    ]);
  } finally {
    Setup.destroy();
  }
});

test('G10: a later status keeps the order and moves nothing when the order did not change (the API key box keeps its focus)', async () => {
  const { container, set } = await mountSetup(DAEMON_ORDER());
  try {
    const list = findAll(container, (n) => n.tagName === 'UL' && hasClass(n, 'setup-list'))[0];
    const first = [...list.childNodes];
    let moves = 0;
    for (const m of ['append', 'appendChild', 'insertBefore']) {
      const real = list[m].bind(list);
      list[m] = (...a) => { moves += 1; return real(...a); };
    }
    // the same rows again, with a changed state of one row
    set(DAEMON_ORDER().map((r) => (r.id === 'git_roots' ? { ...r, detail: '13 repos' } : r)));
    const { refreshStatus } = await import('../../kiply/web/ui.js');
    await refreshStatus();
    await tick();
    assert.equal(moves, 0, 'no row node was re-attached');
    assert.deepEqual([...list.childNodes], first, 'same nodes, same order');
    assert.match(list.textContent, /13 repos/);
  } finally {
    Setup.destroy();
  }
});

test('G10: the card says what the user will see when it is done, in plain words', async () => {
  const { container } = await mountSetup(DAEMON_ORDER());
  try {
    const line = byClass(container, 'setup-outcome')[0];
    assert.ok(line, 'one line about the result');
    assert.match(line.textContent, /Timeline/);
    assert.match(line.textContent, /goes away/);
    assert.match(line.textContent, /not recorded/, 'honest about the time before the collector connects');
    assert.ok(line.textContent.length < 300, 'one short line');
    assert.equal(line.hidden, false);
  } finally {
    Setup.destroy();
  }
});

test('hostile text in a row of the card is inert text, and its link is an in-app hash link', async () => {
  const evil = '<img src=x onerror=alert(1)> javascript:alert(1) `rm -rf /`';
  const rows = DAEMON_ORDER().map((r) => (r.id === 'vscode' ? { ...r, detail: evil, action: evil } : r));
  const { container } = await mountSetup(rows);
  try {
    const row = byClass(container, 'setup-row').find((r) => /VS Code/.test(r.textContent));
    assert.equal(findAll(row, (n) => n.tagName === 'IMG').length, 0);
    assert.ok(row.textContent.includes('<img src=x onerror=alert(1)>'));
    for (const a of findAll(container, (n) => n.tagName === 'A')) assert.match(a.getAttribute('href'), /^(#\/settings\/|https?:)/);
  } finally {
    Setup.destroy();
  }
});

test('every Settings section the card links to exists in the Settings view', async () => {
  const links = SetupMod.SETTINGS_SECTION;
  assert.ok(links && links.vscode === 'integrations');
  resetBody();
  installFetch({
    'GET /api/settings': () => ({ openproject: { base_url: 'https://op.example.org', api_key_set: false, allowed_project_ids: [100], trusted_hosts: [] }, tracking: {}, meetings: {}, push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {} }),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  try {
    for (const section of Object.values(links)) {
      assert.ok(findAll(container, (n) => n.getAttribute('id') === `sec-${section}`).length === 1, `section ${section}`);
    }
  } finally {
    Settings.destroy();
  }
});

test('the Settings view scrolls to the section named in its route', async () => {
  resetBody();
  installFetch({
    'GET /api/settings': () => ({ openproject: { base_url: 'https://op.example.org', api_key_set: false, allowed_project_ids: [100], trusted_hosts: [] }, tracking: {}, meetings: {}, push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {} }),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
  });
  const scrolled = [];
  const real = globalThis.document.getElementById;
  globalThis.document.getElementById = (id) => {
    const n = real(id);
    if (n && id.startsWith('sec-') && !id.endsWith('-h')) n.scrollIntoView = () => scrolled.push(id);
    return n;
  };
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  try {
    await Settings.render(container, { sub: ['integrations'] });
    await tick();
    assert.deepEqual(scrolled, ['sec-integrations']);
    Settings.destroy();
    scrolled.length = 0;
    const again = globalThis.document.createElement('div');
    globalThis.document.body.appendChild(again);
    await Settings.render(again, { sub: ['nonsense<img>'] });
    await tick();
    assert.deepEqual(scrolled, [], 'an unknown section name is ignored');
  } finally {
    globalThis.document.getElementById = real;
    Settings.destroy();
  }
});

// ------------------------------------------------------------------------------------------------ DEF-4: the VS Code nudge
// Once the window collector and OpenProject are done the card goes away, and with it the only place that offered the
// optional VS Code window title. A one-line nudge stays on the Timeline until the step is done or the user dismisses it.

const NUDGE_KEY = 'kiply.setup_nudge_dismissed';
const DONE = () => DAEMON_ORDER().map((r) => (r.id === 'window_source' || r.id === 'openproject' ? { ...r, state: 'ok', action: null } : r));
const nudgeOf = (container) => byClass(container, 'setup-nudge')[0];
const cardOf = (container) => byClass(container, 'setup-card')[0];

test('DEF-4: with the required steps done the card goes away but a one-line VS Code nudge stays, linking to the Integrations settings', async () => {
  globalThis.localStorage.removeItem(NUDGE_KEY);
  const { container } = await mountSetup(DONE());
  try {
    assert.equal(cardOf(container).hidden, true, 'the card itself is gone');
    const nudge = nudgeOf(container);
    assert.ok(nudge, 'a nudge is on the Timeline');
    assert.equal(nudge.hidden, false);
    assert.match(nudge.textContent, /VS Code window title/);
    assert.match(nudge.textContent, /window\.title is not set/, 'it says what the daemon says');
    assert.match(nudge.textContent, /Optional/);
    const links = findAll(nudge, (n) => n.tagName === 'A');
    assert.equal(links.length, 1);
    assert.equal(links[0].getAttribute('href'), '#/settings/integrations');
    assert.equal(links[0].getAttribute('target'), null, 'an in-app link');
    assert.ok(findAll(nudge, (n) => n.tagName === 'BUTTON' && /Dismiss/.test(n.getAttribute('aria-label') || n.textContent)).length === 1, 'and can be dismissed');
    assert.ok(nudge.textContent.length < 400, 'one short line');
  } finally {
    Setup.destroy();
  }
});

test('DEF-4: no nudge while the card is on screen (the card lists the VS Code row itself), none once VS Code is set up, none for other optional rows', async () => {
  globalThis.localStorage.removeItem(NUDGE_KEY);
  const open = await mountSetup(DAEMON_ORDER());
  try {
    assert.equal(cardOf(open.container).hidden, false);
    assert.ok(!nudgeOf(open.container) || nudgeOf(open.container).hidden === true, 'the card already offers it');
  } finally {
    Setup.destroy();
  }
  const done = DONE().map((r) => (r.id === 'vscode' ? { id: 'vscode', state: 'ok', detail: 'window.title is set', action: null } : r));
  const set = await mountSetup(done);
  try {
    assert.ok(!nudgeOf(set.container) || nudgeOf(set.container).hidden === true, 'nothing left to do');
  } finally {
    Setup.destroy();
  }
  const others = await mountSetup(DONE().filter((r) => r.id !== 'vscode'));
  try {
    assert.ok(!nudgeOf(others.container) || nudgeOf(others.container).hidden === true, 'the browser collector and the calendar are not nagged about');
  } finally {
    Setup.destroy();
  }
});

test('DEF-4: Dismiss hides the nudge for good (it is remembered as a row id, nothing else), and the row coming back does not undo it', async () => {
  globalThis.localStorage.removeItem(NUDGE_KEY);
  const first = await mountSetup(DONE());
  try {
    findAll(nudgeOf(first.container), (n) => n.tagName === 'BUTTON')[0].click();
    await tick();
    assert.equal(nudgeOf(first.container).hidden, true);
    assert.deepEqual(JSON.parse(globalThis.localStorage.getItem(NUDGE_KEY)), ['vscode']);
  } finally {
    Setup.destroy();
  }
  const again = await mountSetup(DONE());
  try {
    assert.ok(!nudgeOf(again.container) || nudgeOf(again.container).hidden === true, 'still dismissed after the Timeline is opened again');
  } finally {
    Setup.destroy();
    globalThis.localStorage.removeItem(NUDGE_KEY);
  }
});

test('DEF-4: when the browser refuses storage the dismissal still holds for the page, and junk in storage is ignored', async () => {
  const realStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  try {
    globalThis.localStorage.setItem(NUDGE_KEY, '{"not":"a list"}');
    const junk = await mountSetup(DONE());
    assert.ok(nudgeOf(junk.container) && nudgeOf(junk.container).hidden === false, 'junk in storage does not hide it');
    Setup.destroy();
    globalThis.localStorage.setItem(NUDGE_KEY, 'not json at all');
    const junk2 = await mountSetup(DONE());
    assert.equal(nudgeOf(junk2.container).hidden, false);
    Setup.destroy();
    // storage that refuses the nudge key (the token the fake fetch writes still goes through)
    const real = globalThis.localStorage;
    const refuse = (k) => { if (k === NUDGE_KEY) throw new Error('storage disabled'); };
    Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
      getItem: (k) => { refuse(k); return real.getItem(k); }, setItem: (k, v) => { refuse(k); real.setItem(k, v); }, removeItem: (k) => real.removeItem(k), clear: () => real.clear(),
    } });
    const blocked = await mountSetup(DONE());
    assert.equal(nudgeOf(blocked.container).hidden, false);
    findAll(nudgeOf(blocked.container), (n) => n.tagName === 'BUTTON')[0].click();
    await tick();
    assert.equal(nudgeOf(blocked.container).hidden, true, 'hidden even though nothing could be stored');
    Setup.destroy();
    const remount = await mountSetup(DONE());
    assert.equal(nudgeOf(remount.container).hidden, true, 'and it stays hidden when the Timeline is opened again');
    Setup.destroy();
  } finally {
    Object.defineProperty(globalThis, 'localStorage', realStorage);
    SetupMod._resetDismissals();
  }
});

test('DEF-4: the nudge shows the daemon text as inert text and is not rebuilt by a status that changed nothing', async () => {
  globalThis.localStorage.removeItem(NUDGE_KEY);
  const evil = '<img src=x onerror=alert(1)> javascript:alert(1)';
  const rows = DONE().map((r) => (r.id === 'vscode' ? { ...r, detail: evil } : r));
  const { container, set } = await mountSetup(rows);
  try {
    const nudge = nudgeOf(container);
    assert.equal(findAll(nudge, (n) => n.tagName === 'IMG').length, 0);
    assert.ok(nudge.textContent.includes('<img src=x onerror=alert(1)>'));
    const button = findAll(nudge, (n) => n.tagName === 'BUTTON')[0];
    set(rows.map((r) => ({ ...r })));
    const { refreshStatus } = await import('../../kiply/web/ui.js');
    await refreshStatus();
    await tick();
    assert.equal(findAll(nudgeOf(container), (n) => n.tagName === 'BUTTON')[0], button, 'the same button node (a rebuild would drop its focus)');
    // the daemon flips the row to ok (the user applied the setup in Settings): the nudge goes away by itself
    set(DONE().map((r) => (r.id === 'vscode' ? { id: 'vscode', state: 'ok', detail: 'window.title is set', action: null } : r)));
    await refreshStatus();
    await tick();
    assert.equal(nudgeOf(container).hidden, true);
  } finally {
    Setup.destroy();
  }
});

test('DEF-4: a daemon that cannot be reached shows the card, never the nudge', async () => {
  globalThis.localStorage.removeItem(NUDGE_KEY);
  resetBody();
  installFetch({});
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Setup.render(container);
  await tick();
  try {
    assert.ok(!nudgeOf(container) || nudgeOf(container).hidden === true);
  } finally {
    Setup.destroy();
  }
});

// ------------------------------------------------------------------------------------------------ DEF-5: time already recorded
// window.title only fixes future samples: time recorded as "VS Code · (none)" stays as it is. Say so before applying, and
// after applying point at the Assign view, where it can be assigned.

const dialogsNow = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');
const buttonsNamed = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.trim().startsWith(text));

async function mountSettingsWithVscode({ applyFails = false } = {}) {
  resetBody();
  let configured = false;
  const calls = installFetch({
    'GET /api/settings': () => ({ openproject: { base_url: 'https://op.example.org', api_key_set: false, allowed_project_ids: [100], trusted_hosts: [] }, tracking: {}, meetings: {}, push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {} }),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured, has_window_title: configured, can_apply: !configured, settings_path: '/x/settings.json', diff_preview: '+  "window.title": "${folderName}"' }),
    'POST /api/integrations/vscode/apply': () => {
      if (applyFails) return { __status: 409, json: { error: { code: 'vscode_not_applied', message: 'nothing was changed', details: {} } } };
      configured = true;
      return { ok: true, backup: '/x/settings.json.20260101.bak' };
    },
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  return { container, calls };
}

const followUp = (container) => byClass(container, 'vscode-followup')[0];

test('DEF-5: the Apply dialog says that time already recorded in untitled windows is not changed', async () => {
  const { container } = await mountSettingsWithVscode();
  try {
    buttonsNamed(container, 'Set up VS Code')[0].click();
    await tick();
    const dlg = dialogsNow()[0];
    assert.ok(dlg, 'the confirmation dialog');
    assert.match(dlg.textContent, /already recorded/i);
    assert.match(dlg.textContent, /\(none\)/);
    assert.equal(followUp(container), undefined, 'no follow-up before anything was applied');
    buttonsNamed(dlg, 'Cancel')[0].click();
    await tick();
    assert.equal(followUp(container), undefined, 'cancelling leaves no follow-up');
  } finally {
    Settings.destroy();
  }
});

test('DEF-5: after a successful apply the section offers the Assign view for the time already recorded as "VS Code · (none)"', async () => {
  const { container, calls } = await mountSettingsWithVscode();
  try {
    buttonsNamed(container, 'Set up VS Code')[0].click();
    await tick();
    buttonsNamed(dialogsNow()[0], 'Apply this change')[0].click();
    await tick(40);
    assert.equal(calls.filter((c) => c.method === 'POST' && c.path === '/api/integrations/vscode/apply').length, 1);
    assert.match(container.textContent, /VS Code already shows the folder name/, 'the block now says it is done');
    const note = followUp(container);
    assert.ok(note, 'a follow-up stays on screen (a toast would be gone in seconds)');
    assert.match(note.textContent, /already recorded/i);
    assert.match(note.textContent, /VS Code · \(none\)/);
    assert.match(note.textContent, /unassigned/i);
    const links = findAll(note, (n) => n.tagName === 'A');
    assert.equal(links.length, 1);
    assert.equal(links[0].getAttribute('href'), '#/assign', 'an in-app link to the Assign view');
    assert.equal(links[0].getAttribute('target'), null);
  } finally {
    Settings.destroy();
  }
});

test('DEF-5: a refused apply leaves no follow-up, and a fresh Settings page does not repeat it', async () => {
  const failed = await mountSettingsWithVscode({ applyFails: true });
  try {
    buttonsNamed(failed.container, 'Set up VS Code')[0].click();
    await tick();
    buttonsNamed(dialogsNow()[0], 'Apply this change')[0].click();
    await tick(40);
    assert.equal(followUp(failed.container), undefined, 'nothing was changed, so there is nothing to follow up');
  } finally {
    Settings.destroy();
  }
  const ok = await mountSettingsWithVscode();
  try {
    buttonsNamed(ok.container, 'Set up VS Code')[0].click();
    await tick();
    buttonsNamed(dialogsNow()[0], 'Apply this change')[0].click();
    await tick(40);
    assert.ok(followUp(ok.container));
  } finally {
    Settings.destroy();
  }
  const again = await mountSettingsWithVscode();
  try {
    assert.equal(followUp(again.container), undefined, 'a user who set VS Code up long ago is not told again');
  } finally {
    Settings.destroy();
  }
});

test('Settings > Integrations: when window.title is already set the VS Code block says so, with no error and no stray "null"', async () => {
  resetBody();
  installFetch({
    'GET /api/settings': () => ({ openproject: { base_url: 'https://op.example.org', api_key_set: false, allowed_project_ids: [100], trusted_hosts: [] }, tracking: {}, meetings: {}, push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {} }),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, has_window_title: true, can_apply: false, settings_path: '/x/settings.json' }),
    // the Claude Code block follows the VS Code one in the same section (its own tests: view-agents.test.mjs)
    'GET /api/integrations/claude-code': () => ({ installed: true, partial: false, can_apply: false, can_uninstall: true, settings_path: '~/.claude/settings.json', install_command: 'kiply hook install', uninstall_command: 'kiply hook uninstall', last_event_age_s: null, ignored: false }),
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  try {
    const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-integrations')[0];
    const vs = sec.textContent.slice(sec.textContent.indexOf('VS CodeA multi-root'));
    assert.match(vs, /VS Code already shows the folder name/);
    assert.match(vs, /Settings file: \/x\/settings\.json/);
    assert.doesNotMatch(vs, /Try again/);
    assert.doesNotMatch(vs, /null|undefined/, 'a null child must never reach append() (a browser writes it as the text "null")');
    assert.equal(buttonsNamed(sec, 'Set up VS Code').length, 0, 'nothing left to set up');
  } finally {
    Settings.destroy();
  }
});

test('Appearance: choosing a theme announces it as kiply:set-theme, the event the shell listens for', async () => {
  const { container } = await mountSettingsWithVscode();
  const heard = [];
  const listener = (e) => heard.push(e.detail.mode);
  globalThis.document.addEventListener('kiply:set-theme', listener);
  try {
    const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-appearance')[0];
    const select = findAll(sec, (n) => n.tagName === 'SELECT')[0];
    assert.ok(select, 'the theme select is in the Appearance section');
    select.value = 'dark';
    select.dispatchEvent(fakeEvent('change'));
    assert.deepEqual(heard, ['dark']);
  } finally {
    globalThis.document.removeEventListener('kiply:set-theme', listener);
    Settings.destroy();
  }
});
