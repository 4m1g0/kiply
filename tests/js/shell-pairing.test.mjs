// The pair screen keeps telling the user why it is shown. When the daemon rejects the token, api.js sets location.hash to
// "#/pair" and fires kiply:unauthorized: the handler explains ("Your session ended") and the hashchange that follows used to
// re-render the same screen with no explanation. Boots the real app.js against a fake DOM (no token, so nothing else mounts).
// Run: node --test tests/js/shell-pairing.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { installFakeDom } from './view-fakedom.mjs';

installFakeDom();
const doc = globalThis.document;
for (const id of ['nav', 'chip-slot', 'tools', 'main', 'setup-slot', 'view']) {
  const e = doc.createElement('div');
  e.setAttribute('id', id);
  doc.body.appendChild(e);
}
const winHandlers = new Map();
globalThis.addEventListener = (type, fn) => winHandlers.set(type, fn);
globalThis.removeEventListener = (type) => winHandlers.delete(type);
globalThis.history = { replaceState() {} };
globalThis.localStorage.removeItem('kiply.ui_token');
const settle = (ms = 20) => new Promise((r) => setTimeout(r, ms));

test('pair screen: a fresh browser sees the instructions and no error notice', async () => {
  await import('../../kiply/web/app.js');
  await settle();
  const view = doc.getElementById('view');
  assert.match(view.textContent, /Pair this browser with Kiply/);
  assert.ok(view.textContent.includes('kiply open'));
  assert.ok(!view.textContent.includes('session ended'));
  assert.ok(winHandlers.has('kiply:unauthorized') && winHandlers.has('hashchange'));
});

test('pair screen: the "session ended" explanation survives the router re-running after the hash change', async () => {
  const view = doc.getElementById('view');
  winHandlers.get('kiply:unauthorized')();
  assert.ok(view.textContent.includes('Your session ended'));
  globalThis.location.hash = '#/pair';
  await winHandlers.get('hashchange')();
  await settle();
  assert.ok(view.textContent.includes('Your session ended'), 'the explanation must not be replaced by a bare pair screen');
  assert.ok(view.textContent.includes('kiply open'));
});
