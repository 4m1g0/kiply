// The Search tab: an empty result names the real reason. Found with the real daemon: the typeahead only searches the allowed
// projects, so a key of another department finds nothing by design and the old text ("No work packages found") hid why.
// Run: node --test tests/js/wp-picker-search.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const P = await import('../../kiply/web/wp_picker.js');

test('a slow first panel does not replace the Search tab, and an empty search says that only the allowed projects are searched', async () => {
  resetBody();
  // "My tasks" is the first panel and is still loading when the user goes to Search (a slow OpenProject): it must not replace it.
  installFetch({ 'GET /api/op/work-packages': (q) => (q.scope === 'mine' ? new Promise((r) => setTimeout(() => r({ work_packages: [] }), 120)) : { work_packages: [] }) });
  const picker = P.createWpPicker({});
  globalThis.document.body.appendChild(picker.node);
  findAll(picker.node, (n) => n.tagName === 'BUTTON' && n.getAttribute('role') === 'tab' && n.textContent.trim() === 'Search')[0].click();
  const input = findAll(picker.node, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'search')[0];
  input.value = 'OTH-1';
  input.dispatchEvent(fakeEvent('input'));
  await new Promise((r) => setTimeout(r, 500));
  assert.ok(findAll(picker.node, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'search').length === 1, 'the search box is still on screen');
  assert.ok(picker.node.textContent.includes('Nothing found in the allowed projects. Check the spelling or the key.'), picker.node.textContent);
});
