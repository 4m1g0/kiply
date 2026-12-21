// Unit tests of the chart kit (kiply/web/charts.js): palette, layout maths, tooltips, bars, keyboard model.
// Run: node --test tests/js/view-charts.test.mjs   (TZ is pinned: tick labels and DST handling are local time)
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { join } from 'node:path';
import { fakeEvent, findAll, installFakeDom } from './view-fakedom.mjs';

installFakeDom();
const C = await import('../../kiply/web/charts.js');

const ts = (s) => new Date(s).getTime() / 1000; // local time strings, e.g. '2026-12-03T09:00:00'

// ------------------------------------------------------------------------------------------ palette

test('categorical palette is the documented one, eight slots, fixed order, light and dark', () => {
  const light = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647'];
  const dark = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef', '#eb6263'];
  assert.deepEqual(C.CATEGORICAL.map((c) => c.light), light);
  assert.deepEqual(C.CATEGORICAL.map((c) => c.dark), dark);
  assert.deepEqual(C.CATEGORICAL.map((c) => c.slot), [1, 2, 3, 4, 5, 6, 7, 8]);
  assert.ok(Object.isFrozen(C.CATEGORICAL));
});

// The validator belongs to the dataviz guide, which is not part of this repository and is not at a fixed path: a developer who has
// the guide sets KIPLY_DATAVIZ_DIR to its directory (the one that holds scripts/validate_palette.js). Without it the check is
// skipped and the skip says why; no path under /tmp is ever consulted.
const GUIDE_DIR = process.env.KIPLY_DATAVIZ_DIR || '';
const VALIDATOR = GUIDE_DIR ? join(GUIDE_DIR, 'scripts', 'validate_palette.js') : '';
const NO_VALIDATOR = VALIDATOR && existsSync(VALIDATOR) ? false : 'set KIPLY_DATAVIZ_DIR to the dataviz guide directory (it holds scripts/validate_palette.js) to run the palette validator';

test('palette passes the dataviz validator in both modes (when KIPLY_DATAVIZ_DIR points at the guide)', { skip: NO_VALIDATOR }, () => {
  const run = (mode, surface) =>
    execFileSync('node', [VALIDATOR, C.CATEGORICAL.map((c) => c[mode]).join(','), '--mode', mode, '--surface', surface], { encoding: 'utf8' });
  assert.match(run('light', '#ffffff'), /ALL CHECKS PASS/);
  assert.match(run('dark', '#191919'), /ALL CHECKS PASS/);
});

test('the chart stylesheet is installed once, marked with a kiply data attribute', () => {
  C.installChartStyles();
  C.installChartStyles();
  const styles = findAll(globalThis.document.head, (n) => n.tagName === 'STYLE');
  assert.equal(styles.length, 1, 'once');
  assert.equal(styles[0].getAttribute('data-kiply-style'), 'charts');
});

test('app colours follow the entity: stable slots, unknown apps fold into Other, never a 9th hue', () => {
  assert.equal(C.appColor('vscode'), 'var(--ch-cat-1)');
  assert.equal(C.appColor('chrome'), 'var(--ch-cat-2)');
  assert.equal(C.appColor('terminal'), 'var(--ch-cat-3)');
  assert.equal(C.appColor('somethingnew'), 'var(--ch-other)');
  assert.equal(C.appColor('idle'), 'var(--ch-idle)');
  assert.equal(C.appColor('locked'), 'var(--ch-locked)');
  assert.equal(C.appColor('private'), 'var(--ch-private)');
  const slots = Object.values(C.APP_SLOTS);
  assert.ok(Math.max(...slots) <= 8 && Math.min(...slots) >= 1);
  // two apps share a slot only deliberately: one family (development tools, mail clients, meeting rows and manual blocks)
  const byslot = {};
  for (const [app, slot] of Object.entries(C.APP_SLOTS)) (byslot[slot] ||= []).push(app);
  for (const apps of Object.values(byslot)) assert.ok(apps.length === 1 || C.SLOT_FAMILIES.some((f) => apps.every((a) => f.includes(a))), apps.join());
  assert.equal(C.appColor('ide'), C.appColor('vscode')); // an IDE is never the neutral "Other"
  assert.equal(C.appColor('thunderbird'), C.appColor('outlook'));
  assert.equal(C.appName('ide'), 'IDEs');
  assert.equal(C.appColorHex('vscode', 'dark'), '#338ced');
  assert.equal(C.appColorHex('weird', 'light'), C.NEUTRALS.light.other);
  assert.equal(C.appInk('teams'), '#0b0b0b'); // near-black on the yellow slot
  assert.equal(C.appInk('vscode'), '#ffffff');
});

test('chart CSS selects dark mode instead of inverting it, with the media query and the theme attribute', () => {
  assert.match(C.CHART_CSS, /prefers-color-scheme: dark/);
  assert.match(C.CHART_CSS, /:root\[data-theme="dark"\]/);
  for (const c of C.CATEGORICAL) {
    assert.ok(C.CHART_CSS.includes(`--ch-cat-${c.slot}:${c.light}`));
    assert.ok(C.CHART_CSS.includes(`--ch-cat-${c.slot}:${c.dark}`));
  }
  assert.doesNotMatch(C.CHART_CSS, /filter:\s*invert/);
});

// ------------------------------------------------------------------------------------------ time maths

test('makeScale clamps to the plot and round-trips', () => {
  const s = C.makeScale(1000, 2000, 100, 600);
  assert.equal(s.x(1000), 100);
  assert.equal(s.x(2000), 600);
  assert.equal(s.x(500), 100);
  assert.equal(s.x(9000), 600);
  assert.equal(s.t(350), 1500);
  assert.equal(s.pxPerSec, 0.5);
});

test('computeAxis fits the data in whole local hours, includes now, enforces a minimum span', () => {
  const dayStart = ts('2026-12-03T00:00:00');
  const dayEnd = ts('2026-12-04T00:00:00');
  const fit = C.computeAxis({ dayStart, dayEnd, firstTs: ts('2026-12-03T08:12:00'), lastTs: ts('2026-12-03T17:40:00'), fit: true });
  // 08:12 minus the 15 minute padding is 07:57, snapped out to the hour: 07:00; 17:40 plus padding is 17:55: 18:00
  assert.equal(fit.start, ts('2026-12-03T07:00:00'));
  assert.equal(fit.end, ts('2026-12-03T18:00:00'));
  const nowAxis = C.computeAxis({ dayStart, dayEnd, firstTs: ts('2026-12-03T08:12:00'), lastTs: ts('2026-12-03T10:00:00'), now: ts('2026-12-03T15:20:00') });
  assert.ok(nowAxis.end >= ts('2026-12-03T15:20:00'));
  const small = C.computeAxis({ dayStart, dayEnd, firstTs: ts('2026-12-03T10:05:00'), lastTs: ts('2026-12-03T10:20:00') });
  assert.ok(small.end - small.start >= 6 * 3600 - 1);
  assert.ok(small.start >= dayStart && small.end <= dayEnd);
  const whole = C.computeAxis({ dayStart, dayEnd, firstTs: 1, lastTs: 2, fit: false });
  assert.deepEqual(whole, { start: dayStart, end: dayEnd });
  assert.deepEqual(C.computeAxis({ dayStart, dayEnd, firstTs: null, lastTs: null }), { start: dayStart, end: dayEnd });
});

test('niceTicks lands on local hours, thins with width, and survives the spring-forward day', () => {
  const t0 = ts('2026-12-03T08:00:00');
  const wide = C.niceTicks(t0, ts('2026-12-03T18:00:00'), 1000);
  assert.deepEqual(wide.slice(0, 3).map((t) => t.label), ['08:00', '09:00', '10:00']);
  assert.ok(wide.every((t) => t.major));
  const narrow = C.niceTicks(t0, ts('2026-12-03T18:00:00'), 300);
  assert.ok(narrow.length < wide.length);
  // 2026-03-29 02:00 does not exist in Europe/Madrid: no duplicate or out-of-order tick
  const spring = C.niceTicks(ts('2026-03-29T00:00:00'), ts('2026-03-30T00:00:00'), 1400, 30);
  for (let i = 1; i < spring.length; i += 1) assert.ok(spring[i].ts > spring[i - 1].ts);
  assert.ok(!spring.some((t) => t.label === '02:00'));
});

test('sliceIndexAt / sliceAt binary search with half-open slices', () => {
  const slices = [{ start: 10, end: 20 }, { start: 20, end: 30 }, { start: 40, end: 50 }];
  assert.equal(C.sliceIndexAt(slices, 10), 0);
  assert.equal(C.sliceIndexAt(slices, 19.9), 0);
  assert.equal(C.sliceIndexAt(slices, 20), 1);
  assert.equal(C.sliceIndexAt(slices, 30), -1);
  assert.equal(C.sliceIndexAt(slices, 35), -1);
  assert.equal(C.sliceIndexAt(slices, 49), 2);
  assert.equal(C.sliceIndexAt([], 5), -1);
  assert.equal(C.sliceAt(slices, 45), slices[2]);
});

test('snapTime snaps to the nearest boundary only within the pixel tolerance', () => {
  const b = [100, 200, 300];
  assert.equal(C.snapTime(203, b, 1, 5), 200);
  assert.equal(C.snapTime(206, b, 1, 5), 206);
  assert.equal(C.snapTime(100, b, 1, 5), 100);
  assert.equal(C.snapTime(299, b, 0.1, 5), 300); // zoomed out: 1 s is a tenth of a pixel
  assert.equal(C.snapTime(50, [], 1), 50);
});

// ------------------------------------------------------------------------------------------ slice semantics

const slice = (over) => ({ start: 0, end: 60, seconds: 60, track: 'foreground', kind: 'active', app: 'vscode', label: 'VS Code · atlas', ctx_key: 'vscode|project=atlas', assignment: null, pushed: false, billable: true, ...over });

test('assignState classifies every case of the partition', () => {
  assert.equal(C.assignState(slice({})), 'unassigned');
  assert.equal(C.assignState(slice({ kind: 'idle' })), 'idle');
  assert.equal(C.assignState(slice({ kind: 'locked' })), 'locked');
  assert.equal(C.assignState(slice({ ctx_key: 'kiply' })), 'none');
  assert.equal(C.assignState(slice({ assignment: { source: 'rule', rule_id: 3, action: 'assign', wp_id: 1 } })), 'assigned');
  assert.equal(C.assignState(slice({ assignment: { source: 'manual', action: 'ignore' } })), 'ignored');
  assert.equal(C.assignState(slice({ pushed: true, assignment: { source: 'push', push_id: 1, action: 'assign', wp_id: 1 } })), 'pushed');
  assert.equal(C.assignState(slice({ assignment: { mixed: true } })), 'unassigned');
  assert.equal(C.assignState(null), 'none');
});

test('sliceAppKey: idle/locked/meeting override the app colour', () => {
  assert.equal(C.sliceAppKey(slice({ kind: 'idle' })), 'idle');
  assert.equal(C.sliceAppKey(slice({ kind: 'locked' })), 'locked');
  assert.equal(C.sliceAppKey(slice({ track: 'meeting', app: 'meeting' })), 'meeting');
  assert.equal(C.sliceAppKey(slice({ app: 'chrome' })), 'chrome');
});

test('buildRuns merges contiguous look-alike slices but never across a different outcome or a gap', () => {
  const a = { source: 'rule', rule_id: 1, action: 'assign', wp_id: 5 };
  const slices = [
    slice({ start: 0, end: 60, title: 'a' }),
    slice({ start: 60, end: 120, seconds: 60, title: 'b' }), // same ctx, only the title differs: merged
    slice({ start: 120, end: 180, seconds: 60, assignment: a }), // different outcome: new run
    slice({ start: 180, end: 240, seconds: 60, assignment: a }), // merged with the previous
    slice({ start: 300, end: 360, seconds: 60, assignment: a }), // 60 s gap: new run
    slice({ start: 360, end: 420, seconds: 60, ctx_key: 'chrome|domain=x', app: 'chrome' }),
  ];
  const runs = C.buildRuns(slices);
  assert.deepEqual(runs.map((r) => [r.start, r.end]), [[0, 120], [120, 240], [300, 360], [360, 420]]);
  assert.equal(runs[0].seconds, 120);
  assert.equal(runs[1].state, 'assigned');
  assert.equal(runs[0].first, 0);
  assert.equal(runs[0].last, 1);
});

test('a meeting slice with something else in front reads as that activity in the meeting, and its runs split by it (SPEC 5.4)', () => {
  const meeting = { track: 'meeting', app: 'meeting', label: 'Meeting · Sprint review', ctx_key: 'meeting|teams|Sprint review' };
  const code = { app: 'vscode', label: 'VS Code · atlas', ctx_key: 'vscode|project=atlas' };
  const web = { app: 'chrome', label: 'Chrome · github.com', ctx_key: 'chrome|domain=github.com' };
  const slices = [
    slice({ ...meeting, start: 0, end: 60, nested: code }),
    slice({ ...meeting, start: 60, end: 120, nested: code }),
    slice({ ...meeting, start: 120, end: 180, nested: web }),
    slice({ ...meeting, start: 180, end: 240 }),
  ];
  const runs = C.buildRuns(slices);
  assert.deepEqual(runs.map((r) => [r.start, r.end, r.nested && r.nested.app]), [[0, 120, 'vscode'], [120, 180, 'chrome'], [180, 240, null]]);
  assert.equal(C.runText(runs[0]), 'VS Code · atlas (in Meeting · Sprint review)');
  assert.equal(C.runText(runs[2]), 'Meeting · Sprint review');
  const L = C.layoutTimeline({ axisStart: 0, axisEnd: 240, slices, meetings: [], gaps: [], evidence: [], now: NaN }, { width: 900 });
  const [a, b, c] = L.marks.runs;
  assert.equal(a.fill, C.appColor('vscode'), 'what was in front wears its own colour');
  assert.equal(a.text, 'VS Code · atlas');
  assert.ok(a.band && a.band.fill === C.appColor('meeting') && a.band.h >= 3, 'with a band of the meeting colour');
  assert.equal(b.fill, C.appColor('chrome'));
  assert.equal(c.fill, C.appColor('meeting'));
  assert.equal(c.band, undefined);
  assert.deepEqual(L.marks.assign.map((m) => m.state), ['unassigned', 'unassigned', 'unassigned'], 'the assignment lane is the meeting\'s');
});

// ------------------------------------------------------------------------------------------ layout

const day = (over = {}) => ({
  axisStart: 0,
  axisEnd: 3600,
  slices: [
    slice({ start: 0, end: 1800, seconds: 1800, assignment: { source: 'rule', rule_id: 1, action: 'assign', wp_id: 5, wp_label: '#5 Task' } }),
    slice({ start: 1800, end: 2400, seconds: 600, kind: 'idle', app: 'idle', label: 'Idle', ctx_key: 'idle' }),
    slice({ start: 2400, end: 3600, seconds: 1200, app: 'chrome', label: 'Chrome · github.com', ctx_key: 'chrome|domain=github.com' }),
  ],
  meetings: [{ id: 1, start: 600, end: 1200, seconds: 600, title: 'Weekly sync', app: 'teams', weak: false }, { id: 2, start: 3000, end: 3300, seconds: 300, title: 'Call', app: 'teams', weak: true }],
  gaps: [{ start: 1800, end: 2400, reason: 'no_data' }],
  evidence: [{ ts: 900, kind: 'commit', label: 'a1b2c3 [APEX-17] Fix', repo: 'atlas' }],
  now: NaN,
  ...over,
});

test('layoutTimeline puts every lane in order, inside the plot, without overlap', () => {
  const L = C.layoutTimeline(day(), { width: 900 });
  assert.deepEqual(L.lanes.map((l) => l.id), ['screen', 'assign', 'meetings', 'nodata', 'evidence']);
  for (let i = 1; i < L.lanes.length; i += 1) assert.ok(L.lanes[i].y >= L.lanes[i - 1].y + L.lanes[i - 1].h, 'lanes overlap');
  assert.ok(L.height >= L.lanes[L.lanes.length - 1].y + L.lanes[L.lanes.length - 1].h);
  for (const m of [...L.marks.runs, ...L.marks.assign, ...L.marks.meetings, ...L.marks.gaps]) {
    assert.ok(m.x >= L.plot.x0 - 0.01 && m.x + m.w <= L.plot.x1 + 0.01, `mark outside the plot: ${m.x} ${m.w}`);
  }
  assert.equal(L.marks.runs.length, 3);
  assert.equal(L.marks.assign.length, 2); // idle is not assignable: only the two active runs
  assert.equal(L.marks.meetings.length, 2);
  assert.equal(L.marks.meetings[1].weak, true);
  assert.equal(L.marks.gaps.length, 1);
  assert.equal(L.marks.evidence.length, 1);
  assert.equal(L.compact, false);
});

test('layoutTimeline omits empty optional lanes and goes compact on narrow widths', () => {
  const L = C.layoutTimeline(day({ meetings: [], gaps: [], evidence: [] }), { width: 400 });
  assert.deepEqual(L.lanes.map((l) => l.id), ['screen', 'assign']);
  assert.equal(L.compact, true);
  assert.ok(L.gutter < 20);
  const wide = C.layoutTimeline(day({ meetings: [], gaps: [], evidence: [] }), { width: 900 });
  assert.ok(wide.gutter > 60);
});

test('layoutTimeline surface gap: wide runs are inset by 1px per side, tiny ones are not', () => {
  const L = C.layoutTimeline(day(), { width: 900 });
  const first = L.marks.runs[0];
  assert.equal(first.x, L.plot.x0 + 1);
  assert.ok(Math.abs(first.w - (L.scale.x(1800) - L.scale.x(0) - 2)) < 0.01);
  const tiny = C.insetRect(10, 3);
  assert.deepEqual(tiny, { x: 10, w: 3 });
  assert.ok(C.insetRect(10, 0.1).w >= 1.5);
});

test('lane labels are measured: shown only when they fit, ellipsised when there is room, otherwise dropped', () => {
  const measure = (t, size) => t.length * 6;
  assert.equal(C.fitText('VS Code · atlas', 200, 11, measure), 'VS Code · atlas');
  const cut = C.fitText('VS Code · atlas project with a long name', 120, 11, measure);
  assert.ok(cut.endsWith('…') && cut.length * 6 <= 120, cut);
  assert.equal(C.fitText('VS Code · atlas', 30, 11, measure), null);
  assert.equal(C.fitText('', 100, 11, measure), null);
  const L = C.layoutTimeline(day({ slices: [slice({ start: 0, end: 20, seconds: 20 })], axisEnd: 3600 }), { width: 900, measure });
  assert.equal(L.marks.runs[0].text, null); // 20 s on a one-hour axis is a few pixels wide
});

test('describeAt gathers the slice, meeting, gap and nearby commits for a timestamp', () => {
  const d = day();
  const info = C.describeAt(d, 900, { pxPerSec: 0.25 });
  assert.equal(info.slice.ctx_key, 'vscode|project=atlas');
  assert.equal(info.meeting.title, 'Weekly sync');
  assert.equal(info.evidence.length, 1);
  assert.equal(info.gap, null);
  const g = C.describeAt(d, 2000, { pxPerSec: 0.25 });
  assert.equal(g.gap.reason, 'no_data');
  assert.equal(g.slice.kind, 'idle');
  assert.equal(g.evidence.length, 0);
  const none = C.describeAt(d, 5000, {});
  assert.equal(none.slice, null);
});

// ------------------------------------------------------------------------------------------ shared helpers

test('clauseKey is order and case independent; uniqueClauses drops empties and duplicates', () => {
  assert.equal(C.clauseKey({ app: 'vscode', project: 'Atlas' }), C.clauseKey({ project: 'atlas', app: 'VSCode' }));
  assert.notEqual(C.clauseKey({ url: { op: 'prefix', value: 'a' } }), C.clauseKey({ url: { op: 'contains', value: 'a' } }));
  const out = C.uniqueClauses([{ app: 'a' }, {}, null, { app: 'A' }, { app: 'b' }]);
  assert.deepEqual(out, [{ app: 'a' }, { app: 'b' }]);
});

test('wpHref only builds http(s) links and keeps the base path of OpenProject (it is the ui.js builder)', async () => {
  const UI = await import('../../kiply/web/ui.js');
  assert.equal(C.wpHref, UI.wpHref, 'one builder for every OpenProject link');
  assert.equal(C.undoPayload, undefined, 'the unused Undo body builder is gone');
  assert.equal(C.wpHref('https://openproject.acme.example/some/path', 4217), 'https://openproject.acme.example/some/path/work_packages/4217');
  assert.equal(C.wpHref('https://openproject.acme.example/', 4217), 'https://openproject.acme.example/work_packages/4217');
  assert.equal(C.wpHref('javascript:alert(1)', 12), null);
  assert.equal(C.wpHref('', 12), null);
  assert.equal(C.wpHref('https://op.example.com', null), null);
});

test('describeAssignment names the cause: rule, manual, push, ignore, mixed, none', () => {
  assert.equal(C.describeAssignment(null).kind, 'unassigned');
  const rule = C.describeAssignment({ source: 'rule', rule_id: 3, rule_name: 'Atlas backend', action: 'assign', wp_id: 1234, wp_label: '#1234 Add CSV export' });
  assert.equal(rule.title, 'Assigned by rule #3 Atlas backend');
  assert.equal(rule.ruleId, 3);
  assert.equal(rule.wpLabel, '#1234 Add CSV export');
  assert.equal(C.describeAssignment({ source: 'manual', manual_id: 7, action: 'assign', wp_id: 1 }).kind, 'manual');
  assert.equal(C.describeAssignment({ source: 'push', push_id: 2, wp_id: 1 }).kind, 'push');
  assert.match(C.describeAssignment({ source: 'rule', rule_id: 9, rule_name: 'Lunch', action: 'ignore' }).title, /Ignored as not work by rule #9 Lunch/);
  assert.equal(C.describeAssignment({ mixed: true }).kind, 'mixed');
});

// ------------------------------------------------------------------------------------------ DOM pieces

const XSS = '<img src=x onerror=alert(1)>';

test('bars, segmented bar, tiles, legend and tables put untrusted text in text nodes only', () => {
  const bars = C.barList([{ key: 'a', label: XSS, value: 3600, extra: [{ label: XSS, value: '1h' }] }, { key: 'b', label: 'Other', value: 1800, color: 'var(--ch-cat-2)' }], { total: 5400 });
  assert.equal(findAll(bars, (n) => n.tagName === 'IMG').length, 0);
  assert.ok(bars.textContent.includes(XSS));
  assert.equal(findAll(bars, (n) => n.className === 'ch-bar-row').length, 2);
  const rows = findAll(bars, (n) => n.className === 'ch-bar-row');
  assert.match(rows[0].getAttribute('aria-label'), /1h 00m, 67%/);
  assert.equal(rows[0].getAttribute('tabindex'), '0');
  const fill = findAll(bars, (n) => n.className === 'ch-bar-fill')[1];
  assert.equal(fill.style.props['--r'], '0.5');

  const seg = C.segmentedBar([{ key: 'x', label: XSS, value: 60, color: 'red' }, { key: 'y', label: 'zero', value: 0, color: 'blue' }, { key: 'z', label: 'Big', value: 540, color: 'green' }]);
  assert.equal(findAll(seg, (n) => n.className === 'ch-seg-part').length, 2, 'a part at zero draws nothing');
  assert.equal(findAll(seg, (n) => n.tagName === 'IMG').length, 0);
  assert.ok(seg.textContent.includes('90%'));
  assert.ok(!seg.textContent.includes('10%'), 'a block that is too narrow prints no label');

  const tile = C.statTile({ label: XSS, value: '1h', sub: XSS, tone: 'warn' });
  assert.equal(findAll(tile, (n) => n.tagName === 'IMG').length, 0);
  assert.match(tile.className, /tile-warn/);

  const lg = C.legend([{ label: XSS, color: 'red' }, { label: 'No data', kind: 'hatch' }, { label: 'Commit', kind: 'diamond' }]);
  assert.equal(findAll(lg, (n) => n.tagName === 'IMG').length, 0);
  assert.equal(findAll(lg, (n) => n.tagName === 'LI').length, 3);

  const table = C.dataTable({ columns: [{ key: 'label', label: 'L' }, { key: 'v', label: 'V', num: true }], rows: [{ label: XSS, v: 1 }] });
  assert.equal(findAll(table, (n) => n.tagName === 'IMG').length, 0);
  assert.ok(table.textContent.includes(XSS));
  assert.equal(findAll(table, (n) => n.tagName === 'TH').length, 2);
});

test('dataTable caps long tables and says so; chartCard toggles between chart and table', () => {
  const rows = Array.from({ length: 450 }, (_, i) => ({ n: String(i) }));
  const t = C.dataTable({ columns: [{ key: 'n', label: 'N' }], rows, limit: 400 });
  assert.equal(findAll(t, (n) => n.tagName === 'TR').length, 401);
  assert.match(t.textContent, /first 400 of 450/);
  const el = (tag) => globalThis.document.createElement(tag);
  const card = C.chartCard({ title: 'T', chart: el('div'), table: el('table') });
  assert.equal(card.tablePane.hidden, true);
  assert.equal(card.toggle.getAttribute('aria-pressed'), 'false');
  card.toggle.click();
  assert.equal(card.tablePane.hidden, false);
  assert.equal(card.chartPane.hidden, true);
  assert.equal(card.toggle.getAttribute('aria-pressed'), 'true');
  card.toggle.click();
  assert.equal(card.chartPane.hidden, false);
});

test('pct handles zero, tiny and normal shares', () => {
  assert.equal(C.pct(0, 100), '0%');
  assert.equal(C.pct(1, 1000), '<1%');
  assert.equal(C.pct(1, 3), '33%');
  assert.equal(C.pct(5, 0), '0%');
});

// ------------------------------------------------------------------------------------------ interactive chart

function mountChart(extra = {}) {
  const calls = { select: [], hover: [], activate: 0, evidence: [] };
  const chart = C.createTimelineChart({
    tooltipRows: (info) => (info.slice ? [{ value: 'x', label: info.slice.label }] : []),
    onSelect: (s) => calls.select.push(s),
    onHover: (i) => calls.hover.push(i),
    onActivate: () => { calls.activate += 1; },
    onEvidence: (e) => calls.evidence.push(e),
    ...extra,
  });
  chart.node.clientWidth = 900;
  globalThis.document.body.appendChild(chart.node);
  chart.setData(day());
  const overlay = findAll(chart.node, (n) => n.className === 'ch-overlay')[0];
  const L = chart.getLayout();
  overlay._w = L.plot.x1 - L.plot.x0;
  const px = (t) => L.scale.x(t) - L.plot.x0; // clientX that maps back to time t (overlay left is 0 in the fake)
  const ptr = (type, t, y = 20, extra2 = {}) => overlay.dispatchEvent(fakeEvent(type, { clientX: px(t), clientY: y, pointerId: 1, button: 0, ...extra2 }));
  return { chart, calls, overlay, L, px, ptr };
}

test('chart renders an svg with one rect per mark and an interaction layer', () => {
  const { chart, L } = mountChart();
  const svg = chart.node.querySelector('svg');
  assert.ok(svg);
  assert.equal(svg.getAttribute('viewBox'), `0 0 ${L.width} ${L.height}`);
  assert.ok(findAll(svg, (n) => n.tagName === 'rect').length >= L.marks.runs.length + L.marks.assign.length);
  assert.equal(chart.node.getAttribute('role'), 'application');
  assert.equal(chart.node.getAttribute('tabindex'), '0');
  assert.match(chart.node.getAttribute('aria-label'), /arrow/i);
  assert.ok(findAll(svg, (n) => n.tagName === 'pattern').length === 1, 'the hatch pattern for no-data');
  chart.destroy();
});

test('dragging selects a range, snapped to slice boundaries; a tiny drag is a click', () => {
  const { chart, calls, ptr, px } = mountChart();
  ptr('pointerdown', 100);
  ptr('pointermove', 1000);
  ptr('pointerup', 1000);
  assert.equal(calls.select.length, 1);
  assert.equal(calls.select[0].start, 100);
  assert.ok(Math.abs(calls.select[0].end - 1000) < 12);
  assert.deepEqual(chart.getSelection(), calls.select[0]);
  // dragging backwards works the same way
  ptr('pointerdown', 1500);
  ptr('pointermove', 1000);
  ptr('pointerup', 1000);
  assert.ok(calls.select[1].start <= 1000 + 12 && calls.select[1].end >= 1500 - 12);
  // snapping: ending 2 px away from the 1800 boundary lands exactly on it
  ptr('pointerdown', 100);
  ptr('pointermove', 1800 - 2 / 0.25);
  ptr('pointerup', 1800 - 2 / 0.25);
  assert.equal(calls.select[2].end, 1800);
  // a click inside a run selects that whole run (0..1800)
  ptr('pointerdown', 500);
  ptr('pointerup', 500);
  assert.deepEqual(calls.select[3], { start: 0, end: 1800 });
  void px;
  chart.destroy();
});

test('keyboard: arrows walk the runs, Shift extends, Home/End jump, Enter activates, Escape clears', () => {
  const { chart, calls } = mountChart();
  const key = (k, extra = {}) => {
    const ev = fakeEvent('keydown', { key: k, ...extra });
    chart.node.dispatchEvent(ev);
    return ev;
  };
  const r1 = key('ArrowRight');
  assert.equal(r1.defaultPrevented, true);
  assert.deepEqual(calls.select.at(-1), { start: 0, end: 1800 });
  key('ArrowRight');
  assert.deepEqual(calls.select.at(-1), { start: 1800, end: 2400 }); // the idle run is reachable too
  key('ArrowRight', { shiftKey: true });
  assert.deepEqual(calls.select.at(-1), { start: 1800, end: 3600 });
  key('ArrowLeft');
  assert.deepEqual(calls.select.at(-1), { start: 1800, end: 2400 });
  key('End');
  assert.deepEqual(calls.select.at(-1), { start: 2400, end: 3600 });
  key('Home');
  assert.deepEqual(calls.select.at(-1), { start: 0, end: 1800 });
  key('Enter');
  assert.equal(calls.activate, 1);
  const esc = key('Escape');
  assert.equal(calls.select.at(-1), null);
  assert.equal(esc.defaultPrevented, true);
  assert.equal(chart.getSelection(), null);
  // Escape with nothing selected is left alone (the shell closes dialogs with it)
  assert.equal(key('Escape').defaultPrevented, false);
  chart.destroy();
});

test('arrow keys on the chart do not reach the global day navigation', () => {
  const { chart } = mountChart();
  let reached = false;
  const h = () => { reached = true; };
  globalThis.document.addEventListener('keydown', h);
  chart.node.dispatchEvent(fakeEvent('keydown', { key: 'ArrowRight' }));
  globalThis.document.removeEventListener('keydown', h);
  assert.equal(reached, false);
  chart.destroy();
});

test('hover reports the info under the pointer and clears when the pointer leaves', () => {
  const { chart, calls, ptr } = mountChart();
  ptr('pointermove', 900);
  assert.equal(calls.hover.at(-1).slice.ctx_key, 'vscode|project=atlas');
  assert.equal(calls.hover.at(-1).meeting.title, 'Weekly sync');
  const tip = chart.node.querySelector('.ch-tip');
  assert.equal(tip.hidden, false);
  ptr('pointerleave', 900);
  assert.equal(calls.hover.at(-1), null);
  assert.equal(tip.hidden, true);
  chart.destroy();
});

test('clicking a commit marker reports the evidence instead of selecting a run', () => {
  const { chart, calls, ptr, L } = mountChart();
  const lane = L.lanes.find((l) => l.id === 'evidence');
  ptr('pointerdown', 900, lane.y + 10);
  ptr('pointerup', 900, lane.y + 10);
  assert.equal(calls.evidence.length, 1);
  assert.equal(calls.evidence[0].repo, 'atlas');
  assert.equal(calls.select.length, 0);
  chart.destroy();
});

test('setSelection draws the selection overlay with its label and clears it', () => {
  const { chart } = mountChart();
  chart.setSelection({ start: 0, end: 1800 });
  assert.match(chart.node.textContent, /30m/);
  assert.ok(chart.node.querySelector('.ch-sel-fill'));
  chart.setSelection(null);
  assert.equal(chart.node.querySelector('.ch-sel-fill'), null);
  chart.destroy();
});

test('now marker is drawn only when now is inside the axis', () => {
  const m = mountChart();
  m.chart.setData(day({ now: 1200 }));
  assert.ok(m.chart.node.querySelector('.ch-now'));
  m.chart.setData(day({ now: 99999 }));
  assert.equal(m.chart.node.querySelector('.ch-now'), null);
  m.chart.destroy();
});

// ------------------------------------------------------------------------------------------ zoom

test('zoomWindow keeps the anchor where it is, stays inside the axis, and never goes narrower than five minutes', () => {
  const base = { start: 0, end: 36000 }; // ten hours
  const half = C.zoomWindow(base, base, 0.5, 18000);
  assert.deepEqual(half, { start: 9000, end: 27000 }, 'zooming in around the middle halves the span around it');
  const side = C.zoomWindow(base, base, 0.5, 0); // anchored at the left edge: the left edge stays
  assert.deepEqual(side, { start: 0, end: 18000 });
  const again = C.zoomWindow(base, side, 0.5, 9000); // the anchor keeps its fraction of the window
  assert.deepEqual(again, { start: 4500, end: 13500 });
  assert.deepEqual(C.zoomWindow(base, half, 100, 18000), base, 'zooming out far enough is the whole axis again');
  assert.deepEqual(C.zoomWindow(base, half, 2, 18000), base);
  const tight = C.zoomWindow(base, base, 0.0001, 18000);
  assert.equal(tight.end - tight.start, C.MIN_ZOOM_SPAN_S);
  const edge = C.zoomWindow(base, { start: 30000, end: 36000 }, 0.5, 36000); // the right edge is the anchor
  assert.equal(edge.end, 36000);
  assert.ok(edge.start >= base.start);
  assert.deepEqual(C.zoomWindow({ start: 0, end: 120 }, { start: 0, end: 120 }, 0.5, 60), { start: 0, end: 120 }, 'an axis shorter than the minimum cannot be zoomed');
  assert.deepEqual(C.zoomWindow(base, half, 0.5, NaN), { start: 13500, end: 22500 }, 'no anchor: the middle of the window');
});

test('panWindow moves the window and holds it inside the axis; isZoomed tells a part from the whole', () => {
  const base = { start: 0, end: 36000 };
  const view = { start: 9000, end: 18000 };
  assert.deepEqual(C.panWindow(base, view, 3000), { start: 12000, end: 21000 });
  assert.deepEqual(C.panWindow(base, view, -99999), { start: 0, end: 9000 });
  assert.deepEqual(C.panWindow(base, view, 99999), { start: 27000, end: 36000 });
  assert.equal(C.isZoomed(base, view), true);
  assert.equal(C.isZoomed(base, base), false);
  assert.equal(C.isZoomed(base, null), false);
});

test('windowAround frames a range with a margin and never gets narrower than five minutes', () => {
  const base = { start: 0, end: 36000 };
  assert.deepEqual(C.windowAround(base, { start: 10000, end: 11000 }), { start: 9900, end: 11100 });
  const tiny = C.windowAround(base, { start: 10000, end: 10010 });
  assert.equal(tiny.end - tiny.start, C.MIN_ZOOM_SPAN_S);
  assert.ok(tiny.start < 10000 && tiny.end > 10010, 'the range is inside it');
  assert.deepEqual(C.windowAround(base, { start: 100, end: 35000 }), base, 'a range that fills the axis is the axis');
  assert.deepEqual(C.windowAround(base, { start: 10, end: 20 }), { start: 0, end: C.MIN_ZOOM_SPAN_S }, 'at the edge of the axis the window slides in instead of shrinking');
  assert.deepEqual(C.windowAround(base, { start: 35990, end: 36000 }), { start: 36000 - C.MIN_ZOOM_SPAN_S, end: 36000 });
});

test('layoutTimeline zoomed in only lays out the blocks inside the window, and the ticks follow the window', () => {
  const all = C.layoutTimeline(day(), { width: 900 });
  assert.equal(all.runs.length, 3);
  const zoomed = C.layoutTimeline(day({ axisStart: 2400, axisEnd: 3600 }), { width: 900 });
  assert.deepEqual(zoomed.runs.map((r) => r.label), ['Chrome · github.com'], 'blocks before the window are not drawn');
  assert.equal(zoomed.marks.runs.length, 1);
  assert.ok(zoomed.marks.runs[0].w > all.marks.runs[2].w, 'the block is wider when zoomed in');
  for (const m of [...zoomed.marks.runs, ...zoomed.marks.assign, ...zoomed.marks.meetings, ...zoomed.marks.gaps]) {
    assert.ok(m.x >= zoomed.plot.x0 - 0.01 && m.x + m.w <= zoomed.plot.x1 + 0.01);
  }
  const minutes = C.niceTicks(ts('2026-12-03T09:00:00'), ts('2026-12-03T09:20:00'), 900);
  assert.deepEqual(minutes.slice(0, 3).map((t) => t.label), ['09:00', '09:02', '09:04'], 'a twenty minute window is ticked by minutes');
});

test('Ctrl + wheel zooms around the pointer, a sideways wheel pans, a plain wheel is left to the page', () => {
  const zooms = [];
  const pans = [];
  const { chart, L, px } = mountChart({ onZoom: (z) => zooms.push(z), onPan: (p) => pans.push(p) });
  const wheel = (init) => {
    const ev = fakeEvent('wheel', init);
    chart.node.dispatchEvent(ev);
    return ev;
  };
  const plain = wheel({ deltaY: 120, deltaX: 0, clientX: px(1800) });
  assert.equal(plain.defaultPrevented, false, 'the page scrolls');
  assert.equal(zooms.length + pans.length, 0);
  const out = wheel({ deltaY: 120, ctrlKey: true, clientX: px(1800) });
  assert.equal(out.defaultPrevented, true, 'the browser does not zoom the whole page');
  assert.ok(zooms[0].factor > 1, 'wheel down zooms out');
  assert.ok(Math.abs(zooms[0].anchorTs - 1800) < 30, 'around the pointer');
  wheel({ deltaY: -120, ctrlKey: true, clientX: px(600) });
  assert.ok(zooms[1].factor < 1, 'wheel up zooms in');
  const side = wheel({ deltaX: 90, deltaY: 0 });
  assert.equal(side.defaultPrevented, true);
  assert.ok(Math.abs(pans[0].seconds - 90 / L.scale.pxPerSec) < 1e-6);
  const shifted = wheel({ deltaY: -60, shiftKey: true });
  assert.ok(pans[1].seconds < 0);
  chart.destroy();
});

test('the + and - keys zoom (around the selection when there is one), 0 shows everything, and Ctrl + plus is left to the browser', () => {
  const zooms = [];
  const { chart } = mountChart({ onZoom: (z) => zooms.push(z) });
  const key = (k, extra = {}) => {
    const ev = fakeEvent('keydown', { key: k, ...extra });
    chart.node.dispatchEvent(ev);
    return ev;
  };
  key('+');
  assert.deepEqual(zooms.at(-1), { factor: 0.5, anchorTs: 1800 }, 'no selection: the middle of the view');
  chart.setSelection({ start: 600, end: 1000 });
  key('-');
  assert.deepEqual(zooms.at(-1), { factor: 2, anchorTs: 800 }, 'a selection: its middle');
  key('0');
  assert.deepEqual(zooms.at(-1), { reset: true });
  const before = zooms.length;
  assert.equal(key('+', { ctrlKey: true }).defaultPrevented, false);
  assert.equal(zooms.length, before);
  chart.destroy();
});

test('a selection outside the zoomed window draws nothing, and the keyboard cursor starts over when the window moves', () => {
  const { chart } = mountChart();
  chart.setSelection({ start: 100, end: 500 });
  assert.equal(findAll(chart.node, (n) => n.className === 'ch-sel-fill').length, 1);
  chart.setData(day({ axisStart: 2400, axisEnd: 3600 }));
  assert.equal(findAll(chart.node, (n) => n.className === 'ch-sel-fill').length, 0, 'it is somewhere else on the day');
  chart.setSelection({ start: 2500, end: 3000 });
  assert.equal(findAll(chart.node, (n) => n.className === 'ch-sel-fill').length, 1);
  chart.destroy();
});
