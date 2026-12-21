// Where a rule made in the assign dialog starts. The default "Monday of this week" was the Monday of the END of the viewed range,
// so a catch-up on last week (range "Last 30 days", time from last Tuesday) created a rule that started this Monday, assigned 0 s
// and left the whole week unassigned. The default is now the Monday of the earliest day with time the rule would claim.
// Run: node --test tests/js/assign-rule-start.test.mjs
process.env.TZ = 'Europe/Madrid';
import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom, installFetch, resetBody, fakeEvent } from './view-fakedom.mjs';

installFakeDom();
const D = await import('../../kiply/web/assign_dialog.js');
const UI = await import('../../kiply/web/ui.js');

const settle = (ms = 30) => new Promise((r) => setTimeout(r, ms));
const wp = { id: 4217, key: 'APEX-17', subject: 'CSV export', project: 'atlas', can_log_time: true, in_scope: true };
const ATLAS = { app: 'vscode', project: 'atlas' };
const HARBOR = { app: 'vscode', project: 'harbor' };
const today = UI.todayStr();
const first = UI.addDays(today, -10); // some weekday in a week before this one
const second = UI.addDays(today, -3);
const scope = { from: UI.addDays(today, -29), to: today };

/** A daemon that claims `days` (per clause project) for a new rule, like POST /api/rules/preview does (applies_from filters the days). */
function daemon({ claims, preview = true }) {
  const previews = [];
  const sent = [];
  const routes = {
    'POST /api/assign': (_q, body) => { sent.push(body); return { affected_s: 0, created_rule_ids: [1], created_manual_ids: [], warnings: [] }; },
  };
  if (preview) {
    routes['POST /api/rules/preview'] = (_q, body) => {
      previews.push(body);
      const days = {};
      for (const c of body.clauses) {
        for (const [d, s] of Object.entries(claims[c.project] || {})) {
          if (d >= body.from && d <= body.to && (!body.applies_from || d >= body.applies_from)) days[d] = (days[d] || 0) + s;
        }
      }
      return { seconds: Object.values(days).reduce((a, b) => a + b, 0), days, unpushed_days: Object.keys(days).length };
    };
  }
  installFetch(routes);
  return { previews, sent };
}

const form = () => findAll(document.body, (n) => n.tagName === 'FORM')[0];
const item = (clause, label, seconds = 3600) => ({ clause, label, seconds, checked: true });

function open(clauses, options = {}) {
  resetBody();
  const done = D.openAssignDialog({ clauses, seconds: 3600, defaults: { wp, persist: true, ...(options.defaults || {}) }, scope: options.scope || scope });
  return done;
}

async function closeDialog(done) {
  document.body.querySelector?.('dialog')?.close?.();
  await Promise.race([done, settle(50)]);
}

// ----------------------------------------------------------------------------------------------- pure

test('earliestClaimMonday: the Monday of the first day with time inside the scope; null when there is none', () => {
  const sc = { from: '2026-11-04', to: '2026-12-03' };
  assert.equal(UI.earliestClaimMonday({ days: { '2026-11-25': 60, '2026-11-26': 60 } }, sc), '2026-11-23');
  assert.equal(UI.earliestClaimMonday({ days: { '2026-11-29': 60 } }, sc), '2026-11-23', 'a Sunday belongs to the week that started on Monday');
  assert.equal(UI.earliestClaimMonday({ days: { '2026-11-02': 600, '2026-12-04': 600 } }, sc), null, 'days outside the viewed scope are not the ticked time');
  assert.equal(UI.earliestClaimMonday({ days: { '2026-11-25': 0, 'not a day': 9, '2026-11-26': -5 } }, sc), null);
  assert.equal(UI.earliestClaimMonday({ days: {} }, sc), null);
  assert.equal(UI.earliestClaimMonday(null, sc), null);
});

test('previewStartDay: the Monday of the first viewed week, never older than the 400 days the daemon allows', () => {
  assert.equal(UI.previewStartDay('2026-11-05', '2026-12-04'), '2026-11-02');
  assert.equal(UI.previewStartDay('2026-11-02', '2026-12-04'), '2026-11-02', 'a Monday stays');
  // 400 days ending 2026-12-04 start on 2025-10-31 (a Friday): an older Monday is clamped to it
  assert.equal(UI.previewStartDay('2025-10-01', '2026-12-04'), UI.addDays('2026-12-04', -399));
  assert.equal(UI.previewStartDay('2026-12-04', '2026-12-04'), '2026-11-30');
});

// ----------------------------------------------------------------------------------------------- the dialog

test('the rule starts at the Monday of the earliest ticked time, even when the user applies at once', async () => {
  const { previews, sent } = daemon({ claims: { atlas: { [first]: 3600, [second]: 900 } } });
  const done = open([item(ATLAS, 'atlas')]);
  form().dispatchEvent(fakeEvent('submit')); // straight away: the answer to the first preview has not arrived yet
  await settle(60);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].persist, true);
  assert.equal(sent[0].applies_from, UI.mondayOf(first), 'not the Monday of today');
  assert.notEqual(sent[0].applies_from, UI.mondayOf(today));
  const discovery = previews.find((p) => p.applies_from === null);
  assert.ok(discovery, 'asked the daemon which days the rule would claim');
  assert.deepEqual(discovery.clauses, [ATLAS]);
  assert.equal(discovery.from, UI.mondayOf(scope.from));
  assert.equal(discovery.to, today);
  await closeDialog(done);
});

test('the dialog names the start day and shows the impact the API will report for it', async () => {
  const { previews } = daemon({ claims: { atlas: { [first]: 3600, [second]: 900 } } });
  const done = open([item(ATLAS, 'atlas')]);
  await settle(500); // the impact is debounced
  const start = UI.mondayOf(first);
  const radioLabel = findAll(document.body, (n) => n.tagName === 'LABEL' && /Monday of/.test(n.textContent))[0];
  assert.ok(radioLabel.textContent.includes(UI.fmtDay(start)), radioLabel.textContent);
  assert.ok(!/this week/.test(radioLabel.textContent), 'the first matching time is not in this week');
  const impact = findAll(document.body, (n) => (n.attrs.get('class') || '').split(/\s+/).includes('impact'))[0];
  assert.equal(impact.textContent.trim(), `This rule also assigns ${UI.fmtDuration(3600 + 900)} over 2 earlier unpushed days.`, impact.textContent);
  const last = previews.at(-1);
  assert.equal(last.applies_from, start, 'the impact is computed for the start that will be sent');
  assert.equal(last.from, start);
  await closeDialog(done);
});

test('unticking the oldest context moves the default start to the next earliest time', async () => {
  const oldest = UI.addDays(today, -25);
  const middle = UI.addDays(today, -17);
  const { sent } = daemon({ claims: { atlas: { [middle]: 900, [second]: 100 }, harbor: { [oldest]: 1200, [second]: 300 } } });
  const done = open([item(ATLAS, 'atlas'), item(HARBOR, 'harbor')]);
  await settle(40);
  const box = findAll(document.body, (n) => n.tagName === 'INPUT' && n.getAttribute('type') === 'checkbox' && n.id && /^ctx/.test(n.id))[1];
  assert.ok(box, 'the context list is shown for two contexts');
  box.checked = false;
  box.dispatchEvent(fakeEvent('change'));
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.deepEqual(sent[0].clauses, [ATLAS]);
  assert.equal(sent[0].applies_from, UI.mondayOf(middle), 'only the ticked time counts');
  assert.notEqual(UI.mondayOf(middle), UI.mondayOf(oldest));
  await closeDialog(done);
});

test('with both contexts ticked the start is the earliest of them', async () => {
  const oldest = UI.addDays(today, -25);
  const { sent } = daemon({ claims: { atlas: { [second]: 900 }, harbor: { [oldest]: 1200 } } });
  const done = open([item(ATLAS, 'atlas'), item(HARBOR, 'harbor')]);
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.equal(sent[0].applies_from, UI.mondayOf(oldest));
  await closeDialog(done);
});

test('when the daemon cannot preview, the rule covers the whole viewed range instead of silently skipping it', async () => {
  const { sent } = daemon({ claims: {}, preview: false });
  const done = open([item(ATLAS, 'atlas')]);
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.equal(sent[0].applies_from, UI.mondayOf(scope.from), 'Monday of the START of the viewed range');
  await closeDialog(done);
});

test('a rule that claims nothing in the viewed range keeps the narrow start (Monday of the end)', async () => {
  const { sent } = daemon({ claims: {} });
  const done = open([item(ATLAS, 'atlas')]);
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.equal(sent[0].applies_from, UI.mondayOf(scope.to));
  await closeDialog(done);
});

test('a single day needs no extra lookup: the start is the Monday of that day', async () => {
  const day = UI.addDays(today, -12);
  const { previews, sent } = daemon({ claims: { atlas: { [day]: 600 } } });
  const done = open([item(ATLAS, 'atlas')], { scope: { from: day, to: day } });
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.equal(sent[0].applies_from, UI.mondayOf(day));
  assert.equal(previews.filter((p) => p.applies_from === null).length, 0, 'no discovery call for one day');
  await closeDialog(done);
});

test('a date or "All history" chosen by the caller is never replaced', async () => {
  const day = UI.addDays(today, -20);
  const a = daemon({ claims: { atlas: { [first]: 600 } } });
  let done = open([item(ATLAS, 'atlas')], { defaults: { applies_from: day } });
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.equal(a.sent[0].applies_from, day);
  await closeDialog(done);
  const b = daemon({ claims: { atlas: { [first]: 600 } } });
  done = open([item(ATLAS, 'atlas')], { defaults: { applies_from: null } });
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.equal(b.sent[0].applies_from, null);
  await closeDialog(done);
});

test('a one-off assignment (no rule) does not look anything up and sends no start day', async () => {
  const { previews, sent } = daemon({ claims: { atlas: { [first]: 600 } } });
  const done = open([item(ATLAS, 'atlas')], { defaults: { persist: false } });
  form().dispatchEvent(fakeEvent('submit'));
  await settle(60);
  assert.equal(sent[0].persist, false);
  assert.equal('applies_from' in sent[0], false);
  assert.equal(previews.length, 0);
  await closeDialog(done);
});
