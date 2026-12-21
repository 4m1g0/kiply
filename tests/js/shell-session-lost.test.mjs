// After the session is lost (a 401), the page must go quiet for a screen reader:
//  * the status poll stops (it used to fire kiply:unauthorized every 8 s, and every one rebuilt the pair screen and moved the
//    focus to its heading), and a new pairing starts it again;
//  * a pair screen that is already shown is neither rebuilt nor focused again;
//  * #view is not a live region (it re-read whole sections on every route change and on the Timeline's refresh): a route
//    change is announced by the small #route-status region, with the view's title only.
// Boots the real app.js on a fake DOM.
// Run: node --test tests/js/shell-session-lost.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { findAll, installFakeDom } from './view-fakedom.mjs';

installFakeDom();
const doc = globalThis.document;
for (const id of ['nav', 'chip-slot', 'tools', 'main', 'setup-slot', 'view', 'route-status']) {
  const e = doc.createElement('div');
  e.setAttribute('id', id);
  doc.body.appendChild(e);
}
const winHandlers = new Map();
const unauthorized = [];
globalThis.addEventListener = (type, fn) => winHandlers.set(type, fn);
globalThis.removeEventListener = (type) => winHandlers.delete(type);
globalThis.dispatchEvent = (ev) => {
  if (ev.type === 'kiply:unauthorized') unauthorized.push(ev);
  const fn = winHandlers.get(ev.type);
  if (fn) fn(ev);
  return true;
};
globalThis.history = {
  replaceState(_state, _title, url) { // like the browser: the address changes, no hashchange event
    const i = String(url).indexOf('#');
    globalThis.location.hash = i >= 0 ? String(url).slice(i) : '';
  },
};
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const settle = (ms = 80) => new Promise((r) => setTimeout(r, ms));

let session = 'ok'; // 'ok': every request is answered; 'gone': every authenticated request gets 401
globalThis.fetch = async (url) => {
  const path = new URL(String(url), 'http://127.0.0.1:8731').pathname;
  const reply = (status, json) => ({ ok: status < 400, status, headers: { get: () => null }, text: async () => JSON.stringify(json) });
  if (path === '/api/session') return reply(200, { token: 'c'.repeat(64) });
  if (session === 'gone') return reply(401, { error: { code: 'unauthorized', message: 'bad token' } });
  if (path === '/api/status') return reply(200, { tracker: { state: 'tracking' } });
  return reply(200, {});
};

globalThis.localStorage.setItem('kiply.ui_token', 'a'.repeat(64));
globalThis.location.hash = '#/rules';
const UI = await import('../../kiply/web/ui.js');
test.after(() => UI.stopStatusPolling());

test('index.html: #view is not a live region; #route-status is a small polite one', () => {
  const html = readFileSync(new URL('../../kiply/web/index.html', import.meta.url), 'utf8');
  const view = /<div id="view"[^>]*>/.exec(html)[0];
  assert.doesNotMatch(view, /aria-live/);
  const live = /<div id="route-status"[^>]*>/.exec(html)[0];
  assert.match(live, /aria-live="polite"/);
  assert.match(live, /class="sr-only"/);
});

test('a route change is announced with the title of the view only', async () => {
  await import('../../kiply/web/app.js');
  await settle();
  const live = doc.getElementById('route-status');
  assert.equal(live.textContent, 'Rules');
  assert.equal(UI.isStatusPolling(), true);
  globalThis.location.hash = '#/push';
  await winHandlers.get('hashchange')();
  await settle();
  assert.equal(live.textContent, 'Push');
});

test('after a 401 the poll stops, and the pair screen is built and focused once', async () => {
  session = 'gone';
  await UI.refreshStatus();
  await winHandlers.get('hashchange')(); // api.js set location.hash = '#/pair'
  await settle();
  assert.equal(UI.isStatusPolling(), false, 'no poll keeps answering 401');
  const view = doc.getElementById('view');
  const section = findAll(view, (n) => n.tagName === 'SECTION')[0];
  assert.match(section.textContent, /Pair this browser with Kiply/);
  assert.match(section.textContent, /Your session ended/);
  const heading = findAll(section, (n) => n.tagName === 'H1')[0];
  assert.equal(doc.activeElement, heading);
  assert.equal(doc.getElementById('route-status').textContent, '', 'the last view is no longer announced');
  // the user moved on in the screen (to the Copy button); a late 401 of another request must not pull the focus back
  const copy = findAll(section, (n) => n.tagName === 'BUTTON')[0];
  copy.focus();
  const before = unauthorized.length;
  await UI.refreshStatus();
  winHandlers.get('kiply:unauthorized')();
  await winHandlers.get('hashchange')();
  await settle();
  assert.ok(unauthorized.length > before);
  assert.equal(findAll(view, (n) => n.tagName === 'SECTION')[0], section, 'the same screen, not a rebuilt one');
  assert.equal(doc.activeElement, copy);
});

test('a new pairing starts the poll again', async () => {
  session = 'ok';
  globalThis.location.hash = '#nonce=abcdefgh12345678';
  await winHandlers.get('hashchange')();
  await settle(400);
  assert.equal(UI.isStatusPolling(), true);
  assert.equal(doc.getElementById('route-status').textContent, 'Timeline');
  // leave through the pair screen: it destroys the Timeline and its refresh timer, so the test process can end
  globalThis.location.hash = '#/pair';
  await winHandlers.get('hashchange')();
  UI.stopStatusPolling();
});
