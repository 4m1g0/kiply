// Contract check against the REAL collaborators: webui-a's api.js/ui.js talk to webui-a's mock daemon
// (tests/web_mock_server.py, started on an ephemeral loopback port), and the view helpers digest what comes back.
// Skipped when python3 or the mock server is not available. The child process is ours and is always killed.
// Run: node --test tests/js/view-mock-contract.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { installFakeDom } from './view-fakedom.mjs';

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

test('views digest the shapes served by the mock daemon through the real api.js', { skip }, async (t) => {
  installFakeDom();
  const realFetch = globalThis.fetch;
  const { child, base, nonce } = await startMock();
  t.after(() => {
    child.removeAllListeners('exit');
    child.kill('SIGTERM');
  });
  // api.js uses same-origin paths: give it the mock's origin and keep everything else (headers, bodies) intact
  globalThis.fetch = (url, init) => realFetch(new URL(url, base), init);
  t.after(() => {
    globalThis.fetch = realFetch;
  });

  const api = await import('../../kiply/web/api.js');
  const C = await import('../../kiply/web/charts.js');
  const T = await import('../../kiply/web/views/timeline.js');
  const A = await import('../../kiply/web/views/assign.js');
  const O = await import('../../kiply/web/views/open_windows.js');
  const UI = await import('../../kiply/web/ui.js');

  await api.pair(nonce);
  const today = UI.todayString ? UI.todayString() : new Date().toLocaleDateString('sv');

  await t.test('GET /api/day: runs, legend, partition, selection helpers', async () => {
    const day = await api.get('/api/day', { date: today });
    assert.ok(Array.isArray(day.slices) && day.slices.length > 0, 'the mock has data for today');
    const runs = C.buildRuns(day.slices);
    assert.ok(runs.length > 0 && runs.length <= day.slices.length);
    const sum = (a) => a.reduce((x, s) => x + (s.end - s.start), 0);
    assert.ok(Math.abs(sum(runs) - sum(day.slices)) < 1, 'merging adjacent slices never loses time');
    assert.ok(T.legendItems(day).length >= 3);
    assert.equal(T.partitionParts(day.totals).reduce((a, p) => a + p.value, 0) > 0, true);
    const first = day.slices[0];
    const last = day.slices.at(-1);
    const { contexts: ctxs, activeSeconds } = T.contextsInRange(day.slices, first.start, last.end, { threshold: 0 });
    assert.ok(ctxs.length > 0 && activeSeconds > 0, 'contexts are found in the whole day');
    assert.ok(ctxs.every((c) => typeof c.ctx_key === 'string' && c.share > 0));
    const ranges = T.rangesFromSelection(day.slices, first.start, last.end);
    assert.ok(ranges.length > 0 && ranges.every((r) => r.end > r.start && typeof r.track === 'string'));
    const stats = T.selectionStats(day, first.start, last.end);
    assert.ok(stats.active > 0);
    const layout = C.layoutTimeline({ axisStart: first.start - 600, axisEnd: last.end + 600, slices: day.slices, meetings: day.meetings, gaps: day.quality.gaps, evidence: day.evidence }, { width: 900, measure: (s) => s.length * 6 });
    assert.ok(layout.lanes.some((l) => l.id === 'screen'));
    assert.ok(layout.runs.length > 0);
  });

  await t.test('GET /api/activities: every context node carries a clause the dialog can use', async () => {
    const tree = await api.get('/api/activities', { from: today, to: today });
    const filtered = A.filterTree(tree, { minSeconds: 0 });
    assert.ok(filtered.groups.length > 0);
    let contexts = 0;
    for (const g of filtered.groups) {
      for (const row of g.rows) {
        contexts += 1;
        assert.ok(row.node.clause && Object.keys(row.node.clause).length > 0, `context ${row.node.label} has a clause`);
        assert.equal(typeof A.nodeBadge(row.node).text, 'string');
        for (const c of row.children) assert.ok(c.node.clause, 'details carry clauses too');
      }
    }
    assert.ok(contexts > 0);
    const idx = T.indexClauses(tree);
    assert.ok(idx.size > 0);
    const keys = A.visibleContextKeys(filtered);
    const sel = A.selectionDescriptors(tree, new Set(keys.slice(0, 2)));
    assert.equal(sel.descriptors.length, Math.min(2, keys.length));
    assert.ok(sel.descriptors.every((d) => d.checked === true && d.clause && d.label));
  });

  await t.test('GET /api/suggestions: candidates, strong ones and calendar blocks are understood', async () => {
    const resp = await api.get('/api/suggestions', { from: today, to: today });
    const s = A.splitSuggestions(resp);
    for (const x of [...s.acceptable, ...s.others]) {
      assert.ok(x.cand && Number.isFinite(x.cand.wp_id) && Number.isFinite(x.cand.score));
      assert.ok(x.s.clause && Object.keys(x.s.clause).length > 0, 'suggestions without a clause are dropped');
    }
    for (const g of A.groupByWp(s.acceptable)) {
      const body = A.acceptBody(g, { from: today, to: today });
      assert.equal(body.persist, true);
      assert.equal(body.wp.id, g.wp_id);
      assert.match(body.applies_from, /^\d{4}-\d{2}-\d{2}$/);
    }
    assert.ok(T.blockSuggestions(resp).every((b) => b.end > b.start && b.title));
  });

  await t.test('GET /api/open: the panel shape is the documented groups/items one', async () => {
    const resp = await api.get('/api/open');
    const snap = O.normalizeOpenSnapshot(resp);
    assert.ok(snap.groups.length > 0, 'the mock lists open windows');
    for (const g of snap.groups) {
      for (const it of g.items) {
        assert.ok(it.selectable, `${g.app} item has a clause from the daemon`);
        assert.ok(it.label.length > 0);
      }
    }
    const all = snap.groups.flatMap((g) => g.items);
    const picked = O.selectedClauses(snap, new Set(all.slice(0, 2).map((i) => i.id)));
    assert.equal(picked.items.length, Math.min(2, all.length));
    assert.ok(O.clauseDescriptors(picked.items).every((d) => d.checked));
    const tabs = O.mergeDayTabs((await api.get('/api/day', { date: today })).open_tabs);
    assert.ok(tabs.length > 0 && tabs[0].focused_s >= tabs.at(-1).focused_s);
  });

  // Last on purpose: it writes rules into the mock.
  await t.test('Accept all: the start day and the seconds the confirmation shows are what POST /api/assign reports', async () => {
    const range = { from: UI.addDays(today, -11), to: today };
    const s = A.splitSuggestions(await api.get('/api/suggestions', range));
    const groups = A.groupByWp([...s.acceptable, ...s.others]);
    assert.ok(groups.length > 0, 'the mock has suggestions to accept');
    for (const g of groups) {
      const preview = await api.post('/api/rules/preview', { clauses: g.clauses, action: 'assign', wp: { id: g.wp_id }, applies_from: null, from: UI.previewStartDay(range.from, today), to: today });
      const plan = A.startPlan(preview, range);
      const r = await api.post('/api/assign', A.acceptBody(g, range, plan.appliesFrom));
      assert.match(plan.appliesFrom, /^\d{4}-\d{2}-\d{2}$/);
      assert.ok(plan.appliesFrom <= range.to);
      assert.equal(plan.seconds, r.affected_s, `the rule from ${plan.appliesFrom} assigns what the confirmation said`);
    }
  });
});
