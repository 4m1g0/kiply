// The Day view assigns what was ticked in the activities of a selected range: the dialog gets the clauses and a `window`, and the
// request carries the window instead of a scope, so the daemon assigns only the matching time inside the selection.
// Run: node --test tests/js/assign-window.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, fakeEvent, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
const { openAssignDialog } = await import('../../kiply/web/assign_dialog.js');
const UI = await import('../../kiply/web/ui.js');

const github = { app: 'chrome', domain: 'github.com', url: { op: 'prefix', value: 'https://github.com/AcmeLabs/web-portal' } };
const atlas = { app: 'vscode', project: 'atlas' };
const wp = { id: 4217, key: 'APEX-17', subject: 'CSV export', project: 'atlas', can_log_time: true, in_scope: true };
const WINDOW = { start: 1_795_000_000, end: 1_795_003_600 };

async function submit(options) {
  const sent = [];
  installFetch({ 'POST /api/assign': (_q, body) => { sent.push(body); return { affected_s: 600, created_rule_ids: [], created_manual_ids: [9], manual_count: 1, warnings: [] }; } });
  resetBody();
  const done = openAssignDialog(options);
  const form = findAll(document.body, (n) => n.tagName === 'FORM')[0];
  assert.ok(form, 'the dialog is open');
  form.dispatchEvent(fakeEvent('submit'));
  await new Promise((r) => setTimeout(r, 30));
  document.body.querySelector?.('dialog')?.close?.();
  await Promise.race([done, new Promise((r) => setTimeout(r, 50))]);
  return sent;
}

const descriptor = (clause, label, seconds) => ({ clause, label, seconds, checked: true });

test('with a window and no rule the request has the clauses and the window, and no scope', async () => {
  const sent = await submit({
    clauses: [descriptor(github, 'AcmeLabs/web-portal', 600), descriptor(atlas, 'atlas', 300)],
    window: WINDOW,
    seconds: 900,
    defaults: { wp, persist: false },
    scope: { from: '2026-12-01', to: '2026-12-01' },
  });
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0].window, WINDOW);
  assert.deepEqual(sent[0].clauses, [github, atlas]);
  assert.equal('scope' in sent[0], false, 'the window says where, the scope would widen it to the whole day');
  assert.equal('ranges' in sent[0], false);
  assert.equal(sent[0].persist, false);
});

test('with a window and a rule the window still goes with the clauses', async () => {
  const sent = await submit({ clauses: [descriptor(github, 'AcmeLabs/web-portal', 600)], window: WINDOW, seconds: 600, defaults: { wp, persist: true }, scope: { from: '2026-12-01', to: '2026-12-01' } });
  assert.equal(sent.length, 1);
  assert.equal(sent[0].persist, true);
  assert.deepEqual(sent[0].window, WINDOW);
  assert.deepEqual(sent[0].clauses, [github]);
});

test('without a window nothing changes: a clause assignment still carries its scope', async () => {
  const sent = await submit({ clauses: [descriptor(atlas, 'atlas', 300)], seconds: 300, defaults: { wp, persist: false }, scope: { from: '2026-12-01', to: '2026-12-02' } });
  assert.deepEqual(sent[0].scope, { from: '2026-12-01', to: '2026-12-02' });
  assert.equal('window' in sent[0], false);
});

test('a window is ignored when explicit ranges are given, and a bad one is not sent', async () => {
  const ranges = [{ start: WINDOW.start, end: WINDOW.start + 60, track: 'foreground' }];
  const both = await submit({ clauses: [descriptor(atlas, 'atlas', 60)], ranges, window: WINDOW, seconds: 60, defaults: { wp, persist: false } });
  assert.equal('window' in both[0], false);
  assert.equal(both[0].ranges.length, 1);
  const bad = await submit({ clauses: [descriptor(atlas, 'atlas', 60)], window: { start: 5, end: 5 }, seconds: 60, defaults: { wp, persist: false }, scope: { from: '2026-12-01', to: '2026-12-01' } });
  assert.equal('window' in bad[0], false);
  assert.deepEqual(bad[0].scope, { from: '2026-12-01', to: '2026-12-01' });
});

test('assignBodies keeps the window on every chunk of a long selection', () => {
  const clauses = Array.from({ length: 45 }, (_, i) => ({ app: 'chrome', domain: `site-${i}.com` }));
  const bodies = UI.assignBodies({ action: 'ignore', persist: false, clauses, window: WINDOW });
  assert.equal(bodies.length, 3);
  assert.deepEqual(bodies.map((b) => b.clauses.length), [20, 20, 5]);
  for (const b of bodies) assert.deepEqual(b.window, WINDOW, 'each call cuts its own clauses to the same time');
});
