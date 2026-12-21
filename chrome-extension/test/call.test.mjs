// The Teams call in the extension: the pure helpers (lib/call.js), how the payload builder attaches it (lib/privacy.js) and the line
// the options page shows. No browser needed:  node --test chrome-extension/test/
import test from 'node:test';
import assert from 'node:assert/strict';

import { CALL_STALE_S, TEAMS_HOSTS, callFor, cleanCall, isTeamsUrl, originOf, teamsLine } from '../lib/call.js';
import { buildPayload, sanitizeTab } from '../lib/privacy.js';

const S = { sendQueryStrings: false, trackIncognito: false, label: '' };
const TEAMS = 'https://teams.cloud.microsoft/v2/';
const entry = (o = {}) => ({ name: 'test', origin: 'https://teams.cloud.microsoft', ts: 1, ...o });
const tab = (o = {}) => ({ id: 3, index: 0, active: true, pinned: false, audible: false, url: TEAMS, title: 'Calendar | Microsoft Teams', ...o });

test('isTeamsUrl: https pages on the Teams hosts and their subdomains only', () => {
  for (const host of TEAMS_HOSTS) assert.equal(isTeamsUrl(`https://${host}/v2/`), true, host);
  assert.equal(isTeamsUrl('https://eu.teams.microsoft.com/v2/'), true);
  for (const u of ['http://teams.microsoft.com/', 'https://teams.microsoft.com.evil.example/', 'https://notteams.microsoft.com/', 'https://example.com/teams.microsoft.com', 'chrome://settings', '', 'nope', null, undefined]) {
    assert.equal(isTeamsUrl(u), false, String(u));
  }
});

test('originOf', () => {
  assert.equal(originOf('https://teams.cloud.microsoft/v2/?x=1#y'), 'https://teams.cloud.microsoft');
  assert.equal(originOf('nope'), null);
});

test('cleanCall: in a call with one clean line of text as the name, a call key and the title at the start, or no call', () => {
  const none = { name: null, key: null, title: null };
  assert.deepEqual(cleanCall({ name: 'test' }), { ...none, name: 'test' });
  assert.deepEqual(cleanCall({ name: null }), none);
  assert.deepEqual(cleanCall({}), none, 'an object is a call, with no name');
  assert.deepEqual(cleanCall({ name: '  Weekly \n\t sync\u202e\u200b ' }).name, 'Weekly sync', 'one line, no bidi or zero-width characters');
  assert.ok(cleanCall({ name: 'x'.repeat(5000) }).name.length <= 512, 'bounded');
  assert.deepEqual(cleanCall({ name: 7 }), none);
  assert.deepEqual(cleanCall({ name: 'ok', people: ['a'], chat: 'secret' }), { ...none, name: 'ok' }, 'nothing but the known fields is passed on');
  assert.deepEqual(cleanCall({ key: 'k3y9:12', title: 'Chat | Ana | Microsoft Teams' }), { name: null, key: 'k3y9:12', title: 'Chat | Ana | Microsoft Teams' });
  for (const bad of ['k:x', 'k y:1', `${'x'.repeat(41)}:1`, ':1', 'k:', 'k:1:2', 5]) assert.equal(cleanCall({ key: bad }).key, null, String(bad));
  for (const junk of [null, undefined, 'text', 5, true]) assert.equal(cleanCall(junk), null, String(junk));
});

test('callFor: only on a Teams page and only while the tab still shows the origin the call was read on', () => {
  assert.deepEqual(callFor(tab(), TEAMS, entry()), { name: 'test', key: null, title: null });
  assert.deepEqual(callFor(tab({ active: false }), TEAMS, entry()).name, 'test', 'a call goes on in a background tab');
  assert.equal(callFor(tab(), TEAMS, null), null);
  assert.equal(callFor(tab(), null, entry()), null);
  assert.equal(callFor(tab({ url: 'https://example.com/' }), 'https://example.com/', entry()), null, 'not a Teams page');
  assert.equal(callFor(tab({ url: 'https://teams.microsoft.com/v2/' }), 'https://teams.microsoft.com/v2/', entry()), null, 'another Teams origin than the one it was read on');
});

test('sanitizeTab attaches the call to a Teams tab, never to another and never from a private window', () => {
  assert.deepEqual(sanitizeTab(tab(), false, S, null, entry({ key: 'p1:2' })).call, { name: 'test', key: 'p1:2', title: null });
  assert.ok(!('call' in sanitizeTab(tab(), false, S, null, null)));
  assert.ok(!('call' in sanitizeTab(tab({ url: 'https://example.com/a' }), false, S, null, entry())));
  assert.ok(!('call' in sanitizeTab(tab(), true, S, null, entry())), 'a private window shows nothing');
  assert.ok(!('mail' in sanitizeTab(tab(), false, S, null, entry())), 'it is not a message');
});

test('buildPayload: the call of a tab goes on that tab only, and nothing without the map', () => {
  const win = { id: 1, type: 'app', focused: true, incognito: false, state: 'normal', tabs: [tab({ id: 3 }), tab({ id: 4, active: false, url: 'https://example.com/' })] };
  const base = { windows: [win], settings: S, instance: 'i', ts: 5, reason: 'x', lastFocusedId: 1 };
  const withCall = buildPayload({ ...base, calls: { 3: entry(), 4: entry() } });
  assert.deepEqual(withCall.windows[0].tabs.map((t) => (t.call ? t.call.name : null)), ['test', null]);
  const without = buildPayload(base);
  assert.deepEqual(without.windows[0].tabs.map((t) => 'call' in t), [false, false]);
});

test('teamsLine says what the last report found without any text of it', () => {
  assert.match(teamsLine(false, null), /Off/);
  assert.match(teamsLine(true, null), /^On\. Open Teams/);
  const t0 = 1000;
  assert.match(teamsLine(true, { ts: t0, call: false, named: false }, t0 + 5), /not in a call/);
  assert.match(teamsLine(true, { ts: t0, call: true, named: true }, t0 + 5), /in a call, meeting name found/);
  assert.match(teamsLine(true, { ts: t0, call: true, named: false }, t0 + 5), /no meeting name on the page/);
  assert.equal(CALL_STALE_S, 180);
});

test('teamsLine warns about Teams tabs that have no script (open before the extension was updated)', () => {
  const t0 = 1000;
  assert.match(teamsLine(true, null, t0, { open: 1, running: 0 }), /1 Teams tab is open without the script: reload it/);
  assert.match(teamsLine(true, { ts: t0, call: false, named: false }, t0 + 5, { open: 3, running: 1 }), /not in a call\. 2 Teams tabs are open without the script: reload them/);
  assert.doesNotMatch(teamsLine(true, null, t0, { open: 2, running: 2 }), /without the script/);
  assert.doesNotMatch(teamsLine(true, null, t0, { open: 0, running: 0 }), /without the script/);
  assert.doesNotMatch(teamsLine(true, null, t0, null), /without the script/);
  assert.doesNotMatch(teamsLine(false, null, t0, { open: 1, running: 0 }), /without the script/, 'off: nothing to reload');
});
