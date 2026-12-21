// Date and number formatting helpers of ui.js. The contract shared with the other views is:
// fmtDuration "2h 05m" / "45m" / "30s", fmtHours "7h48" / "45m", fmtDay "Thu 3 Dec".
// Run: node --test tests/js/ui-format.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';

const UI = await import('../../kiply/web/ui.js');
const { fmtDuration, fmtHours, fmtDecimalHours, fmtDay, fmtClock, fmtClockSeconds, fmtDateTime, fmtAgo, parseDay, dayString, todayStr, addDays, mondayOf, weekRange, isWeekend, weekdayShort, shortText } = UI;

const local = (y, mo, d, h = 0, mi = 0, s = 0) => new Date(y, mo - 1, d, h, mi, s).getTime() / 1000;

test('fmtDuration', () => {
  const table = [[0, '0s'], [-5, '0s'], [NaN, '0s'], [undefined, '0s'], [Infinity, '0s'], [1, '1s'], [30, '30s'], [59, '59s'], [59.6, '1m'], [60, '1m'], [89, '1m'], [90, '2m'], [2700, '45m'], [3540, '59m'],
    [3599, '1h 00m'], [3600, '1h 00m'], [7500, '2h 05m'], [8 * 3600 + 30 * 60, '8h 30m'], [100 * 3600, '100h 00m']];
  for (const [input, want] of table) assert.equal(fmtDuration(input), want, String(input));
});

test('fmtHours', () => {
  const table = [[0, '0m'], [-1, '0m'], [NaN, '0m'], [1, '1m'], [45, '45m'], [59, '59m'], [59.6, '1h00'], [60, '1h00'], [80, '1h20'], [468, '7h48'], [510, '8h30'], [605, '10h05']];
  for (const [input, want] of table) assert.equal(fmtHours(input), want, String(input));
});

test('fmtDecimalHours', () => {
  assert.equal(fmtDecimalHours(450), '7.5 h');
  assert.equal(fmtDecimalHours(45), '0.75 h');
  assert.equal(fmtDecimalHours(0), '0 h');
  assert.equal(fmtDecimalHours('x'), '');
});

test('fmtDay', () => {
  assert.equal(fmtDay('2026-12-03'), 'Thu 3 Dec');
  assert.equal(fmtDay('2026-12-03', { year: true }), 'Thu 3 Dec 2026');
  assert.equal(fmtDay('2026-01-01'), 'Thu 1 Jan');
  assert.equal(fmtDay('garbage'), 'garbage');
  assert.equal(fmtDay(null), '');
});

test('parseDay refuses what is not a real calendar day', () => {
  assert.equal(parseDay('2026-02-31'), null, 'February 31st must not roll over to March');
  assert.equal(parseDay('2026-13-01'), null);
  assert.equal(parseDay('2026-00-10'), null);
  assert.equal(parseDay('2026-04-31'), null);
  assert.equal(parseDay('2026-1-1'), null);
  assert.equal(parseDay('2026-12-03T10:00'), null);
  assert.equal(parseDay(undefined), null);
  assert.equal(dayString(parseDay('2028-02-29')), '2028-02-29', 'leap day');
  assert.equal(parseDay('2027-02-29'), null);
});

test('addDays crosses month, year and DST boundaries by calendar days', () => {
  assert.equal(addDays('2026-12-31', 1), '2027-01-01');
  assert.equal(addDays('2026-03-01', -1), '2026-02-28');
  assert.equal(addDays('2026-10-24', 1), '2026-10-25');
  assert.equal(addDays('2026-10-24', 2), '2026-10-26', 'the 25-hour day of the DST change counts as one day');
  assert.equal(addDays('2026-03-28', 2), '2026-03-30', 'the 23-hour day of the DST change counts as one day');
  assert.equal(addDays('2026-12-03', 0), '2026-12-03');
});

test('mondayOf and weekRange', () => {
  assert.equal(mondayOf('2026-12-03'), '2026-11-30');
  assert.equal(mondayOf('2026-11-30'), '2026-11-30');
  assert.equal(mondayOf('2026-12-06'), '2026-11-30', 'Sunday belongs to the week that started on Monday');
  assert.equal(mondayOf('2026-12-07'), '2026-12-07');
  assert.deepEqual(weekRange('2026-12-03', '2026-12-03'), { from: '2026-11-30', to: '2026-12-03' }, 'the current week stops today');
  assert.deepEqual(weekRange('2026-12-03', '2026-12-20'), { from: '2026-11-30', to: '2026-12-06' });
  assert.deepEqual(weekRange('2026-11-18', '2026-12-03'), { from: '2026-11-16', to: '2026-11-22' });
});

test('isWeekend and weekdayShort', () => {
  assert.equal(isWeekend('2026-12-05'), true);
  assert.equal(isWeekend('2026-12-06'), true);
  assert.equal(isWeekend('2026-12-07'), false);
  assert.equal(isWeekend('nope'), false);
  assert.equal(weekdayShort('2026-12-06'), 'Sun');
  assert.equal(weekdayShort('2026-12-07'), 'Mon');
  assert.equal(weekdayShort('nope'), '');
});

test('todayStr uses the local calendar day, not UTC', () => {
  assert.equal(todayStr(new Date(2026, 0, 5, 0, 30)), '2026-01-05');
  assert.equal(todayStr(new Date(2026, 0, 5, 23, 59)), '2026-01-05');
});

test('clock formats use the local wall clock', () => {
  assert.equal(fmtClock(local(2026, 12, 3, 9, 41)), '09:41');
  assert.equal(fmtClock(local(2026, 12, 3, 0, 5)), '00:05');
  assert.equal(fmtClock(local(2026, 12, 3, 23, 59, 59)), '23:59');
  assert.equal(fmtClockSeconds(local(2026, 12, 3, 9, 41, 7)), '09:41:07');
  assert.equal(fmtDateTime(local(2026, 12, 3, 9, 41)), 'Thu 3 Dec 09:41');
  assert.equal(fmtClock(NaN), '--:--');
  assert.equal(fmtClock(null), '--:--', 'a missing timestamp is not the epoch');
  assert.equal(fmtDateTime(null), '');
  assert.equal(fmtClockSeconds(undefined), '--:--:--');
  assert.equal(fmtDateTime(NaN), '');
});

test('fmtAgo thresholds', () => {
  assert.equal(fmtAgo(0), 'just now');
  assert.equal(fmtAgo(9), 'just now');
  assert.equal(fmtAgo(10), '10s ago');
  assert.equal(fmtAgo(89), '89s ago');
  assert.equal(fmtAgo(120), '2m ago');
  assert.equal(fmtAgo(3600), '60m ago');
  assert.equal(fmtAgo(5400), '2h ago');
  assert.equal(fmtAgo(86400), '24h ago');
  assert.equal(fmtAgo(3 * 86400), '3d ago');
  assert.equal(fmtAgo(null), 'never');
  assert.equal(fmtAgo(NaN), 'never');
});

test('shortText cuts with an ellipsis and survives non-strings', () => {
  assert.equal(shortText('abc', 10), 'abc');
  assert.equal(shortText('abcdefghij', 5), 'abcd…');
  assert.equal(shortText(null), '');
  assert.equal(shortText('x'.repeat(301)).length, 300);
});
