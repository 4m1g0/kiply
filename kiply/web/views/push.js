// Push view: preview the hours, edit them, send them to OpenProject, and keep an eye on what was sent.
//
// This is the only screen that can make the daemon write to OpenProject, so it is deliberately strict: Send is
// enabled only when the preview is clean, every included entry has an activity, every override is an explicit
// tick, and the confirmation dialog states what will happen. The daemon repeats every check; the checks here
// are a mirror so that the user finds out before pressing the button, never instead of the daemon.

import { get, post, ApiError } from '../api.js';
import { looksNonEnglish } from '../assign_dialog.js';
import { createPushBanner } from '../proposals.js';
import {
  el, clear, icon, field, uid, loading, emptyState, errorPanel, statusMark, badge, toast, confirmDialog, openDialog, link, announceChange,
  state, fmtHours, fmtDecimalHours, fmtDay, fmtClockSeconds, fmtDateTime, fmtDuration, todayStr, addDays, parseDay, weekdayShort, isWeekend, shortText, safeHttpUrl, openProjectUrl, wpHref,
} from '../ui.js';

const MAX_RANGE_DAYS = 31;
export const FIRST_PUSH_TEXT = 'Nothing has been pushed by Kiply yet, so the first push is limited to one entry. Untick the others, send this one, check it in OpenProject, then push the rest.';
const OVERRIDE_LABEL = { cap: 'daily cap', scope: 'project scope', weekend: 'weekend' };

// --------------------------------------------------------------------------- pure logic (unit tested)

export const entryKey = (e) => `${e.date}|${e.wp?.id ?? ''}|${e.activity?.id ?? ''}`;

export function msgOf(x) {
  if (typeof x === 'string') return x;
  if (x && typeof x === 'object') return String(x.message || x.text || x.code || '');
  return '';
}
const codeOf = (x) => (x && typeof x === 'object' ? String(x.code || '') : '');

// Codes the daemon attaches to entry and plan errors (pushplan.py) and the override that can clear each one.
const CODE_OVERRIDE = { out_of_scope: 'scope', log_permission_unknown: 'scope', weekend: 'weekend', over_cap: 'cap', scope: 'scope', cap: 'cap' };

/**
 * Which explicit override (if any) could clear this entry error. The daemon's error code decides when there is
 * one; the wording is only a fallback for errors that arrive without a code. Anything unrecognised is not overridable.
 */
export function errorOverride(err, code = '') {
  const c = code || codeOf(err);
  if (c) return Object.prototype.hasOwnProperty.call(CODE_OVERRIDE, c) ? CODE_OVERRIDE[c] : null;
  const hay = msgOf(err).toLowerCase();
  if (/ledger|cannot verify|could not verify|can_log_time|cannot log|log time|permission/.test(hay)) return null;
  if (/weekend|saturday|sunday/.test(hay)) return 'weekend';
  if (/\bscope\b|outside/.test(hay)) return 'scope';
  if (/over[ _-]?cap|daily cap|\bcap\b|over the|exceed/.test(hay)) return 'cap';
  return null;
}

/** The daemon sends errors as strings with a parallel list of codes; accept objects as well. */
function withCodes(items, codes) {
  return (items || []).map((x, i) => (x && typeof x === 'object' ? x : { message: String(x ?? ''), code: (codes || [])[i] || '' }));
}

export function isLanguageWarning(w) {
  return /english|language|non-ascii|spanish/.test(`${codeOf(w)} ${msgOf(w)}`.toLowerCase());
}

export function heatBucket(minutes, max) {
  if (!(minutes > 0) || !(max > 0)) return null;
  return Math.min(6, Math.max(0, Math.ceil((minutes / max) * 7) - 1));
}

/** Reduce minutes so that the total fits, in multiples of `quantum` by largest remainder (1 minute when the room is smaller). */
export function fitToCap(items, avail, quantum = 15) {
  const total = items.reduce((a, i) => a + i.minutes, 0);
  const result = {};
  items.forEach((i) => { result[i.id] = i.minutes; });
  if (total <= avail) return result;
  if (avail <= 0) {
    items.forEach((i) => { result[i.id] = 0; });
    return result;
  }
  const q = avail >= quantum ? quantum : 1;
  const target = Math.floor(avail / q) * q;
  const parts = items.map((i) => {
    const raw = (i.minutes * target) / total;
    const base = Math.floor(raw / q) * q;
    return { id: i.id, base, frac: raw - base };
  });
  let left = target - parts.reduce((a, p) => a + p.base, 0);
  for (const p of [...parts].sort((a, b) => b.frac - a.frac)) {
    if (left < q) break;
    p.base += q;
    left -= q;
  }
  parts.forEach((p) => { result[p.id] = p.base; });
  return result;
}

export function initialEdit(entry) {
  return {
    include: entry.include !== false,
    minutes: entry.minutes,
    comment: entry.comment || '',
    commentEdited: false,
    activityId: entry.activity ? entry.activity.id : null,
    overrides: new Set(),
    ackLanguage: false,
  };
}

/** What the daemon proposed for an entry: the baseline to tell "the user changed it" from "it is just what was proposed". */
const proposalOf = (entry) => ({ include: entry.include !== false, minutes: entry.minutes, activityId: entry.activity ? entry.activity.id : null });

/** Did the user change anything on this entry compared with what the daemon proposed (`base`)? */
export function isEdited(edit, base) {
  return edit.include !== base.include || edit.minutes !== base.minutes || edit.commentEdited === true
    || (edit.activityId ?? null) !== (base.activityId ?? null) || edit.overrides.size > 0 || edit.ackLanguage === true;
}

/**
 * Carry the user's edits over to a fresh plan, matching entries by (date, work package, activity). Only what the user
 * really changed is carried: an untouched value follows the new proposal. `reapplied` counts the entries the user had changed.
 */
export function reapplyEdits(entries, saved) {
  const edits = new Map();
  let reapplied = 0;
  for (const e of entries) {
    const edit = initialEdit(e);
    const old = saved.get(entryKey(e)) || saved.get(`${e.date}|${e.wp?.id ?? ''}|*`);
    if (old) {
      const base = old.base || proposalOf(e);
      if (isEdited(old, base)) reapplied += 1;
      if (old.include !== base.include) edit.include = old.include;
      if (old.minutes !== base.minutes) edit.minutes = old.minutes;
      if (old.commentEdited) {
        edit.comment = old.comment;
        edit.commentEdited = true;
      }
      if (old.activityId !== null && old.activityId !== undefined) edit.activityId = old.activityId;
      edit.overrides = new Set(old.overrides);
      edit.ackLanguage = old.ackLanguage;
    }
    edits.set(e.id, edit);
  }
  return { edits, reapplied };
}

/**
 * A push proposal may carry a comment for some of its entries, keyed by day and work package (`{date, wp_id, comment}`, the
 * daemon validated them like a typed comment). They are filled in exactly as if the user had typed them: editable, sent only
 * with a push the user confirms, and nothing in the entry or in the request says where the text came from. An entry split by
 * activity gets the same comment on each part. Returns how many entries were filled in.
 */
export function applyProposalComments(entries, edits, comments) {
  const byKey = new Map();
  for (const c of Array.isArray(comments) ? comments : []) {
    if (c && typeof c.date === 'string' && Number.isInteger(c.wp_id) && typeof c.comment === 'string' && c.comment.trim()) byKey.set(`${c.date}|${c.wp_id}`, c.comment);
  }
  let filled = 0;
  for (const e of entries || []) {
    const text = byKey.get(`${e.date}|${e.wp?.id ?? ''}`);
    const ed = edits.get(e.id);
    if (text === undefined || !ed) continue;
    ed.comment = text;
    ed.commentEdited = text !== (e.comment || '');
    filled += 1;
  }
  return filled;
}

/** The line that says which proposal the plan on screen was opened from (the only place the proposal shows). */
export function proposalContextText(ctx) {
  const range = ctx.from === ctx.to ? fmtDay(ctx.from) : `${fmtDay(ctx.from)} to ${fmtDay(ctx.to)}`;
  const filled = ctx.filled === 1 ? 'The comment of 1 entry is filled in: edit it as you like. '
    : ctx.filled > 1 ? `The comments of ${ctx.filled} entries are filled in: edit them as you like. ` : '';
  return `Opened from the push proposal for ${range}. ${filled}Nothing is sent until you confirm.`;
}

export function snapshotEdits(plan, edits) {
  const saved = new Map();
  for (const e of plan.entries || []) {
    const ed = edits.get(e.id);
    if (!ed) continue;
    // keyed by the activity the user chose, so a changed activity still finds its way into the new plan
    const kept = { ...ed, base: proposalOf(e) };
    saved.set(entryKey({ ...e, activity: ed.activityId !== null && ed.activityId !== undefined ? { id: ed.activityId } : e.activity }), kept);
    saved.set(entryKey(e), kept);
  }
  return saved;
}

const validMinutes = (m) => Number.isInteger(m) && m >= 1 && m <= 1440;

/**
 * Mirror of the daemon's checks on the edited values.
 * @returns {{blockers: string[], includedCount: number, includedMinutes: number, days: object, entries: object}}
 */
export function evaluatePlan(plan, edits, confirmDays = new Set(), opts = {}) {
  const minEntry = opts.minEntryMinutes ?? 0;
  const out = { blockers: [], includedCount: 0, includedMinutes: 0, days: {}, entries: {} };
  const byDay = new Map();
  for (const e of plan.entries || []) {
    if (!byDay.has(e.date)) byDay.set(e.date, []);
    byDay.get(e.date).push(e);
  }
  for (const day of plan.days || []) byDay.has(day.date) || byDay.set(day.date, []);
  for (const [date, entries] of byDay) {
    const day = (plan.days || []).find((d) => d.date === date) || { date, cap_minutes: 0, already_logged_minutes: 0, pending_ledger_minutes: 0 };
    let planned = 0;
    for (const e of entries) {
      const ed = edits.get(e.id);
      if (ed && ed.include && validMinutes(ed.minutes)) planned += ed.minutes;
    }
    // `already_logged_minutes` already includes the pending ledger rows (SPEC 8.4); `pending_ledger_minutes` is the part of it
    // that OpenProject does not show yet and must not be subtracted a second time.
    const avail = (day.cap_minutes || 0) - (day.already_logged_minutes || 0);
    const over = Math.max(0, planned - avail);
    const anyIncluded = entries.some((e) => edits.get(e.id)?.include);
    const dayInfo = { planned, avail, over, remaining: Math.max(0, avail - planned), blockers: [], ledgerFailed: !!day.ledger_fetch_failed };
    if (day.ledger_fetch_failed && anyIncluded) dayInfo.blockers.push('Cannot verify the hours already logged in OpenProject. Try again when OpenProject answers.');
    if (day.flagged && anyIncluded && !confirmDays.has(date)) dayInfo.blockers.push(`Confirm that ${fmtDay(date)} is a normal working day.`);
    out.days[date] = dayInfo;
    for (const b of dayInfo.blockers) out.blockers.push(b);
    for (const e of entries) {
      const ed = edits.get(e.id);
      const info = { messages: [], blockers: [], offered: new Set(), needsAck: false };
      out.entries[e.id] = info;
      if (!ed) continue;
      const label = `${e.wp?.key || `#${e.wp?.id}`} on ${fmtDay(date)}`;
      for (const w of e.warnings || []) info.messages.push({ kind: 'warn', text: msgOf(w) });
      if (!ed.include) continue;
      out.includedCount += 1;
      if (validMinutes(ed.minutes)) out.includedMinutes += ed.minutes;
      const block = (text) => { info.blockers.push(text); info.messages.push({ kind: 'error', text }); out.blockers.push(`${label}: ${text}`); };
      if (!validMinutes(ed.minutes)) block('Minutes must be a whole number between 1 and 1440.');
      else if (minEntry && ed.minutes < minEntry) block(`Below the smallest entry of ${fmtHours(minEntry)}: increase it or untick the entry.`);
      for (const err of withCodes(e.errors, e.error_codes)) {
        const ov = errorOverride(err);
        if (ov === 'cap') continue; // recomputed below from the edited minutes
        const code = codeOf(err);
        const stale = (code === 'activity_required' && ed.activityId)
          || (code === 'activity_invalid' && ed.activityId && ed.activityId !== (e.activity ? e.activity.id : null))
          || (code === 'min_entry' && ed.minutes !== e.minutes)
          || (!code && !ov && /activity/i.test(msgOf(err)) && ed.activityId);
        if (stale) continue; // the user already fixed this by editing the entry; checked again below
        if (ov && (e.allowed_overrides || []).includes(ov)) {
          info.offered.add(ov);
          if (ed.overrides.has(ov)) info.messages.push({ kind: 'override', text: `${msgOf(err)} (override ticked)` });
          else block(msgOf(err));
        } else {
          block(msgOf(err) || 'The daemon reports a problem with this entry.');
        }
      }
      if (over > 0 && !day.ledger_fetch_failed) {
        info.offered.add('cap');
        if (ed.overrides.has('cap')) info.messages.push({ kind: 'override', text: `Over the daily cap by ${fmtHours(over)} (override ticked)` });
        else block(`The day is over the daily cap by ${fmtHours(over)}. Fit to cap, untick entries, or override.`);
      }
      if (day.ledger_fetch_failed) block('Cannot verify the hours already logged in OpenProject.');
      if (!ed.activityId) block('Choose an activity.');
      const serverLang = (e.warnings || []).some(isLanguageWarning);
      info.needsAck = ed.commentEdited ? looksNonEnglish(ed.comment) : serverLang;
      if (info.needsAck && !ed.ackLanguage) block('The comment does not look English. Edit it, or confirm it is intended.');
    }
  }
  // The daemon builds a plan-level blocker from the entries that were ticked at preview time and never recomputes it, but
  // unticked entries never contribute blocking errors (SPEC 8.8). So a blocker is tied to the entries that carry its error
  // code and stands only while one of them is ticked. A blocker that no entry carries (or that has no code) cannot be
  // traced to anything the user can untick, so it always stands: fail closed.
  const carriers = new Map();
  for (const e of plan.entries || []) {
    for (const err of withCodes(e.errors, e.error_codes)) {
      const code = codeOf(err);
      if (code) carriers.set(code, [...(carriers.get(code) || []), e.id]);
    }
  }
  for (const b of withCodes(plan.blocking_errors, plan.blocking_error_codes)) {
    if (errorOverride(b) === 'cap') continue;
    const from = carriers.get(codeOf(b));
    if (from && !from.some((id) => edits.get(id)?.include)) continue;
    out.blockers.push(msgOf(b));
  }
  // first in the list: with many problems the list is cut, and this one explains the rest of the screen
  if (plan.first_push === true && out.includedCount > 1) out.blockers.unshift(FIRST_PUSH_TEXT);
  return out;
}

/**
 * First push helper: the id of the entry that is safest to send alone, i.e. the smallest included entry that has no
 * problem at all when it is the only one ticked (ties: the earliest day). Null when no entry is ready.
 */
export function firstPushCandidate(plan, edits) {
  const ranked = (plan.entries || []).filter((e) => edits.get(e.id)?.include && validMinutes(edits.get(e.id).minutes))
    .sort((a, b) => edits.get(a.id).minutes - edits.get(b.id).minutes || a.date.localeCompare(b.date));
  for (const e of ranked) {
    const only = new Map([...edits].map(([id, ed]) => [id, { ...ed, include: id === e.id }]));
    const ev = evaluatePlan({ ...plan, first_push: false }, only, new Set((plan.days || []).filter((d) => d.flagged).map((d) => d.date)));
    if (!ev.blockers.length) return e.id;
  }
  return null;
}

export function buildExecuteBody(plan, edits, confirmDays) {
  const days = new Set((plan.entries || []).filter((e) => edits.get(e.id)?.include).map((e) => e.date));
  const flagged = new Set((plan.days || []).filter((d) => d.flagged).map((d) => d.date));
  return {
    plan_id: plan.plan_id,
    confirm: true,
    entries: (plan.entries || []).map((e) => {
      const ed = edits.get(e.id);
      return {
        id: e.id,
        include: !!ed.include,
        minutes: ed.minutes,
        comment: ed.comment,
        activity_id: ed.activityId,
        overrides: [...ed.overrides].sort(),
        ack_language: !!ed.ackLanguage,
      };
    }),
    confirm_days: [...confirmDays].filter((d) => days.has(d) && flagged.has(d)).sort(),
  };
}

/** Accept the plausible shapes of POST /api/pushes/verify: a list of ids or of flagged ledger rows. */
export function normalizeVerify(resp) {
  const ids = new Set();
  const take = (list) => (Array.isArray(list) ? list : []).forEach((x) => {
    const id = typeof x === 'object' && x ? (x.push_id ?? x.id) : x;
    if (id !== undefined && id !== null) ids.add(Number(id));
  });
  if (!resp) return ids;
  take(resp.missing_in_op);
  take(resp.missing);
  (Array.isArray(resp.entries) ? resp.entries : Array.isArray(resp.pushes) ? resp.pushes : []).forEach((x) => {
    if (x && (x.missing_in_op === true || x.status === 'missing_in_op')) ids.add(Number(x.push_id ?? x.id));
  });
  return ids;
}

export function defaultRange(days, today) {
  const yesterday = addDays(today, -1);
  const earliest = addDays(today, -MAX_RANGE_DAYS);
  const pushable = (days || []).filter((d) => d.pushable_s > 0 && !d.dismissed && d.date >= earliest && d.date <= yesterday).map((d) => d.date).sort();
  return { from: pushable.length ? pushable[0] : yesterday, to: yesterday, found: pushable.length };
}

/**
 * The range sent to the daemon. The daemon only plans today when today lies inside [from, to] and "include_today" is on,
 * so ticking "Include today" must extend the end of the range to today.
 */
export function previewRange(range, includeToday, today) {
  return { from: range.from, to: includeToday ? today : range.to };
}

/** Keep the "Include today" tick and the To date consistent: ticking sets To to today, unticking undoes exactly that. */
export function toAfterTodayToggle(to, include, today) {
  if (include) return today;
  return to === today ? addDays(today, -1) : to;
}

/** Unticked entries come back as "skipped": they are not worth a row each, only a count. */
export function splitResults(results) {
  const shown = (results || []).filter((x) => x.status !== 'skipped');
  return { shown, skipped: (results || []).length - shown.length };
}

export function validateRange(from, to, today) {
  const a = parseDay(from);
  const b = parseDay(to);
  if (!a || !b) return 'Choose both dates.';
  if (from > to) return 'The start must not be after the end.';
  if (to > today) return 'The range cannot end in the future. Use "Include today" for today.';
  if ((b - a) / 86400000 + 1 > MAX_RANGE_DAYS) return `A preview covers at most ${MAX_RANGE_DAYS} days.`;
  return null;
}

// --- unassigned remainder (G9)

// Unassigned time below one minute is a rounding or boundary leftover that nobody can usefully assign: it is neither offered
// for assignment (the tile, the per-day link) nor treated as something the user left behind. Real unassigned time stays visible.
export const MIN_ACTIONABLE_UNASSIGNED_S = 60;

export function actionableUnassigned(seconds) {
  const s = Number(seconds);
  return Number.isFinite(s) && s >= MIN_ACTIONABLE_UNASSIGNED_S ? s : 0;
}

// --- history: the audit range and the recovery of a push whose outcome is unknown (G3, G5)

const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
export const VERIFY_MAX_DAYS = 400; // pushplan.VERIFY_MAX_RANGE_DAYS: how far back the daemon audits (the preview's 31 days do not apply)
const MAX_ENTRY_ID = 2 ** 31 - 1; // api.MAX_ID: no id column holds more
const MAX_CANDIDATES = 20;
const MAX_CARRIED = 100;
const MISMATCH_ORDER = ['day', 'work package', 'minutes', 'owner']; // the words pushplan._check_confirm_target uses, in its order
const isEntryId = (n) => Number.isSafeInteger(n) && n >= 1 && n <= MAX_ENTRY_ID;

/**
 * The range "Verify with OpenProject" sends: the oldest created push up to today, never more than the daemon audits (400 days
 * inclusive). `older` counts the created pushes that lie before the range and so are not checked. Null without a usable row.
 */
export function verifyRange(rows, today) {
  const days = (rows || []).map((p) => p && p.spent_on).filter((d) => typeof d === 'string' && DAY_RE.test(d)).sort();
  if (!days.length) return null;
  const earliest = addDays(today, -(VERIFY_MAX_DAYS - 1));
  let from = days[0] < earliest ? earliest : days[0];
  if (from > today) from = today; // never a reversed range
  return { from, to: today, older: days.filter((d) => d < from).length };
}

/**
 * What the user may do with a ledger row. A row this daemon is sending right now (`in_flight`) cannot be settled by hand (the
 * daemon answers 409 push_in_flight) nor rechecked (409 push_in_progress): it offers a refresh and nothing else. Anything but a
 * clear "not in flight" counts as in flight, so a doubtful row never offers a way to settle it.
 */
export function rowActions(row) {
  const none = { release: false, markCreated: false, markNotCreated: false, recheck: false, refresh: false };
  if (!row) return none;
  if (row.in_flight !== undefined && row.in_flight !== false) return { ...none, refresh: true };
  if (row.status === 'created') return { ...none, release: true };
  if (row.status === 'unknown' || row.status === 'pending') return { ...none, markCreated: true, markNotCreated: true, recheck: true };
  return none;
}

/** Body of POST /api/pushes/<id>/resolve. Each acknowledgement belongs to one action and counts only as the JSON value true. */
export function resolveBody(action, { entryId = null, acknowledgeDuplicateRisk = false, acknowledgeMismatch = false } = {}) {
  const body = { action, confirm: true };
  if (action === 'confirm') {
    body.op_time_entry_id = entryId;
    if (acknowledgeMismatch === true) body.acknowledge_mismatch = true;
  } else if (acknowledgeDuplicateRisk === true) {
    body.acknowledge_duplicate_risk = true;
  }
  return body;
}

/** `details.candidate_ids` of a 409 entry_may_exist, cleaned: plain positive integers the daemon could hold, once each, ascending. */
export function candidateIds(details) {
  const list = details && Array.isArray(details.candidate_ids) ? details.candidate_ids.slice(0, 200) : [];
  return [...new Set(list.filter(isEntryId))].sort((a, b) => a - b).slice(0, MAX_CANDIDATES);
}

/** `details.mismatch` of a 409 entry_mismatch, reduced to the words the daemon uses, once each, in its order. */
export function mismatchFields(details) {
  const list = details && Array.isArray(details.mismatch) ? details.mismatch : [];
  return MISMATCH_ORDER.filter((f) => list.includes(f));
}

export function mismatchText(fields) {
  const parts = fields.map((f) => `the ${f}`);
  if (!parts.length) return 'something';
  return parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`;
}

/** What POST /api/pushes/<id>/recheck found, in words. `settled`: the row is no longer unresolved, so the list must be reloaded. */
export function recheckNote(result) {
  const r = result && typeof result === 'object' ? result : {};
  if (r.outcome === 'created') {
    const id = r.push && r.push.op_time_entry_id;
    return { settled: true, kind: 'ok', text: `OpenProject has the entry${isEntryId(id) ? ` #${id}` : ''}: the push is now marked as created.` };
  }
  if (r.outcome === 'not_found') {
    return { settled: false, kind: 'warn', text: 'OpenProject has no entry that matches this push. If you checked in OpenProject and it was not created, use "Mark as not created".' };
  }
  if (r.outcome === 'ambiguous') {
    const n = Number.isSafeInteger(r.candidates) && r.candidates > 1 ? `${r.candidates} entries match` : 'several entries match';
    return { settled: false, kind: 'warn', text: `${n} this push, so none was picked. Find the right one in OpenProject and use "Mark as created" with its id.` };
  }
  if (typeof r.outcome === 'string' && r.outcome) {
    return { settled: true, kind: 'info', text: `This push was already settled (${['released', 'failed'].includes(r.outcome) ? r.outcome : 'its state changed'}). The list was refreshed.` };
  }
  return { settled: false, kind: 'warn', text: 'OpenProject gave no usable answer. Nothing was changed.' };
}

/** `unplanned.small_items` of a preview: entries below the smallest entry, validated, oldest first, cut when absurdly long. */
export function carriedItems(plan) {
  const raw = plan && plan.unplanned && Array.isArray(plan.unplanned.small_items) ? plan.unplanned.small_items.slice(0, 1000) : [];
  const all = raw.filter((i) => i && typeof i === 'object' && typeof i.date === 'string' && DAY_RE.test(i.date) && Number.isSafeInteger(i.wp_id) && i.wp_id > 0 && Number.isFinite(i.seconds) && i.seconds > 0)
    .map((i) => ({ date: i.date, wp_id: i.wp_id, seconds: i.seconds }))
    .sort((a, b) => a.date.localeCompare(b.date) || a.wp_id - b.wp_id);
  return { items: all.slice(0, MAX_CARRIED), seconds: all.reduce((a, i) => a + i.seconds, 0), more: Math.max(0, all.length - MAX_CARRIED) };
}

// --------------------------------------------------------------------------- view state

const S = {
  alive: false,
  settings: null,
  range: { from: '', to: '' },
  includeToday: false,
  commentDetail: 'apps',
  plan: null,
  edits: new Map(),
  confirmDays: new Set(),
  activities: new Map(),
  verdict: null,
  sending: false,
  history: [],
  missing: new Set(),
  verifiedAt: null,
  verifyError: null,
  verifying: false,
  verifyInfo: null, // what the last audit covered: { checked, older, unverified }
  notes: new Map(), // ledger row id -> what the last re-check said about that row ({ kind, text })
  rechecking: new Set(), // ledger row ids with a re-check running
  planRange: null, // the range the plan on screen was built for (the date inputs may have moved on since)
  planProposal: null, // { from, to, filled }: the push proposal the plan on screen was opened from, if any
};
let R = {};
let previewSeq = 0; // only the answer to the latest preview request may replace the plan on screen

const opBase = () => state.status && state.status.openproject && state.status.openproject.base_url;

function wpUrl(id) {
  return wpHref(opBase(), id);
}

function wpLabel(wp) {
  return wp ? `${wp.key || `#${wp.id}`} ${wp.subject || ''}`.trim() : '(unknown work package)';
}

function wpNode(wp, { withLink = true } = {}) {
  const url = wp && withLink ? wpUrl(wp.id) : null;
  const text = el('span', { class: 'break' }, el('span', { class: 'wp-key' }, wp?.key || `#${wp?.id}`), wp?.subject || '');
  return url ? el('span', null, text, ' ', link(url, el('span', null, icon('external'), el('span', { class: 'sr-only' }, ' Open in OpenProject')), { title: 'Open in OpenProject' })) : text;
}

function guidanceFor(exc) {
  if (exc.code === 'op_not_configured') return el('p', null, 'OpenProject is not configured yet. ', el('a', { href: '#/settings' }, 'Open Settings'), ' to add the URL and API key.');
  if (exc.code === 'op_auth') return el('p', null, 'OpenProject rejected the API key. ', el('a', { href: '#/settings' }, 'Check it in Settings'), '.');
  if (exc.code === 'op_unreachable') return el('p', null, 'OpenProject could not be reached. Nothing is pushed unless the daemon can verify the hours already logged, so try again in a moment.');
  return null;
}

// --------------------------------------------------------------------------- preview

async function doPreview({ keepEdits = false, banner = null, proposal = null } = {}) {
  if (S.sending) return null;
  const range = previewRange(S.range, S.includeToday, todayStr());
  const problem = validateRange(range.from, range.to, todayStr());
  clear(R.previewBox);
  if (problem) {
    R.previewBox.append(el('div', { class: 'notice notice-warn', role: 'alert' }, icon('alert'), el('p', null, problem)));
    return null;
  }
  const saved = keepEdits && S.plan ? snapshotEdits(S.plan, S.edits) : null;
  R.previewBox.append(loading('Reading OpenProject (hours already logged, scope, permissions)…'));
  R.previewBtn.disabled = true;
  const seq = ++previewSeq;
  let plan;
  try {
    plan = await post('/api/push/preview', { from: range.from, to: range.to, include_today: S.includeToday, comment_detail: S.commentDetail });
  } catch (exc) {
    if (!S.alive || seq !== previewSeq) return null;
    clear(R.previewBox);
    R.previewBox.append(el('div', { class: 'panel panel-error', role: 'alert' }, el('p', { class: 'strong' }, statusMark('error', 'Could not build the preview')), el('p', null, shortText(exc.message)), guidanceFor(exc), el('button', { type: 'button', class: 'btn', onclick: () => doPreview() }, icon('refresh'), 'Try again')));
    return null;
  } finally {
    if (R.previewBtn && seq === previewSeq) R.previewBtn.disabled = false;
  }
  if (!S.alive || seq !== previewSeq) return null; // a newer request is on its way: this answer is out of date
  S.plan = plan;
  S.planRange = { from: plan.from || range.from, to: plan.to || range.to };
  S.results = null;
  let reapplied = 0;
  if (saved) {
    const r = reapplyEdits(plan.entries || [], saved);
    S.edits = r.edits;
    reapplied = r.reapplied;
  } else {
    S.edits = new Map((plan.entries || []).map((e) => [e.id, initialEdit(e)]));
    S.confirmDays = new Set();
    // a fresh preview belongs to the proposal it was opened from, or to none; a refresh (keepEdits) keeps what it had
    S.planProposal = proposal ? { from: proposal.from, to: proposal.to, filled: applyProposalComments(plan.entries, S.edits, proposal.comments) } : null;
  }
  const dates = new Set((plan.days || []).map((d) => d.date));
  S.confirmDays = new Set([...S.confirmDays].filter((d) => dates.has(d)));
  seedActivities(plan);
  renderPlan(banner && reapplied ? `${banner} ${reapplied} of your edits were re-applied.` : banner);
  loadActivities(plan);
  return plan;
}

/**
 * The plan already carries what each entry can be pushed with (`activity_options`: a list, or null when OpenProject could not
 * tell). Take it as it is, so the Activity list is full the moment the preview appears; an older daemon sends none and the
 * lists are fetched afterwards by `loadActivities`.
 */
function seedActivities(plan) {
  for (const e of plan.entries || []) {
    if (!e.wp || !e.wp.id) continue;
    if (Array.isArray(e.activity_options)) S.activities.set(e.wp.id, e.activity_options);
    else if (e.activity_options === null) S.activities.set(e.wp.id, null);
  }
}

/** Fetch the activities of every work package of the plan that has no list yet (or `ids`: ask again, after a failure). */
async function loadActivities(plan, ids = null) {
  const wanted = ids || [...new Set((plan.entries || []).map((e) => e.wp && e.wp.id).filter(Boolean))].filter((id) => !S.activities.has(id));
  const queue = [...wanted];
  const worker = async () => {
    while (queue.length && S.alive) {
      const id = queue.shift();
      try {
        const r = await get('/api/op/activities', { wp_id: id });
        S.activities.set(id, r.activities || []);
      } catch {
        S.activities.set(id, null);
      }
      if (S.alive) refreshActivityOptions(id);
    }
  };
  await Promise.all([worker(), worker(), worker()]);
}

function refreshActivityOptions(wpId) {
  const list = S.activities.get(wpId);
  for (const ref of Object.values(R.entryRefs || {})) {
    if (ref.entry.wp.id !== wpId) continue;
    fillActivitySelect(ref, list);
  }
}

/** What the Activity list says: still loading, could not be read (retry), or nothing is enabled for the project. */
export function activityListState(list) {
  if (list === undefined) return 'loading';
  if (list === null) return 'failed';
  return list.length ? 'ready' : 'none';
}

function fillActivitySelect(ref, list) {
  const ed = S.edits.get(ref.entry.id);
  const sel = ref.actSel;
  const state = activityListState(list);
  clear(sel);
  sel.append(el('option', { value: '' }, state === 'loading' ? 'Loading…' : state === 'failed' ? 'Could not load activities' : state === 'none' ? 'No activity available' : '— choose —'));
  const seen = new Set();
  for (const a of list || []) {
    seen.add(a.id);
    sel.append(el('option', { value: String(a.id) }, a.name));
  }
  if (ed.activityId && !seen.has(ed.activityId)) sel.append(el('option', { value: String(ed.activityId) }, ref.entry.activity && ref.entry.activity.id === ed.activityId ? ref.entry.activity.name : `Activity ${ed.activityId}`));
  sel.value = ed.activityId ? String(ed.activityId) : '';
  if (ref.actNote) fillActivityNote(ref, state);
}

function fillActivityNote(ref, state) {
  const note = ref.actNote;
  clear(note);
  if (state === 'failed') {
    const wpId = ref.entry.wp.id;
    note.append(statusMark('warn', 'Could not read the activities from OpenProject. '), el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => {
      S.activities.delete(wpId);
      refreshActivityOptions(wpId);
      loadActivities(S.plan, [wpId]);
    } }, 'Try again'));
  } else if (state === 'none') {
    const project = ref.entry.wp.project && ref.entry.wp.project.name;
    note.append(statusMark('warn', `OpenProject offers no time activity for ${project ? `the project "${project}"` : 'this project'}. Enable one in its settings (Time tracking) and try again.`));
  }
}

// --------------------------------------------------------------------------- rendering the plan

function dayHasContent(day, entriesByDay) {
  return (entriesByDay.get(day.date) || []).length > 0 || day.flagged || day.ledger_fetch_failed || day.tracked_minutes > 0;
}

function renderPlan(banner) {
  const plan = S.plan;
  clear(R.previewBox);
  R.entryRefs = {};
  R.dayRefs = {};
  R.tilesBox = el('div', { class: 'tiles', 'aria-label': 'Summary' });
  R.errorsBox = el('div', { 'aria-live': 'polite' });
  R.matrixBox = el('div');
  R.daysBox = el('div');
  R.sendBar = el('div', { class: 'sticky-bar' });
  if (banner) R.previewBox.append(el('div', { class: 'notice notice-warn', role: 'status' }, icon('info'), el('p', null, banner)));
  if (S.planProposal) R.previewBox.append(el('div', { class: 'notice', role: 'status' }, icon('info'), el('p', null, proposalContextText(S.planProposal))));
  for (const note of (plan.notices || []).map(msgOf).filter(Boolean)) R.previewBox.append(el('div', { class: 'notice', role: 'status' }, icon('info'), el('p', null, shortText(note, 400))));
  const entriesByDay = new Map();
  for (const e of plan.entries || []) {
    if (!entriesByDay.has(e.date)) entriesByDay.set(e.date, []);
    entriesByDay.get(e.date).push(e);
  }
  const days = [...(plan.days || [])].sort((a, b) => a.date.localeCompare(b.date)).filter((d) => dayHasContent(d, entriesByDay));
  const carried = carriedPanel(plan);
  if (!(plan.entries || []).length) {
    R.previewBox.append(R.tilesBox, ...(carried ? [carried] : []), emptyState('Nothing to push in this range', 'Only assigned time that has not been pushed yet appears here. Weekends, today, tiny amounts and unassigned time are listed under "Not planned" above.'), R.errorsBox);
    R.daysBox.append(...days.map(buildDay));
    R.previewBox.append(R.daysBox);
    refreshDerived();
    return;
  }
  R.previewBox.append(R.tilesBox, ...(carried ? [carried] : []), R.errorsBox, el('h2', { style: { margin: '8px 0' } }, 'Hours by work package'), R.matrixBox, el('h2', { style: { margin: '20px 0 8px' } }, 'Days'), R.daysBox, R.sendBar);
  for (const d of days) R.daysBox.append(buildDay(d, entriesByDay.get(d.date) || []));
  refreshDerived();
}

function buildDay(day, entries = []) {
  const ref = { day, entries };
  R.dayRefs[day.date] = ref;
  ref.line = el('div', { class: 'day-line' });
  ref.meterBox = el('div');
  ref.flags = el('div', { class: 'day-flags' });
  ref.blockers = el('div', { 'aria-live': 'polite' });
  ref.fitBtn = el('button', { type: 'button', class: 'btn btn-small', onclick: () => fitDay(ref) }, 'Fit to cap');
  const confirmBox = el('input', { type: 'checkbox', checked: S.confirmDays.has(day.date), onchange: (e) => { if (e.target.checked) S.confirmDays.add(day.date); else S.confirmDays.delete(day.date); refreshDerived(); } });
  ref.confirmWrap = el('label', { class: 'check', hidden: !day.flagged }, confirmBox, el('span', { class: 'check-label' }, 'This is a normal working day', el('small', null, 'Required: it looks like a holiday, leave or a very short day.')));
  const unassigned = actionableUnassigned(((S.plan.unassigned || {}).by_day || {})[day.date]); // a sub-minute remainder is not worth a link (G9)
  const credit = Number(day.carry_credit_minutes);
  const warnings = [...(day.warnings || []).map(msgOf)];
  const flagText = day.flagged ? (day.flag_reason ? String(day.flag_reason) : 'Looks like a holiday, leave or a very short day') : null;
  const panel = el('section', { class: 'card day-panel', 'aria-label': fmtDay(day.date, { year: true }) },
    el('div', { class: 'day-head' },
      el('div', { class: 'day-title' }, el('h3', null, fmtDay(day.date, { year: true })),
        day.is_weekend ? badge('Weekend', 'warn') : null, day.is_today ? badge('Today', 'info') : null, day.dismissed ? badge('Dismissed', 'neutral') : null,
        flagText ? statusMark('warn', `Looks like a holiday/leave: ${flagText}`) : null),
      ref.line, ref.meterBox,
      credit > 0 ? el('p', { class: 'muted small day-credit' }, `Earlier pushes of this day were rounded up by ${fmtHours(credit)}. That credit is already taken off the entries below.`) : null,
      el('div', { class: 'day-flags' }, ref.fitBtn,
        unassigned > 0 ? el('a', { href: `#/assign?from=${day.date}&to=${day.date}` }, `Assign ${fmtDuration(unassigned)} unassigned on ${weekdayShort(day.date)}`) : null),
      ref.confirmWrap,
      day.ledger_fetch_failed ? el('div', { class: 'notice notice-error', role: 'alert' }, icon('x'), el('p', null, 'Could not read the hours already logged in OpenProject for this day, so it is blocked. The cap override does not apply.')) : null,
      warnings.map((w) => el('div', null, statusMark('warn', w))),
      ref.blockers),
    entries.map((e) => buildEntry(e, ref)));
  return panel;
}

function buildEntry(e, dayRef) {
  const ed = S.edits.get(e.id);
  const ref = { entry: e, dayRef };
  R.entryRefs[e.id] = ref;
  const label = `${e.wp?.key || `#${e.wp?.id}`} on ${fmtDay(e.date)}`;
  ref.include = el('input', { type: 'checkbox', checked: ed.include, 'aria-label': `Include ${label}`, onchange: (ev) => { ed.include = ev.target.checked; refreshDerived(); } });
  ref.minutes = el('input', { type: 'number', min: 1, max: 1440, step: 1, inputmode: 'numeric', value: ed.minutes ?? '', 'aria-label': `Minutes for ${label}`, oninput: (ev) => { ed.minutes = ev.target.value === '' ? null : Number(ev.target.value); refreshDerived(); } });
  ref.hours = el('div', { class: 'hint' });
  ref.comment = el('input', { type: 'text', maxlength: 255, value: ed.comment, 'aria-label': `Comment for ${label}`, placeholder: 'No comment', oninput: (ev) => { ed.comment = ev.target.value; ed.commentEdited = true; refreshDerived(); } });
  ref.actSel = el('select', { 'aria-label': `Activity for ${label}`, onchange: (ev) => { ed.activityId = ev.target.value ? Number(ev.target.value) : null; refreshDerived(); } });
  ref.actNote = el('div', { class: 'hint', role: 'status' });
  const known = S.activities.get(e.wp.id);
  fillActivitySelect(ref, known);
  ref.msgs = el('ul', { class: 'entry-msgs' });
  ref.overrides = {};
  const overridesBox = el('div', { class: 'overrides' });
  for (const kind of ['cap', 'scope', 'weekend']) {
    const box = el('input', { type: 'checkbox', checked: ed.overrides.has(kind), onchange: (ev) => { if (ev.target.checked) ed.overrides.add(kind); else ed.overrides.delete(kind); refreshDerived(); } });
    const wrap = el('label', { class: 'override', hidden: true }, box, `Override ${OVERRIDE_LABEL[kind]}`);
    ref.overrides[kind] = { wrap, box };
    overridesBox.append(wrap);
  }
  const ackBox = el('input', { type: 'checkbox', checked: ed.ackLanguage, onchange: (ev) => { ed.ackLanguage = ev.target.checked; refreshDerived(); } });
  ref.ack = { box: ackBox, wrap: el('label', { class: 'override', hidden: true }, ackBox, 'I confirm this comment is intended') };
  ref.row = el('div', { class: 'entry', role: 'group', 'aria-label': label },
    ref.include,
    el('div', { class: 'entry-body' },
      el('div', { class: 'entry-title' }, wpNode(e.wp),
        e.wp?.status ? el('span', { class: 'muted small' }, e.wp.status) : null,
        e.wp?.status_closed ? badge('Closed', 'warn') : null,
        e.wp && e.wp.in_scope === false ? badge('Out of scope', 'error') : null,
        e.already_on_wp_hours > 0 ? el('span', { class: 'muted small' }, `${fmtDecimalHours(e.already_on_wp_hours * 60)} already on this work package today`) : null),
      el('div', { class: 'entry-fields' },
        el('div', null, el('label', { class: 'mini' }, 'Minutes'), ref.minutes, ref.hours),
        el('div', null, el('label', { class: 'mini' }, 'Comment (English only)'), ref.comment),
        el('div', null, el('label', { class: 'mini' }, 'Activity'), ref.actSel, ref.actNote)),
      (e.sources || []).length ? el('div', { class: 'sources' }, 'From: ', (e.sources || []).flatMap((s, i) => [i ? ' · ' : null, el('span', { class: 'break' }, `${s.label} ${fmtDuration(s.seconds)}`)])) : null,
      ref.msgs, overridesBox, ref.ack.wrap));
  return ref.row;
}

// --------------------------------------------------------------------------- derived parts

function capMeter(day, info) {
  const cap = day.cap_minutes || 0;
  const logged = day.already_logged_minutes || 0; // includes the pending ledger rows (SPEC 8.4)
  const planned = info.planned;
  const avail = Math.max(0, cap - logged);
  const within = Math.min(planned, avail);
  const beyond = planned - within;
  const scale = Math.max(cap, logged + planned, 1);
  const seg = (cls, minutes) => (minutes > 0 ? el('div', { class: ['meter-seg', cls], style: { flex: `${minutes} 1 0%` } }) : null);
  const rest = Math.max(0, scale - logged - planned);
  const summary = `Daily cap ${fmtHours(cap)}. Already in OpenProject ${fmtHours(logged)}. Pushing ${fmtHours(planned)}.${beyond > 0 ? ` Over the cap by ${fmtHours(beyond)}.` : ''}`;
  const bar = el('div', { class: 'meter', role: 'img', 'aria-label': summary }, seg('meter-logged', logged), seg('', within), seg('meter-over', beyond), rest > 0 ? el('div', { style: { flex: `${rest} 1 0%` } }) : null,
    el('div', { class: 'meter-cap', style: { left: `${(cap / scale) * 100}%` }, 'aria-hidden': 'true' }));
  const legend = el('div', { class: 'meter-legend' },
    el('span', null, el('span', { class: 'swatch swatch-logged' }), `Already in OpenProject ${fmtHours(logged)}`),
    el('span', null, el('span', { class: 'swatch' }), `Pushing ${fmtHours(planned)}`),
    beyond > 0 ? el('span', { class: 'status status-error' }, el('span', { class: 'swatch swatch-over' }), `Over the cap by ${fmtHours(beyond)}`) : el('span', null, el('span', { class: 'swatch swatch-track' }), `Room left ${fmtHours(Math.max(0, cap - logged - planned))}`),
    el('span', null, `Cap ${fmtHours(cap)}`));
  return el('div', null, el('div', { class: 'meter-wrap' }, bar), legend);
}

function heatCell(minutes, max) {
  const b = heatBucket(minutes, max);
  return el('td', { class: b === null ? '' : `heat-${b}`, title: minutes ? `${fmtHours(minutes)} (${fmtDecimalHours(minutes)})` : '' }, minutes ? fmtHours(minutes) : '–');
}

function renderMatrix(ev) {
  clear(R.matrixBox);
  const plan = S.plan;
  const dates = [...new Set([...(plan.matrix?.days || []), ...(plan.entries || []).map((e) => e.date)])].sort();
  const rows = new Map();
  for (const e of plan.entries || []) {
    const ed = S.edits.get(e.id);
    if (!rows.has(e.wp.id)) rows.set(e.wp.id, { wp: e.wp, minutes: {} });
    const row = rows.get(e.wp.id);
    row.minutes[e.date] = (row.minutes[e.date] || 0) + (ed && ed.include && validMinutes(ed.minutes) ? ed.minutes : 0);
  }
  const list = [...rows.values()].sort((a, b) => Object.values(b.minutes).reduce((x, y) => x + y, 0) - Object.values(a.minutes).reduce((x, y) => x + y, 0));
  if (!list.length) return;
  const max = Math.max(1, ...list.flatMap((r) => Object.values(r.minutes)));
  const colTotals = dates.map((d) => list.reduce((a, r) => a + (r.minutes[d] || 0), 0));
  const table = el('table', { class: 'matrix' },
    el('caption', { class: 'sr-only' }, 'Hours per work package and day, read only. Edit the entries below.'),
    el('thead', null, el('tr', null, el('th', { scope: 'col', class: 'row-head' }, 'Work package'), dates.map((d) => el('th', { scope: 'col', title: fmtDay(d, { year: true }) }, `${weekdayShort(d)} ${parseDay(d).getDate()}`)), el('th', { scope: 'col', class: 'total' }, 'Total'))),
    el('tbody', null, list.map((r) => el('tr', null, el('th', { scope: 'row', class: 'row-head' }, wpLabel(r.wp)), dates.map((d) => heatCell(r.minutes[d] || 0, max)), el('td', { class: 'total' }, fmtHours(Object.values(r.minutes).reduce((a, b) => a + b, 0))))),
      el('tr', { class: 'total-row' }, el('th', { scope: 'row', class: 'row-head' }, 'Total'), colTotals.map((m) => el('td', null, m ? fmtHours(m) : '–')), el('td', { class: 'total' }, fmtHours(colTotals.reduce((a, b) => a + b, 0))))));
  R.matrixBox.append(el('div', { class: 'table-wrap', style: { padding: '8px' } }, table));
  void ev;
}

function renderTiles(ev) {
  clear(R.tilesBox);
  const plan = S.plan;
  const up = plan.unplanned || {};
  const parts = [['carried over', up.small_s], ['weekend', up.weekend_s], ['blocked', up.blocked_s], ['unticked', up.excluded_s], ['dismissed', up.dismissed_s], ['today', up.today_s]].filter(([, s]) => s > 0);
  const notPlanned = parts.reduce((a, [, s]) => a + s, 0);
  const daysWith = new Set((plan.entries || []).filter((e) => S.edits.get(e.id)?.include).map((e) => e.date)).size;
  const tile = (label, value, sub) => el('div', { class: 'tile' }, el('div', { class: 'tile-label' }, label), el('div', { class: 'tile-value' }, value), sub ? el('div', { class: 'tile-sub' }, sub) : null);
  const un = actionableUnassigned(plan.unassigned?.seconds);
  const pr = S.planRange || { from: plan.from || S.range.from, to: plan.to || S.range.to }; // the plan's own range, not the date inputs
  const rangeText = pr.from === pr.to ? fmtDay(pr.from) : `${fmtDay(pr.from)} to ${fmtDay(pr.to)}`;
  R.tilesBox.append(...[
    tile('Entries to send', String(ev.includedCount), `of ${(plan.entries || []).length} in the preview`),
    tile('Hours to send', fmtHours(ev.includedMinutes), fmtDecimalHours(ev.includedMinutes)),
    tile('Days', String(daysWith), rangeText),
    // only real unassigned time gets a tile: a remainder below a minute is a rounding leftover nobody can assign (G9)
    un > 0 ? el('div', { class: 'tile' }, el('div', { class: 'tile-label' }, 'Unassigned'), el('div', { class: 'tile-value' }, fmtDuration(un)), el('div', { class: 'tile-sub' }, el('a', { href: `#/assign?from=${pr.from}&to=${pr.to}` }, 'Assign it to include it'))) : null,
    tile('Not planned', fmtDuration(notPlanned), parts.length ? parts.map(([l, s]) => `${l} ${fmtDuration(s)}`).join(', ') : 'Everything assigned is planned')].filter(Boolean)); // never a null child: the DOM would print it
}

/** The entries below the smallest entry are not sent and not used up: list them instead of only adding them up (SPEC 9). */
function carriedPanel(plan) {
  const { items, seconds, more } = carriedItems(plan);
  if (!items.length) return null;
  const known = new Map((plan.entries || []).filter((e) => e.wp).map((e) => [e.wp.id, e.wp]));
  const min = Number(S.settings?.push?.min_entry_minutes);
  const count = items.length + more;
  return el('details', { class: 'card carried' },
    el('summary', null, `${count} carried-over item${count === 1 ? '' : 's'} below the smallest entry: ${fmtDuration(seconds)}`),
    el('p', { class: 'muted' }, `Entries below the smallest entry${min > 0 ? ` (${fmtHours(min)})` : ''} are not sent. Their time is not used up: it stays available and is offered again if more time on the same work package that day brings it up to the minimum.`),
    el('ul', { class: 'plain-list' },
      items.map((i) => el('li', null, `${fmtDay(i.date)} · `, wpNode(known.get(i.wp_id) || { id: i.wp_id }), ` · ${fmtDuration(i.seconds)}`)),
      more > 0 ? el('li', { class: 'muted' }, `…and ${more} more`) : null));
}

function renderErrors(ev) {
  clear(R.errorsBox);
  if (!ev.blockers.length) return;
  const unique = [...new Set(ev.blockers)];
  R.errorsBox.append(el('div', { class: 'notice notice-error', role: 'alert', id: 'push-problems' }, icon('x'), el('div', null,
    el('p', { class: 'strong' }, `${unique.length} thing${unique.length === 1 ? '' : 's'} to fix before sending`),
    el('ul', { style: { margin: 0, paddingLeft: '18px' } }, unique.slice(0, 8).map((b) => el('li', null, shortText(b, 220))), unique.length > 8 ? el('li', null, `…and ${unique.length - 8} more`) : null),
    S.plan.first_push === true && ev.includedCount > 1
      ? el('button', { type: 'button', class: 'btn btn-small', style: { marginTop: '8px' }, onclick: keepOnlyFirstEntry }, 'Keep only the smallest entry that is ready')
      : null)));
}

/** First push: untick everything except the one entry that is safest to send alone. */
function keepOnlyFirstEntry() {
  const id = firstPushCandidate(S.plan, S.edits);
  if (id === null) {
    toast('No single entry is ready to send yet. Fix the problems below or untick entries yourself.', { kind: 'info', timeoutMs: 8000 });
    return;
  }
  for (const e of S.plan.entries) {
    const ed = S.edits.get(e.id);
    ed.include = e.id === id;
    if (R.entryRefs[e.id]) R.entryRefs[e.id].include.checked = ed.include;
  }
  refreshDerived();
  toast('Only one entry is ticked. Send it, check it in OpenProject, then push the rest.', { kind: 'info', timeoutMs: 8000 });
}

function renderSendBar(ev) {
  clear(R.sendBar);
  const ok = ev.blockers.length === 0 && ev.includedCount > 0;
  const summary = ev.includedCount
    ? (ok ? `Ready: ${ev.includedCount} entr${ev.includedCount === 1 ? 'y' : 'ies'}, ${fmtHours(ev.includedMinutes)} to OpenProject` : `${[...new Set(ev.blockers)].length} problem(s) to fix before you can send`)
    : 'Nothing is ticked to send';
  const sendBtn = el('button', { type: 'button', class: 'btn btn-primary', disabled: !ok || S.sending, onclick: confirmAndSend }, S.sending ? 'Sending…' : 'Send to OpenProject…');
  R.sendBar.append(
    el('div', { 'aria-live': 'polite' }, el('div', { class: 'strong' }, ok ? statusMark('ok', summary) : statusMark('warn', summary)), el('div', { class: 'hint' }, 'English only: everything written to OpenProject must be in English.')),
    el('div', { class: 'row gap' }, ev.blockers.length ? el('button', { type: 'button', class: 'btn', onclick: () => document.getElementById('push-problems')?.scrollIntoView({ block: 'center' }) }, 'Show problems') : null,
      el('button', { type: 'button', class: 'btn', disabled: S.sending, onclick: () => doPreview({ keepEdits: true, banner: 'Preview refreshed.' }) }, icon('refresh'), 'Preview again'), sendBtn));
}

function refreshDerived() {
  if (!S.plan || !R.tilesBox) return;
  const ev = evaluatePlan(S.plan, S.edits, S.confirmDays, { minEntryMinutes: S.settings?.push?.min_entry_minutes });
  S.verdict = ev;
  renderTiles(ev);
  renderErrors(ev);
  renderMatrix(ev);
  for (const [date, ref] of Object.entries(R.dayRefs)) {
    const info = ev.days[date] || { planned: 0, avail: 0, over: 0, blockers: [] };
    const day = ref.day;
    clear(ref.line);
    const edited = info.planned !== (day.planned_minutes || 0);
    ref.line.append(`tracked ${fmtHours(day.tracked_minutes || 0)} → pushing ${fmtHours(info.planned)}`);
    if (edited) ref.line.append(el('span', { class: 'muted small' }, ` (was ${fmtHours(day.planned_minutes || 0)})`));
    clear(ref.meterBox);
    ref.meterBox.append(capMeter(day, info));
    ref.fitBtn.disabled = !(info.over > 0) || info.ledgerFailed;
    ref.fitBtn.hidden = !ref.entries.length;
    clear(ref.blockers);
    for (const b of info.blockers) ref.blockers.append(el('div', null, statusMark('error', b)));
    ref.confirmWrap.hidden = !day.flagged;
  }
  for (const [id, ref] of Object.entries(R.entryRefs)) {
    const info = ev.entries[id];
    const ed = S.edits.get(id);
    ref.row.classList.toggle('is-off', !ed.include);
    clear(ref.hours);
    ref.hours.append(validMinutes(ed.minutes) ? `${fmtHours(ed.minutes)} · ${fmtDecimalHours(ed.minutes)}` : 'Invalid');
    ref.actSel.setAttribute('aria-invalid', ed.include && !ed.activityId ? 'true' : 'false');
    ref.minutes.setAttribute('aria-invalid', ed.include && !validMinutes(ed.minutes) ? 'true' : 'false');
    clear(ref.msgs);
    const seen = new Set();
    for (const m of info.messages) {
      if (!m.text || seen.has(m.text)) continue;
      seen.add(m.text);
      ref.msgs.append(el('li', null, statusMark(m.kind === 'error' ? 'error' : m.kind === 'override' ? 'warn' : 'warn', shortText(m.text, 300))));
    }
    for (const kind of ['cap', 'scope', 'weekend']) {
      const o = ref.overrides[kind];
      o.wrap.hidden = !(ed.include && info.offered.has(kind));
      o.box.checked = ed.overrides.has(kind);
    }
    ref.ack.wrap.hidden = !(ed.include && info.needsAck);
    ref.ack.box.checked = ed.ackLanguage;
  }
  renderSendBar(ev);
}

function fitDay(ref) {
  const date = ref.day.date;
  const info = S.verdict.days[date];
  const items = [];
  let overridden = 0;
  for (const e of ref.entries) {
    const ed = S.edits.get(e.id);
    if (!ed.include || !validMinutes(ed.minutes)) continue;
    if (ed.overrides.has('cap')) overridden += ed.minutes;
    else items.push({ id: e.id, minutes: ed.minutes });
  }
  const quantum = Number(S.plan.settings?.round_minutes) || 15;
  const result = fitToCap(items, info.avail - overridden, quantum);
  for (const e of ref.entries) {
    if (!(e.id in result)) continue;
    const ed = S.edits.get(e.id);
    const m = result[e.id];
    const eref = R.entryRefs[e.id];
    if (m <= 0) {
      ed.include = false;
      eref.include.checked = false;
    } else {
      ed.minutes = m;
      eref.minutes.value = String(m);
    }
  }
  refreshDerived();
  toast(`Reduced ${fmtDay(date)} to fit the daily cap. Review the minutes before sending.`, { kind: 'info' });
}

// --------------------------------------------------------------------------- sending

function summaryContent(plan, ev) {
  const perDay = new Map();
  const overrides = [];
  const acks = [];
  for (const e of plan.entries) {
    const ed = S.edits.get(e.id);
    if (!ed.include) continue;
    const d = perDay.get(e.date) || { n: 0, m: 0 };
    d.n += 1;
    d.m += ed.minutes;
    perDay.set(e.date, d);
    for (const o of ed.overrides) overrides.push([wpNode(e.wp, { withLink: false }), ` on ${fmtDay(e.date)}: ${OVERRIDE_LABEL[o] || o} override`]);
    if (ed.ackLanguage) acks.push([wpNode(e.wp, { withLink: false }), ` on ${fmtDay(e.date)}`]);
  }
  const flaggedDays = new Set((plan.days || []).filter((d) => d.flagged).map((d) => d.date));
  const confirmed = [...S.confirmDays].filter((d) => perDay.has(d) && flaggedDays.has(d)).sort();
  const base = state.status && state.status.openproject && state.status.openproject.base_url;
  return el('div', { class: 'stack' },
    el('p', null, `This creates ${ev.includedCount} real time entr${ev.includedCount === 1 ? 'y' : 'ies'} in OpenProject${base ? ` (${new URL(base).host})` : ''}, ${fmtHours(ev.includedMinutes)} in total. Comments are written in English. It cannot be undone from here; you would have to delete the entries in OpenProject.`),
    el('div', { class: 'table-wrap' }, el('table', { class: 'table' }, el('thead', null, el('tr', null, el('th', null, 'Day'), el('th', { class: 'num' }, 'Entries'), el('th', { class: 'num' }, 'Time'))),
      el('tbody', null, [...perDay.entries()].sort().map(([d, v]) => el('tr', null, el('td', null, fmtDay(d, { year: true })), el('td', { class: 'num' }, String(v.n)), el('td', { class: 'num' }, fmtHours(v.m))))))),
    overrides.length ? el('div', { class: 'notice notice-error' }, icon('alert'), el('div', null, el('p', { class: 'strong' }, 'Overrides you ticked'), el('ul', { style: { margin: 0, paddingLeft: '18px' } }, overrides.map((o) => el('li', null, o))))) : null,
    confirmed.length ? el('p', { class: 'muted' }, `Confirmed as normal working days: ${confirmed.map((d) => fmtDay(d)).join(', ')}.`) : null,
    acks.length ? el('p', { class: 'muted' }, 'Comments you confirmed as intended: ', acks.flatMap((a, i) => [i ? '; ' : null, a]), '.') : null);
}

async function confirmAndSend() {
  const ev = S.verdict;
  if (S.sending || !ev || ev.blockers.length || !ev.includedCount) return;
  const hasOverrides = S.plan.entries.some((e) => S.edits.get(e.id).include && S.edits.get(e.id).overrides.size);
  const ok = await confirmDialog({ title: 'Send to OpenProject?', body: summaryContent(S.plan, ev), confirmLabel: `Send ${ev.includedCount} entr${ev.includedCount === 1 ? 'y' : 'ies'} (${fmtHours(ev.includedMinutes)})`, danger: hasOverrides });
  if (!ok) return;
  await execute();
}

async function execute() {
  const plan = S.plan;
  S.sending = true;
  refreshDerived();
  try {
    const r = await post('/api/push/execute', buildExecuteBody(plan, S.edits, S.confirmDays));
    S.sending = false;
    S.lastPlan = plan;
    S.plan = null;
    announceChange();
    renderResults(r, plan);
    loadHistory();
  } catch (exc) {
    S.sending = false;
    if (!S.alive) return;
    if (exc instanceof ApiError && exc.status === 409 && (exc.code === 'plan_expired' || exc.code === 'plan_stale')) {
      const reasons = exc.code === 'plan_stale' && exc.details && Array.isArray(exc.details.stale_reasons) ? ` Reason: ${exc.details.stale_reasons.map(msgOf).join('; ')}.` : '';
      const lead = exc.code === 'plan_expired' ? 'The preview expired, so it was rebuilt.' : 'The data changed since the preview, so it was rebuilt.';
      const plan2 = await doPreview({ keepEdits: true, banner: `${lead}${reasons} Nothing was sent. Review it and press Send again.` });
      if (plan2) toast('Nothing was sent. The preview was refreshed with your edits.', { kind: 'info', timeoutMs: 8000 });
      return;
    }
    if (exc instanceof ApiError && exc.code === 'plan_in_progress') {
      toast('Another push is still running. Wait for it to finish, then check the history below.', { kind: 'info' });
    } else if (exc instanceof ApiError && exc.code === 'plan_consumed') {
      S.plan = null;
      clear(R.previewBox);
      toast('This preview was already sent. Check the history below before sending anything again.', { kind: 'info', timeoutMs: 12000 });
    } else if (exc instanceof ApiError && (exc.code === 'validation_failed' || exc.code === 'first_push_single_entry' || exc.code === 'override_not_allowed')) {
      showServerProblems(exc);
    } else {
      toast(`Nothing was confirmed as sent: ${exc.message}`, { kind: 'error', timeoutMs: 12000 });
    }
    refreshDerived();
    loadHistory();
  }
}

/** The daemon refused before sending anything: list what it found so the user can fix it in the preview. */
function showServerProblems(exc) {
  const list = exc.details && Array.isArray(exc.details.errors) ? exc.details.errors.map(msgOf).filter(Boolean) : [];
  const items = [...new Set(list)].slice(0, 12);
  openDialog(el('div', { class: 'stack' },
    el('p', { class: 'strong' }, statusMark('error', 'Nothing was sent')),
    el('p', null, shortText(exc.message, 300)),
    items.length ? el('ul', { class: 'plain-list' }, items.map((t) => el('li', null, shortText(t, 300)))) : null,
    el('p', { class: 'muted' }, 'Fix these in the preview and press Send again. If the preview is out of date, use Preview again.')), { title: 'The daemon refused this push' });
  refreshDerived();
}

const RESULT_TEXT = { created: ['ok', 'Created'], failed: ['error', 'Failed'], unknown: ['warn', 'Outcome unknown'], skipped: ['info', 'Skipped'] };

function renderResults(r, plan) {
  clear(R.previewBox);
  const byId = new Map((plan.entries || []).map((e) => [e.id, e]));
  const results = r.results || [];
  const created = r.created ?? results.filter((x) => x.status === 'created').length;
  const failed = r.failed ?? results.filter((x) => x.status === 'failed').length;
  const unknown = r.unknown ?? results.filter((x) => x.status === 'unknown').length;
  const { shown, skipped } = splitResults(results);
  const rows = shown.map((x) => {
    const e = byId.get(x.id);
    const [kind, text] = RESULT_TEXT[x.status] || ['info', x.status];
    const url = e && x.op_time_entry_id ? wpUrl(e.wp.id) : null;
    return el('div', { class: 'result-row' },
      statusMark(kind, text),
      el('div', null, el('div', null, e ? wpNode(e.wp, { withLink: false }) : x.id, e ? el('span', { class: 'muted' }, ` · ${fmtDay(e.date)} · ${fmtHours(x.minutes ?? e.minutes)}`) : null),
        x.error ? el('div', { class: 'status-error small break' }, shortText(x.error, 300)) : null),
      el('div', { class: 'muted small' }, x.op_time_entry_id ? (url ? link(url, `entry #${x.op_time_entry_id}`) : `entry #${x.op_time_entry_id}`) : ''));
  });
  const bad = failed > 0 || unknown > 0;
  R.previewBox.append(el('section', { class: ['card', bad ? 'panel-warn' : 'panel-ok'], 'aria-label': 'Result', role: 'status' },
    el('div', { class: 'card-head' }, el('h2', null, bad ? 'Sent, with problems' : 'Sent to OpenProject'), el('span', { class: 'strong' }, `${created} created, ${failed} failed, ${unknown} unknown`)),
    unknown > 0 ? el('div', { class: 'notice notice-warn' }, icon('alert'), el('p', null, 'Outcome unknown means OpenProject did not confirm. Check the entry in OpenProject before doing anything else, and never push the same time again. In the history below, "Re-check" asks OpenProject for you; use "Mark as created" or "Mark as not created" once you know.')) : null,
    failed > 0 ? el('p', { class: 'muted' }, 'Failed entries were not created and their time is available again.') : null,
    rows,
    skipped > 0 ? el('p', { class: 'muted', style: { marginBottom: 0 } }, `${skipped} unticked entr${skipped === 1 ? 'y was' : 'ies were'} left alone and stay available for a later push.`) : null,
    el('div', { class: 'row gap', style: { marginTop: '12px' } }, el('button', { type: 'button', class: 'btn', onclick: () => { S.plan = null; clear(R.previewBox); } }, 'Dismiss'), el('button', { type: 'button', class: 'btn btn-primary', onclick: () => doPreview() }, 'Preview again'))));
  R.previewBox.scrollIntoView({ block: 'start' });
}

// --------------------------------------------------------------------------- history, verify, resolve

const STATUS_BADGE = { created: ['ok', 'Created'], pending: ['warn', 'Pending'], unknown: ['warn', 'Outcome unknown'], failed: ['error', 'Failed'], released: ['neutral', 'Released'] };

async function loadHistory() {
  if (!R.historyBox) return;
  try {
    const r = await get('/api/pushes', { limit: 100 });
    if (!S.alive) return;
    S.history = r.pushes || [];
    for (const id of [...S.notes.keys()]) { // an answer about a row that is no longer unresolved is out of date
      const row = S.history.find((p) => p.id === id);
      if (!row || (row.status !== 'unknown' && row.status !== 'pending')) S.notes.delete(id);
    }
    renderHistory();
    verify();
  } catch (exc) {
    if (!S.alive || !R.historyBox) return;
    clear(R.historyBox);
    R.historyBox.append(errorPanel(exc, loadHistory));
  }
}

async function verify() {
  if (S.verifying) return;
  const created = S.history.filter((p) => p.status === 'created');
  const range = verifyRange(created, todayStr());
  if (!range) {
    S.missing = new Set();
    S.verifiedAt = null;
    S.verifyInfo = null;
    renderHistory();
    return;
  }
  S.verifying = true;
  S.verifyError = null;
  renderHistory();
  try {
    const r = await post('/api/pushes/verify', { from: range.from, to: range.to });
    if (!S.alive) return;
    S.missing = normalizeVerify(r);
    S.verifiedAt = Date.now() / 1000;
    const inRange = created.filter((p) => typeof p.spent_on === 'string' && p.spent_on >= range.from).length;
    const unverified = Array.isArray(r && r.unverified) ? new Set(r.unverified).size : 0; // rows the daemon could not look up are not "verified"
    S.verifyInfo = { checked: Math.max(0, inRange - unverified), older: range.older, unverified };
  } catch (exc) {
    S.verifyError = exc.message;
  } finally {
    S.verifying = false;
    if (S.alive) renderHistory();
  }
}

/** The part of the verify line about what the audit did not cover, so "all exist" is never read as more than it says. */
function verifyCaveat(info) {
  if (!info) return '';
  return `${info.older ? ` ${info.older} older than ${VERIFY_MAX_DAYS} days ${info.older === 1 ? 'was' : 'were'} not checked.` : ''}${info.unverified ? ` ${info.unverified} could not be checked.` : ''}`;
}

function releaseBody(row) {
  if (row.status === 'created') {
    return el('div', { class: 'stack-tight' },
      el('p', null, 'This makes the time available for pushing again. It does not delete anything in OpenProject.'),
      el('p', { class: 'status-error strong' }, 'If the time entry still exists in OpenProject, pushing the same time again creates a duplicate.'),
      el('p', { class: 'muted' }, 'The daemon first checks with OpenProject that the entry is really gone, and refuses otherwise.'));
  }
  return el('div', { class: 'stack-tight' },
    el('p', null, 'Use this only after you checked in OpenProject that this entry was NOT created.'),
    el('p', { class: 'muted' }, 'The time becomes available for pushing again. Nothing is deleted in OpenProject.'));
}

const resolveUrl = (row) => `/api/pushes/${encodeURIComponent(row.id)}/resolve`;

function entryUrl(id) {
  return openProjectUrl(opBase(), `time_entries/${encodeURIComponent(id)}`);
}

/**
 * A settle that the daemon refused for a reason that is not a decision for the user. The row is being sent right now
 * (409 push_in_flight), or it is no longer what the list showed: either way the list is reloaded.
 * @returns {'refresh'|'error'}
 */
function settleFailure(exc) {
  if (exc instanceof ApiError && exc.code === 'push_in_flight') {
    toast('This entry is being sent to OpenProject right now. Wait for the result, then check it again.', { kind: 'info', timeoutMs: 12000 });
    loadHistory(); // the row now shows as being sent and offers no way to settle it
    return 'refresh';
  }
  toast(exc.message, { kind: 'error', timeoutMs: 12000 });
  if (exc instanceof ApiError && (exc.code === 'invalid_state' || exc.code === 'not_found')) {
    loadHistory();
    return 'refresh';
  }
  return 'error';
}

/**
 * Free the time of a row. `acknowledgeDuplicateRisk` is the second confirmation that lifts 409 entry_may_exist.
 * @returns {Promise<{status: 'done'|'lookalike'|'refresh'|'error', ids?: number[]}>}
 */
async function sendRelease(row, acknowledgeDuplicateRisk = false) {
  try {
    await post(resolveUrl(row), resolveBody('release', { acknowledgeDuplicateRisk }));
  } catch (exc) {
    if (exc instanceof ApiError && exc.status === 409 && exc.code === 'entry_may_exist' && !acknowledgeDuplicateRisk) return { status: 'lookalike', ids: candidateIds(exc.details) };
    return { status: settleFailure(exc) };
  }
  toast(acknowledgeDuplicateRisk ? 'Time released although OpenProject holds a look-alike entry. It can be pushed again; the risk is noted on the row.' : 'Time released. It can be pushed again.', { kind: 'success' });
  announceChange();
  loadHistory();
  return { status: 'done' };
}

/**
 * Mark a row as created with an OpenProject entry. `acknowledgeMismatch` is the second confirmation that lifts 409 entry_mismatch.
 * @returns {Promise<{status: 'done'|'mismatch'|'refresh'|'error', fields?: string[]}>}
 */
async function sendMarkCreated(row, entryId, acknowledgeMismatch = false) {
  try {
    await post(resolveUrl(row), resolveBody('confirm', { entryId, acknowledgeMismatch }));
  } catch (exc) {
    if (exc instanceof ApiError && exc.status === 409 && exc.code === 'entry_mismatch' && !acknowledgeMismatch) return { status: 'mismatch', fields: mismatchFields(exc.details) };
    return { status: settleFailure(exc) };
  }
  toast(acknowledgeMismatch ? 'Marked as created although the OpenProject entry differs. The difference is noted on the row.' : 'Marked as created.', { kind: 'success' });
  loadHistory();
  return { status: 'done' };
}

async function releaseRow(row) {
  const ok = await confirmDialog({ title: row.status === 'created' ? 'Release this time?' : 'Mark as not created?', body: releaseBody(row), confirmLabel: row.status === 'created' ? 'Release this time' : 'Mark as not created', danger: true });
  if (!ok) return;
  const r = await sendRelease(row);
  if (r.status === 'lookalike') lookalikeDialog(row, r.ids);
}

/** OpenProject seems to hold this push's entry (409 entry_may_exist): link it, look again, or release knowingly. */
function lookalikeDialog(row, ids) {
  const many = ids.length > 1;
  const act = (fn) => () => { handle.close(); fn(); };
  const cancelBtn = el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel');
  const root = el('div', { class: 'stack' },
    el('p', { class: 'strong' }, statusMark('warn', `OpenProject already has ${many ? 'entries' : 'an entry'} that ${many ? 'look' : 'looks'} like this one.`)),
    el('p', null, 'Same day, work package and minutes as this push. If one of them is the entry this push created, mark the push as created with that id.'),
    ids.length ? el('ul', { class: 'plain-list stack-tight' }, ids.map((id) => el('li', { class: 'row gap' },
      entryUrl(id) ? link(entryUrl(id), `entry #${id}`) : el('span', null, `entry #${id}`),
      el('button', { type: 'button', class: 'btn btn-small', onclick: act(async () => { const r = await sendMarkCreated(row, id); if (r.status === 'mismatch') mismatchDialog(row, id, r.fields); }) }, `Mark as created with entry #${id}`)))) : null,
    el('p', { class: 'status-error' }, 'Releasing the time offers it for pushing again, and pushing it again creates a duplicate if one of these is yours.'),
    el('div', { class: 'dlg-actions' }, cancelBtn,
      el('button', { type: 'button', class: 'btn', onclick: act(() => recheckRow(row)) }, 'Re-check with OpenProject'),
      el('button', { type: 'button', class: 'btn btn-danger', onclick: act(() => sendRelease(row, true)) }, 'Release anyway')));
  const handle = openDialog(root, { title: 'This entry may already exist' });
  cancelBtn.focus(); // the risky choice is never the default
}

/** The entry the user named does not look like this push (409 entry_mismatch): say what differs, then another id or knowingly anyway. */
function mismatchDialog(row, entryId, fields) {
  const what = mismatchText(fields);
  const sentence = `${what.charAt(0).toUpperCase()}${what.slice(1)}`;
  const act = (fn) => () => { handle.close(); fn(); };
  const cancelBtn = el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel');
  const root = el('div', { class: 'stack' },
    el('p', { class: 'strong' }, statusMark('warn', `OpenProject entry #${entryId} does not look like this push.`)),
    el('p', null, `${sentence} ${fields.length > 1 ? 'differ' : 'differs'} from what was sent.`),
    el('p', { class: 'muted' }, 'Check the entry id first. Mark it as created anyway only if you are sure it is the entry this push created; the difference is kept as a note on the row.'),
    el('div', { class: 'dlg-actions' }, cancelBtn,
      el('button', { type: 'button', class: 'btn', onclick: act(() => confirmRow(row)) }, 'Enter another id'),
      el('button', { type: 'button', class: 'btn btn-danger', onclick: act(() => sendMarkCreated(row, entryId, true)) }, 'Mark as created anyway')));
  const handle = openDialog(root, { title: 'The entry does not match' });
  cancelBtn.focus();
}

function confirmRow(row) {
  const idIn = el('input', { type: 'text', inputmode: 'numeric', placeholder: 'e.g. 9876', 'aria-label': 'OpenProject time entry id', required: true });
  const markBtn = el('button', { type: 'button', class: 'btn btn-primary', onclick: async () => {
    const v = idIn.value.trim();
    if (!/^\d+$/.test(v) || !isEntryId(Number(v))) return toast('Enter the time entry id from OpenProject (a positive number).', { kind: 'error' });
    markBtn.disabled = true;
    const r = await sendMarkCreated(row, Number(v));
    if (r.status === 'error') { // the id may just be wrong: keep the form so it can be corrected
      markBtn.disabled = false;
      return;
    }
    handle.close();
    if (r.status === 'mismatch') mismatchDialog(row, Number(v), r.fields);
  } }, 'Mark as created');
  const root = el('div', { class: 'stack' },
    el('p', null, 'Confirm that OpenProject really has this time entry. You can find its id in the entry’s URL.'),
    field('OpenProject time entry id', idIn, { hint: 'Required: it lets Kiply check that the entry exists, now and later.' }),
    el('div', { class: 'dlg-actions' }, el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel'), markBtn));
  const handle = openDialog(root, { title: 'Mark as created' });
  idIn.focus();
}

/** Ask OpenProject once (read only) whether the entry of an unresolved row exists. The answer stays next to the row. */
async function recheckRow(row) {
  if (S.rechecking.has(row.id)) return;
  S.rechecking.add(row.id);
  S.notes.delete(row.id);
  renderHistory();
  let reload = false;
  try {
    const r = await post(`/api/pushes/${encodeURIComponent(row.id)}/recheck`, {});
    if (!S.alive) return;
    const note = recheckNote(r);
    if (note.settled) {
      reload = true;
      toast(note.text, { kind: note.kind === 'ok' ? 'success' : 'info', timeoutMs: 8000 });
    } else {
      S.notes.set(row.id, note);
    }
  } catch (exc) {
    if (!S.alive) return;
    if (exc instanceof ApiError && (exc.code === 'invalid_state' || exc.code === 'not_found')) {
      reload = true; // someone settled it, or it is gone: the list is out of date
      toast(exc.message, { kind: 'info', timeoutMs: 8000 });
    } else {
      S.notes.set(row.id, { kind: 'warn', text: shortText(exc.message, 300) }); // too early (push_in_progress), OpenProject down, not configured...
    }
  } finally {
    S.rechecking.delete(row.id);
  }
  if (reload) loadHistory();
  else renderHistory();
}

function renderHistory() {
  if (!R.historyBox) return;
  clear(R.historyBox);
  const rows = S.history;
  const created = rows.filter((p) => p.status === 'created').length;
  const caveat = verifyCaveat(S.verifyInfo);
  const exist = S.verifyInfo ? S.verifyInfo.checked : created;
  const verifyLine = el('div', { class: 'row gap', 'aria-live': 'polite' },
    S.verifying ? loading('Verifying with OpenProject…') : S.verifiedAt
      ? el('span', { class: S.missing.size ? 'status status-error' : 'muted' }, S.missing.size ? [statusMark('error', `${S.missing.size} entr${S.missing.size === 1 ? 'y is' : 'ies are'} missing in OpenProject`), caveat]
        : exist ? `Verified with OpenProject at ${fmtClockSeconds(S.verifiedAt)}: all ${exist} created ${exist === 1 ? 'entry exists' : 'entries exist'}.${caveat}`
          : `Verified with OpenProject at ${fmtClockSeconds(S.verifiedAt)}: no created entry could be confirmed.${caveat}`)
      : S.verifyError ? statusMark('warn', `Could not verify: ${shortText(S.verifyError, 160)}`) : el('span', { class: 'muted' }, created ? '' : 'Nothing to verify yet.'),
    el('button', { type: 'button', class: 'btn btn-small', disabled: S.verifying || !created, onclick: () => verify() }, icon('refresh'), 'Verify with OpenProject'));
  R.historyBox.append(el('div', { class: 'card-head' }, el('div', null, el('h2', null, 'History'), el('p', { class: 'muted', style: { margin: '2px 0 0' } }, 'Every time entry this app sent or tried to send.')), verifyLine));
  if (!rows.length) {
    R.historyBox.append(emptyState('Nothing sent yet', 'Entries appear here after your first push.'));
    return;
  }
  const trs = rows.map((p) => {
    const [kind, text] = STATUS_BADGE[p.status] || ['neutral', p.status];
    const missing = S.missing.has(Number(p.id));
    const wp = { id: p.wp_id, key: p.wp_key, subject: p.wp_subject };
    const url = safeHttpUrl(p.wp_link || p.wp_url || '') || wpUrl(p.wp_id);
    const entryHref = safeHttpUrl(p.entry_link || '');
    const minutes = Number.isFinite(p.minutes) ? p.minutes : Math.round((p.hours || 0) * 60);
    const can = rowActions(p);
    const note = S.notes.get(p.id);
    const actions = [];
    if (can.release) actions.push(el('button', { type: 'button', class: 'btn btn-small', onclick: () => releaseRow(p) }, 'Release this time'));
    if (can.recheck) actions.push(el('button', { type: 'button', class: 'btn btn-small', disabled: S.rechecking.has(p.id), title: 'Ask OpenProject once whether this entry exists. Nothing is changed unless exactly one entry matches.', onclick: () => recheckRow(p) }, S.rechecking.has(p.id) ? 'Checking…' : 'Re-check'), ' ');
    if (can.markCreated) actions.push(el('button', { type: 'button', class: 'btn btn-small', onclick: () => confirmRow(p) }, 'Mark as created'), ' ');
    if (can.markNotCreated) actions.push(el('button', { type: 'button', class: 'btn btn-small', onclick: () => releaseRow(p) }, 'Mark as not created'));
    if (can.refresh) actions.push(el('button', { type: 'button', class: 'btn btn-small', onclick: () => loadHistory() }, icon('refresh'), 'Refresh'));
    return el('tr', { class: 'history-row' },
      el('td', { 'data-label': 'Day', class: 'nowrap' }, fmtDay(p.spent_on, { year: true })),
      el('td', { 'data-label': 'Work package' }, el('span', { class: 'break' }, el('span', { class: 'wp-key' }, wp.key || `#${wp.id}`), wp.subject || ''), url ? [' ', link(url, el('span', null, icon('external'), el('span', { class: 'sr-only' }, ' Open work package in OpenProject')), { title: 'Open in OpenProject' })] : null,
        p.comment ? el('div', { class: 'muted small break' }, shortText(p.comment, 160)) : null),
      el('td', { 'data-label': 'Time', class: 'num nowrap' }, fmtHours(minutes)),
      el('td', { 'data-label': 'Status' }, badge(text, kind), can.refresh ? [' ', badge('Being sent now', 'info')] : null, missing ? [' ', badge('Missing in OpenProject', 'error')] : null,
        can.refresh ? el('div', { class: 'muted small' }, 'The daemon is sending this entry right now. It cannot be settled by hand until the result is recorded.') : null,
        p.op_time_entry_id ? el('div', { class: 'muted small' }, entryHref ? link(entryHref, `entry #${p.op_time_entry_id}`) : `entry #${p.op_time_entry_id}`) : null,
        p.error ? el('div', { class: 'status-error small break' }, shortText(p.error, 300)) : null,
        note ? el('div', { class: note.kind === 'ok' ? 'small' : 'status-warn small' }, shortText(note.text, 300)) : null,
        missing ? el('div', { class: 'small' }, 'This entry was not found in OpenProject. If it was deleted on purpose, release the time so it can be pushed again.') : null),
      el('td', { 'data-label': 'Sent', class: 'small muted nowrap' }, fmtDateTime(p.created_at)),
      el('td', { class: 'actions' }, actions));
  });
  R.historyBox.append(el('div', { class: 'table-wrap' }, el('table', { class: 'table table-stack' },
    el('thead', null, el('tr', null, ['Day', 'Work package', 'Time', 'Status', 'Sent', ''].map((h) => el('th', { scope: 'col' }, h)))), el('tbody', null, trs))));
}

// --------------------------------------------------------------------------- the view

function buildControls(daysFound) {
  const today = todayStr();
  const fromIn = el('input', { type: 'date', value: S.range.from, max: today, onchange: (e) => { S.range.from = e.target.value; } });
  const toIn = el('input', { type: 'date', value: S.range.to, max: today, onchange: (e) => {
    S.range.to = e.target.value;
    if (S.includeToday && S.range.to !== today) { // the range no longer reaches today
      S.includeToday = false;
      todayBox.checked = false;
    }
  } });
  const todayBox = el('input', { type: 'checkbox', checked: S.includeToday, onchange: (e) => {
    S.includeToday = e.target.checked;
    S.range.to = toAfterTodayToggle(S.range.to, S.includeToday, today);
    toIn.value = S.range.to;
  } });
  const style = el('select', { 'aria-label': 'Comment style', onchange: (e) => {
    S.commentDetail = e.target.value;
    if (S.plan) doPreview({ keepEdits: true, banner: 'Comment style changed. Generated comments were rebuilt; comments you edited were kept.' });
  } }, [['none', 'No comment'], ['apps', 'Apps used (VS Code, Chrome)'], ['contexts', 'Contexts (VS Code: atlas; Chrome: github.com)']].map(([v, t]) => el('option', { value: v, selected: v === S.commentDetail }, t)));
  R.previewBtn = el('button', { type: 'button', class: 'btn btn-primary', onclick: () => doPreview() }, 'Preview hours');
  Object.assign(R, { fromIn, toIn, todayBox });
  const hint = daysFound === null
    ? 'Could not read your days; the range defaults to yesterday.'
    : daysFound ? `The range starts at your oldest day with time to push (${daysFound} day${daysFound === 1 ? '' : 's'} found, at most ${MAX_RANGE_DAYS} days back) and ends yesterday.` : `There is no assigned, unpushed time in the last ${MAX_RANGE_DAYS} days. Assign time first, then come back.`;
  return el('section', { class: 'card', 'aria-label': 'What to push' },
    el('div', { class: 'push-controls' }, field('From', fromIn), field('To', toIn), field('Comment style', style),
      el('div', { class: 'field' }, el('label', { class: 'check' }, todayBox, el('span', { class: 'check-label' }, 'Include today', el('small', null, 'Today is still running'))), el('div', null, R.previewBtn))),
    el('p', { class: 'hint' }, hint));
}

/** Claude suggested a range (Push proposals): fill the dates in, show the preview and fill in the comments it carries. Nothing is sent. */
function usePushProposal(p) {
  if (!S.alive || !R.fromIn) return;
  S.range = { from: p.from, to: p.to };
  S.includeToday = false;
  R.fromIn.value = p.from;
  R.toIn.value = p.to;
  R.todayBox.checked = false;
  doPreview({ proposal: p });
}

export default {
  id: 'push',
  title: 'Push',
  async render(container) {
    Object.assign(S, { alive: true, plan: null, edits: new Map(), activities: new Map(), confirmDays: new Set(), verdict: null, sending: false, history: [], missing: new Set(), verifiedAt: null, verifyError: null, verifying: false, verifyInfo: null, notes: new Map(), rechecking: new Set(), includeToday: false, commentDetail: 'apps', planProposal: null });
    R = {};
    const today = todayStr();
    R.previewBox = el('div', { 'aria-live': 'polite' });
    R.historyBox = el('section', { class: 'card', 'aria-label': 'History' }, loading('Loading history…'));
    R.claude = createPushBanner({ onUse: usePushProposal });
    const [settings, days] = await Promise.all([
      get('/api/settings').then((r) => r.settings || r).catch(() => null),
      get('/api/days', { from: addDays(today, -MAX_RANGE_DAYS), to: addDays(today, -1) }).then((r) => r.days || []).catch(() => null),
    ]);
    if (!S.alive) return;
    S.settings = settings;
    if (settings && settings.push) {
      S.includeToday = settings.push.include_today === true;
      S.commentDetail = settings.push.comment_detail || 'apps';
    }
    const range = defaultRange(days || [], today);
    S.range = { from: range.from, to: S.includeToday ? today : range.to };
    container.append(
      el('div', { class: 'view-head' }, el('div', null, el('h1', null, 'Push to OpenProject'), el('p', { class: 'view-sub' }, 'Preview first, adjust, then send. Nothing is written until you confirm.'))),
      el('div', { class: 'notice' }, icon('info'), el('p', null, el('strong', null, 'English only. '), 'Every comment written to OpenProject must be in English, and the daily cap protects you from over-logging. Generated comments contain only app names, VS Code project names and domains, never window titles, chat or meeting names.')),
      R.claude.node,
      buildControls(days === null ? null : range.found),
      el('div', { style: { marginTop: '16px' } }, R.previewBox),
      el('div', { style: { marginTop: '24px' } }, R.historyBox));
    loadHistory();
    R.claude.load();
  },
  destroy() {
    S.alive = false;
    S.plan = null;
    R = {};
  },
};
