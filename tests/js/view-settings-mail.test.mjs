// Settings > Tracking: the switch for the subject and recipients of the mail that is open in any client (tracking.mail_details).
//  * it is shown, on by default, and says what it records and that already recorded messages stay
//  * switching it off and saving sends exactly that one key; nothing else changes
// Run: node --test tests/js/view-settings-mail.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeEvent, findAll, installFakeDom, installFetch, resetBody } from './view-fakedom.mjs';

installFakeDom();
globalThis.scrollTo = () => {};
globalThis.scrollY = 0;
const Settings = (await import('../../kiply/web/views/settings.js')).default;

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
const SETTINGS = (details) => ({
  openproject: { base_url: 'https://op.example.org', api_key_set: false, api_key_source: null, allowed_project_ids: [100], trusted_hosts: ['op.example.org'] },
  tracking: { ignore_apps: [], ignore_domains: [], redact_title_globs: [], no_title_apps: ['outlook'], no_title_domains: [], pwa_apps: {}, mail_details: details },
  meetings: { calendar_ics_display: [], calendar_ics: [], teams_title_patterns: [], outlook_title_patterns: [] },
  push: {}, git: { roots: [] }, github: {}, ui: {}, integrations: {}, mcp: { enabled: false, exclude_apps: [] },
});

async function mount(details) {
  resetBody();
  const puts = [];
  installFetch({
    'GET /api/settings': () => JSON.parse(JSON.stringify(SETTINGS(details))),
    'PUT /api/settings': async (q, body) => { puts.push(body); return { restart_required: false }; },
    'GET /api/diagnostics/titles': () => ({ titles: [] }),
    'GET /api/integrations/vscode': () => ({ configured: true, settings_path: '/x/settings.json' }),
  });
  const container = globalThis.document.createElement('div');
  globalThis.document.body.appendChild(container);
  await Settings.render(container);
  await tick();
  const sec = findAll(container, (n) => n.getAttribute('id') === 'sec-tracking')[0];
  const label = findAll(sec, (n) => n.tagName === 'LABEL' && /mail I have open/.test(n.textContent))[0];
  return { sec, label, box: label && findAll(label, (n) => n.tagName === 'INPUT')[0], form: findAll(sec, (n) => n.tagName === 'FORM')[0], puts };
}

test('the switch is shown, on by default, and explains what it records', async () => {
  const ctx = await mount(true);
  assert.ok(ctx.box, 'the checkbox is in Settings > Tracking');
  assert.equal(ctx.box.checked, true);
  const text = ctx.label.textContent;
  assert.match(text, /subject and recipients/);
  assert.match(text, /To: name@example\.com/);
  assert.match(text, /already recorded/i);
  for (const client of ['Outlook', 'Gmail', 'Thunderbird', 'Evolution', 'Geary']) assert.match(text, new RegExp(client));
  assert.match(text, /never the body/);
});

test('the switch shows off when the saved value is false', async () => {
  const off = await mount(false);
  assert.equal(off.box.checked, false);
});

test('switching it off and saving sends only that key', async () => {
  const ctx = await mount(true);
  ctx.box.checked = false;
  ctx.box.dispatchEvent(fakeEvent('change'));
  ctx.form.dispatchEvent(fakeEvent('submit'));
  await tick(40);
  assert.equal(ctx.puts.length, 1);
  assert.deepEqual(ctx.puts[0], { tracking: { mail_details: false } });
});
