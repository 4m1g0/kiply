// The Push view's history and recovery path against the REAL mock daemon (tests/web_mock_server.py on an ephemeral loopback
// port) through the real api.js: what the mock answers for in-flight rows, look-alike entries, mismatching entries, re-check and
// a ledger older than 31 days is what the view has to digest. Skipped when python3 or the mock is not available. The child
// process is ours and is always killed.
// Run: node --test tests/js/view-push-mock.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { findAll, installFakeDom, resetBody } from './view-fakedom.mjs';

const root = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const mock = join(root, 'tests', 'web_mock_server.py');
const havePython = !spawnSync('python3', ['--version'], { stdio: 'ignore' }).error;
const skip = !existsSync(mock) ? 'tests/web_mock_server.py is not present' : !havePython ? 'python3 is not available' : false;

function startMock() {
  return new Promise((resolve, reject) => {
    const child = spawn('python3', ['-I', mock, '--port', '0'], { stdio: ['ignore', 'pipe', 'pipe'], cwd: root });
    let out = '';
    const timer = setTimeout(() => {
      child.kill('SIGTERM');
      reject(new Error('the mock server did not start in time'));
    }, 8000);
    child.stdout.on('data', (b) => {
      out += b.toString();
      const m = out.match(/Mock Kiply daemon \(\w+\) on (http:\/\/127\.0\.0\.1:\d+)[\s\S]*?#nonce=([A-Za-z0-9_-]+)/);
      if (m) {
        clearTimeout(timer);
        resolve({ child, base: m[1], nonce: m[2] });
      }
    });
    child.on('error', (e) => {
      clearTimeout(timer);
      reject(e);
    });
    child.on('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`the mock server exited early (${code})`));
    });
  });
}

const hasClass = (n, c) => (n.attrs.get('class') || '').split(/\s+/).includes(c);
const byClass = (r, c) => findAll(r, (n) => hasClass(n, c));
const buttons = (r, text) => findAll(r, (n) => n.tagName === 'BUTTON' && n.textContent.trim().startsWith(text));
const dialogs = () => findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG');
const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
async function until(fn, what, ms = 4000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    const v = fn();
    if (v) return v;
    await tick(20);
  }
  throw new Error(`timed out waiting for ${what}`);
}

test('the Push history digests the recovery states of the mock daemon', { skip }, async (t) => {
  installFakeDom();
  globalThis.scrollTo = () => {};
  globalThis.scrollY = 0;
  const realFetch = globalThis.fetch;
  const { child, base, nonce } = await startMock();
  t.after(() => {
    child.removeAllListeners('exit');
    child.kill('SIGTERM');
  });
  globalThis.fetch = (url, init) => realFetch(new URL(url, base), init);
  t.after(() => {
    globalThis.fetch = realFetch;
  });
  const api = await import('../../kiply/web/api.js');
  const UI = await import('../../kiply/web/ui.js');
  const Push = (await import('../../kiply/web/views/push.js')).default;
  await api.pair(nonce);
  const control = async (path) => (await realFetch(new URL(path, base))).json();
  const dismissToasts = () => findAll(globalThis.document.body, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Dismiss notification').forEach((b) => b.click());

  async function mount(setup) {
    resetBody();
    await control('/__mock/reset');
    if (setup) await setup();
    const container = globalThis.document.createElement('div');
    globalThis.document.body.appendChild(container);
    await Push.render(container);
    await until(() => byClass(container, 'history-row').length > 0, 'the history rows');
    return container;
  }
  const rows = (c) => byClass(c, 'history-row');
  const unknownRow = (c) => rows(c).find((r) => /Outcome unknown/.test(r.textContent) || /Being sent now/.test(r.textContent));
  const done = () => {
    dismissToasts();
    Push.destroy();
  };

  await t.test('a look-alike entry: release is refused with the candidates, linking one marks the row created without any flag', async () => {
    const c = await mount(() => control('/__mock/ledger?case=lookalike&n=2'));
    try {
      buttons(unknownRow(c), 'Mark as not created')[0].click();
      await tick();
      buttons(dialogs()[0], 'Mark as not created')[0].click();
      const dlg = await until(() => dialogs()[0] && /look like this one/.test(dialogs()[0].textContent) && dialogs()[0], 'the look-alike dialog');
      assert.match(dlg.textContent, /#9876/);
      assert.match(dlg.textContent, /#9877/);
      buttons(dlg, 'Mark as created with entry #9876')[0].click();
      await until(() => rows(c).some((r) => /entry #9876/.test(r.textContent) && /Created/.test(r.textContent)), 'the row to be created with entry 9876');
      const log = (await control('/__mock/log')).requests.filter((r) => r[1].includes('/resolve'));
      assert.equal(log.length, 2, 'one refused release, one confirm');
    } finally {
      done();
    }
  });

  await t.test('a look-alike entry: Release anyway sends the acknowledgement and the risk stays on the row', async () => {
    const c = await mount(() => control('/__mock/ledger?case=lookalike'));
    try {
      buttons(unknownRow(c), 'Mark as not created')[0].click();
      await tick();
      buttons(dialogs()[0], 'Mark as not created')[0].click();
      const dlg = await until(() => dialogs()[0] && /look like this one|looks like this one/.test(dialogs()[0].textContent) && dialogs()[0], 'the look-alike dialog');
      buttons(dlg, 'Release anyway')[0].click();
      await until(() => rows(c).some((r) => /Released/.test(r.textContent) && /look-alike entries \(#9876\)/.test(r.textContent)), 'the released row with its risk note');
    } finally {
      done();
    }
  });

  await t.test('Re-check settles the row when exactly one look-alike exists and explains when none does', async () => {
    let c = await mount();
    try {
      buttons(unknownRow(c), 'Re-check')[0].click();
      await until(() => /no entry that matches/i.test(unknownRow(c)?.textContent || ''), 'the not-found answer');
      assert.match(unknownRow(c).textContent, /Outcome unknown/, 'nothing changed');
    } finally {
      done();
    }
    c = await mount(() => control('/__mock/ledger?case=lookalike'));
    try {
      buttons(unknownRow(c), 'Re-check')[0].click();
      await until(() => rows(c).some((r) => /entry #9876/.test(r.textContent) && /Created/.test(r.textContent)), 'the row to be settled as created');
    } finally {
      done();
    }
  });

  await t.test('an entry that differs: the mismatch is explained and needs the second confirmation', async () => {
    const c = await mount(() => control('/__mock/ledger?case=mismatch&fields=day,minutes'));
    try {
      buttons(unknownRow(c), 'Mark as created')[0].click();
      await tick();
      const form = dialogs()[0];
      findAll(form, (n) => n.tagName === 'INPUT')[0].value = '7777';
      buttons(form, 'Mark as created')[0].click();
      const dlg = await until(() => dialogs()[0] && /does not look like this push/.test(dialogs()[0].textContent) && dialogs()[0], 'the mismatch dialog');
      assert.match(dlg.textContent, /The day and the minutes differ/);
      buttons(dlg, 'Mark as created anyway')[0].click();
      await until(() => rows(c).some((r) => /entry #7777/.test(r.textContent) && /entry differs/.test(r.textContent)), 'the row to be created with the note');
    } finally {
      done();
    }
  });

  await t.test('a row being sent offers no way to settle it', async () => {
    const c = await mount(() => control('/__mock/ledger?case=in_flight'));
    try {
      const row = unknownRow(c);
      assert.match(row.textContent, /Being sent now/);
      for (const label of ['Mark as created', 'Mark as not created', 'Re-check', 'Release']) assert.equal(buttons(row, label).length, 0, label);
      assert.equal(buttons(row, 'Refresh').length, 1);
    } finally {
      done();
    }
  });

  await t.test('a ledger older than 31 days is verified and a missing entry is flagged; one older than 400 days is reported as unchecked', async () => {
    const today = UI.todayStr();
    const c = await mount(async () => {
      await control('/__mock/ledger?case=old&days=45&missing=1');
      await control('/__mock/ledger?case=old&days=500');
    });
    try {
      await until(() => /missing in OpenProject/.test(c.textContent), 'the verify result');
      assert.doesNotMatch(c.textContent, /Could not verify/);
      assert.match(c.textContent, /2 entries are missing in OpenProject/, 'the one the mock always lacks, and the one from 45 days ago');
      assert.match(c.textContent, /1 older than 400 days was not checked/);
      const flagged = rows(c).filter((r) => /Missing in OpenProject/.test(r.textContent));
      assert.ok(flagged.some((r) => r.textContent.includes(UI.fmtDay(UI.addDays(today, -45), { year: true }))), 'the 45 day old row is flagged');
      const ancient = rows(c).find((r) => r.textContent.includes(UI.fmtDay(UI.addDays(today, -500), { year: true })));
      assert.ok(ancient && !/Missing in OpenProject/.test(ancient.textContent), 'the 500 day old row was not audited, so it is not flagged either');
    } finally {
      done();
    }
  });
});
