// Settings > Data: the purge preview and the scrub answer.
//  * a preview describes exactly the day that "Delete" then deletes, even when the field changes while the daemon answers
//  * the scrub table names the copies a scrub also deletes (screenshots, proposals from Claude, undo records)
// Run: node --test tests/js/view-settings-data.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const Settings = (await import('../../kiply/web/views/settings.js')).default;

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const SETTINGS = () => ({
  openproject: { base_url: 'https://openproject.acme.example', api_key_set: false, api_key_source: null, allowed_project_ids: [100], trusted_hosts: ['openproject.acme.example'] },
  tracking: { ignore_apps: [], ignore_domains: [], redact_title_globs: [], no_title_apps: [], no_title_domains: [], pwa_apps: {}, retention_days: 180 },
  meetings: { calendar_ics_display: [], calendar_ics: [], teams_title_patterns: [], outlook_title_patterns: [] },
  push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {}, mcp: { enabled: false, exclude_apps: [] },
});
const PURGE = (before) => ({ dry_run: true, before, counts: { segments: 4, window_spans: 9 }, total: 13, unpushed_assigned_s: 0, screenshots: 0 });

async function mount(routes) {
  resetBody();
  const calls = installFetch({
    'GET /api/settings': () => SETTINGS(),
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
    ...routes,
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-data')[0];
  const button = (label) => findAll(globalThis.document.body, (n) => n.tagName === 'BUTTON' && n.textContent === label)[0];
  const dateField = findAll(sec, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'date' && n.getAttribute('max') !== n.getAttribute('value'))
    .find((n) => /Delete everything before/.test(n.parentNode?.parentNode?.textContent || n.parentNode?.textContent || ''));
  return { sec, calls, button, dateField };
}

test('a preview that comes back after the day changed is dropped: no label, no counts, nothing to delete', async () => {
  let release = null;
  const ctx = await mount({
    'POST /api/maintenance/purge': (q, body) => new Promise((resolve) => { release = () => resolve(PURGE(body.before)); }),
  });
  try {
    assert.ok(ctx.dateField, 'the purge day field');
    ctx.dateField.value = '2026-01-01';
    ctx.dateField.dispatchEvent(fakeEvent('change'));
    ctx.button('Preview (dry run)').click();
    await tick();
    ctx.dateField.value = '2026-03-01'; // typed while the daemon answers: only "input" fires
    ctx.dateField.dispatchEvent(fakeEvent('input'));
    release();
    await tick();
    assert.doesNotMatch(ctx.sec.textContent, /Dry run/);
    assert.equal(ctx.button('Delete…').disabled, true, 'nothing was previewed for the day in the field');
  } finally {
    Settings.destroy?.();
  }
});

test('a preview names the day it was made for, and Delete deletes exactly that day', async () => {
  const ctx = await mount({ 'POST /api/maintenance/purge': (q, body) => (body.confirm ? { ...PURGE(body.before), dry_run: false } : PURGE(body.before)) });
  try {
    ctx.dateField.value = '2026-01-01';
    ctx.dateField.dispatchEvent(fakeEvent('change'));
    ctx.button('Preview (dry run)').click();
    await tick();
    assert.match(ctx.sec.textContent, /Dry run: this is what deleting everything before .*1.*2026 would remove/);
    assert.equal(ctx.button('Delete…').disabled, false);
    // a new day typed after the preview: the old preview is gone
    ctx.dateField.value = '2026-02-01';
    ctx.dateField.dispatchEvent(fakeEvent('input'));
    assert.equal(ctx.button('Delete…').disabled, true);
    assert.doesNotMatch(ctx.sec.textContent, /Dry run/);
    ctx.button('Preview (dry run)').click();
    await tick();
    ctx.button('Delete…').click();
    await tick();
    ctx.button('Delete data').click();
    await tick();
    const purges = ctx.calls.filter((c) => c.path === '/api/maintenance/purge').map((c) => c.body);
    assert.deepEqual(purges, [{ before: '2026-01-01', confirm: false }, { before: '2026-02-01', confirm: false }, { before: '2026-02-01', confirm: true }]);
  } finally {
    Settings.destroy?.();
  }
});

test('the scrub table names the screenshots, proposals and undo records it deleted', async () => {
  const answer = { dry_run: false, mode: 'text', counts: { segments: 2, cache: 0, screenshots: 1, proposals: 3, undo_log: 1 }, deleted: 5, neutralised: 2, neutralised_s: 120, wal_truncated: true, matched_not_removed: { rules: [], manual_assignments: 0, pushes: 0 } };
  const ctx = await mount({ 'POST /api/maintenance/scrub': () => answer });
  try {
    const input = findAll(ctx.sec, (n) => n.tagName === 'INPUT' && n.getAttribute('aria-label') === 'Text to scrub')[0];
    input.value = 'topsecret';
    ctx.button('Remove matching rows').click();
    await tick();
    const both = findAll(globalThis.document.body, (n) => n.tagName === 'BUTTON' && n.textContent === 'Remove matching rows');
    assert.equal(both.length, 2, 'the section button and the one of the confirmation');
    both.at(-1).click();
    await tick();
    const rows = findAll(ctx.sec, (n) => n.tagName === 'TR').map((r) => r.textContent);
    assert.ok(rows.includes('screenshots1'), rows.join(' | '));
    assert.ok(rows.includes('proposals from Claude3'), rows.join(' | '));
    assert.ok(rows.includes('undo records of new rules1'), rows.join(' | '));
  } finally {
    Settings.destroy?.();
  }
});
