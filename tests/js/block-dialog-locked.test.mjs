// A manual block over locked time: the daemon answers POST /api/blocks with warnings:["block_overlaps_locked"] and
// locked_s, the seconds of the block that lie over locked time and so never count (SPEC 5.4a). The dialog must say so
// instead of announcing a block that is shorter than it looks. Run: node --test tests/js/block-dialog-locked.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { installFakeDom, installFetch, findAll, resetBody, fakeEvent } from './view-fakedom.mjs';

installFakeDom();
const UI = await import('../../kiply/web/ui.js');
const { openBlockDialog } = await import('../../kiply/web/assign_dialog.js');

const ts = (s) => new Date(s).getTime() / 1000;
const START = ts('2026-11-30T13:00:00');
const END = ts('2026-11-30T14:00:00');

/** Open the real dialog, type a title, submit, and return the text of every toast that appeared. */
async function addBlock(response) {
  const sent = [];
  installFetch({ 'POST /api/blocks': (_q, body) => { sent.push(body); return response; } });
  resetBody();
  const done = openBlockDialog({ start: START, end: END });
  const title = findAll(document.body, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'text')[0];
  assert.ok(title, 'the dialog has a title field');
  title.value = 'Lunch with client';
  findAll(document.body, (n) => n.tagName === 'FORM')[0].dispatchEvent(fakeEvent('submit'));
  await new Promise((r) => setTimeout(r, 30));
  const toasts = findAll(document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast')).map((t) => t.textContent);
  for (const t of findAll(document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('toast'))) {
    findAll(t, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification')[0]?.click();
  }
  await Promise.race([done, new Promise((r) => setTimeout(r, 50))]);
  return { sent, toasts };
}

test('lockedBlockText states the seconds that do not count, and still says something without a usable number', () => {
  assert.equal(UI.lockedBlockText(900), '15m of this block is locked time. Locked time never counts, so it is not part of the block.');
  assert.match(UI.lockedBlockText(3725), /^1h 02m of this block/);
  for (const bad of [0, 0.4, -5, NaN, undefined, null, 'x']) assert.match(UI.lockedBlockText(bad), /^Part of this block is locked time\. Locked time never counts/);
});

test('adding a block over locked time tells the user how much of it is locked and will not count (D1)', async () => {
  const { sent, toasts } = await addBlock({ meeting: { id: 5, start: START, end: END, title: 'Lunch with client', app: 'manual', seconds: 3600 }, meetings: [], warnings: ['block_overlaps_locked'], locked_s: 900 });
  assert.equal(sent.length, 1);
  assert.ok(toasts.some((t) => /Block added/.test(t)), toasts.join(' | '));
  assert.ok(toasts.some((t) => t.includes('15m of this block is locked time') && /never counts/.test(t)), toasts.join(' | '));
});

test('a block with no locked time gets no locked warning', async () => {
  const { toasts } = await addBlock({ meeting: { id: 6, start: START, end: END, title: 'Lunch with client', app: 'manual', seconds: 3600 }, meetings: [], warnings: [], locked_s: 0 });
  assert.ok(toasts.some((t) => /Block added/.test(t)), toasts.join(' | '));
  assert.ok(!toasts.some((t) => /locked/i.test(t)), toasts.join(' | '));
  // an older daemon that does not know the field behaves as before
  const old = await addBlock({ meeting: { id: 7, start: START, end: END, title: 'x', app: 'manual' } });
  assert.ok(!old.toasts.some((t) => /locked/i.test(t)), old.toasts.join(' | '));
});

test('the warning code alone is enough to warn, even if the seconds are missing', async () => {
  const { toasts } = await addBlock({ meeting: { id: 8, start: START, end: END, title: 'x', app: 'manual' }, warnings: ['block_overlaps_locked'] });
  assert.ok(toasts.some((t) => /^Part of this block is locked time/.test(t)), toasts.join(' | '));
});
