// Timeline view: the day at a glance and the place where time becomes assigned.
//
// What it shows (SPEC 9 / 5.4): a week strip with assigned / unassigned / pushed status per day, the day as
// lanes (screen coloured by app, a thin assignment lane, meetings, a hatched "no data" lane, commit
// evidence), summary tiles, how the day splits, by-work-package and by-app bars, the Open windows panel, and
// the same two lists added up over the viewed week (tables: per day, pushed and not pushed).
// Drag a range (or click a block, or use the keyboard) and assign it; over idle / no-data it offers a block.
// "Never record this" on a site or app writes tracking.ignore_domains / ignore_apps and offers to scrub what is stored.
//
// Division of labour: the shared assign dialog (webui-a) owns the work-package picker, the context
// checklist (>= 15 % pre-ticked), persistence options and the Undo toast. This view only has to hand it
// the exact ranges and the contexts found inside them, so everything here is selection and presentation.
// The shell owns the global keys (arrows, t, a): it calls `assignSelection()` on the view object.

import { del, downloadFile, get, post, put } from '../api.js';
import {
  addDays, announceChange, badge, clear, confirmDialog, el, emptyState, errorPanel, fmtClock, fmtClockSeconds, fmtDay, fmtDuration, icon, isWeekend,
  branchLinkOf, loading, lockedBlockText, navigate, openAssignDialog, openBlockDialog, openBranchLinkDialog, parseDay, state, toast, todayStr, weekdayShort,
  forgetWeekStart, weekStartOf, weekStartsMonday,
} from '../ui.js';
import {
  APP_SLOTS, ASSIGN_STATES, MIN_ZOOM_SPAN_S, agentPlace, appColor, appName, assignState, barList, buildRuns, chartCard, computeAxis, createTimelineChart, dataTable, describeAssignment,
  installChartStyles, installStyles, isOwnUi, isZoomed, keepFocus, legend, panWindow, runText, segmentedBar, sliceAppKey, statTile, windowAround, wpHref, zoomWindow,
} from '../charts.js';
import { createRangePanel } from '../range_activities.js';
import { ShotImages, shotsIn, thumbStrip } from '../screenshots.js';
import { mountOpenWindows } from './open_windows.js';

/** Injection point for tests: every collaborator the view calls goes through here. */
export const deps = { get, post, put, del, downloadFile, openAssignDialog, openBlockDialog, openBranchLinkDialog, confirmDialog, toast, navigate, announceChange };

const SHARE_TICKED = 0.15; // contexts holding at least this share of a selection are pre-ticked
const POLL_MS = 15_000;
const RANGE_DEBOUNCE_MS = 150; // a selection that is still being extended (Shift + arrows) asks for its activities once
const MIN_ACTIVE_FOR_CHROME_BANNER_S = 60;

// ---------------------------------------------------------------------------------------------------
// Pure logic (unit tested in tests/js/view-timeline.test.mjs)
// ---------------------------------------------------------------------------------------------------

/** First day of the week containing `day` (Monday, or Sunday when ui.week_starts_monday is false): ui.js. */
export { weekStartOf };

export function weekDaysOf(day, mondayStart = true) {
  const start = weekStartOf(day, mondayStart);
  return Array.from({ length: 7 }, (_, i) => addDays(start, i));
}

/**
 * Which status dots a day of the week strip shows. A dot needs at least a minute of time so rounding noise does
 * not light it: assigned = assigned and not yet pushed, unassigned, pushed.
 */
export function dayDots(d) {
  const n = (v) => (Number.isFinite(v) ? v : 0);
  return {
    assigned: n(d.assigned_s) - n(d.pushed_s) >= 60,
    unassigned: n(d.unassigned_s) >= 60,
    pushed: n(d.pushed_s) >= 60,
    empty: n(d.tracked_s) < 60,
  };
}

export function dayAriaLabel(day, d) {
  if (!d) return fmtDay(day, { year: true });
  const dots = dayDots(d);
  const parts = [`${fmtDay(day, { year: true })}`, dots.empty ? 'nothing tracked' : `${fmtDuration(d.tracked_s)} tracked`];
  if (dots.assigned) parts.push(`${fmtDuration(d.assigned_s - d.pushed_s)} assigned`);
  if (dots.unassigned) parts.push(`${fmtDuration(d.unassigned_s)} unassigned`);
  if (dots.pushed) parts.push(`${fmtDuration(d.pushed_s)} pushed`);
  if (d.dismissed) parts.push('dismissed');
  return parts.join(', ');
}

/** "Call" is the generic title Teams/Zoom give to ad-hoc calls: a rule on it would swallow every such call. */
export function isGenericCall(ctx) {
  if (!ctx || ctx.track !== 'meeting') return false;
  const label = String(ctx.label || '').replace(/^meeting\s*[·:\-–]\s*/i, '').trim();
  return /^call$/i.test(label);
}

/** Overlap in seconds of [a0,a1) and [b0,b1). */
const overlap = (a0, a1, b0, b1) => Math.max(0, Math.min(a1, b1) - Math.max(a0, b0));

/**
 * Distinct contexts inside [start, end): seconds per ctx_key over ACTIVE slices only (idle, locked and Kiply's
 * own UI are not assignable), largest first, with the share of the selection's active time and whether it
 * should be pre-ticked (share >= 15 %, never `private`, never the generic `Call`).
 */
export function contextsInRange(slices, start, end, { threshold = SHARE_TICKED } = {}) {
  const by = new Map();
  let active = 0;
  for (const s of slices || []) {
    if (s.kind !== 'active' || isOwnUi(s)) continue;
    const sec = overlap(s.start, s.end, start, end);
    if (sec <= 0) continue;
    active += sec;
    const cur = by.get(s.ctx_key) || { ctx_key: s.ctx_key, label: s.label || appName(s.app), app: s.app, track: s.track, seconds: 0 };
    cur.seconds += sec;
    by.set(s.ctx_key, cur);
  }
  const contexts = [...by.values()]
    .sort((a, b) => b.seconds - a.seconds || String(a.label).localeCompare(String(b.label)))
    .map((c) => {
      const share = active > 0 ? c.seconds / active : 0;
      return { ...c, share, checked: share >= threshold && c.app !== 'private' && !isGenericCall(c) };
    });
  return { contexts, activeSeconds: active };
}

/**
 * Manual assignments need exact ranges per track. Active slices inside the selection are clipped to it and
 * contiguous pieces of the same track are merged, so the request stays small and never covers idle time.
 */
export function rangesFromSelection(slices, start, end, tolS = 1.5) {
  const out = [];
  for (const s of slices || []) {
    if (s.kind !== 'active' || isOwnUi(s)) continue;
    const a = Math.max(start, s.start);
    const b = Math.min(end, s.end);
    if (b - a <= 0) continue;
    const last = out[out.length - 1];
    const track = s.track || 'foreground';
    if (last && last.track === track && a - last.end <= tolS) last.end = Math.max(last.end, b);
    else out.push({ start: a, end: b, track });
  }
  const r3 = (v) => Math.round(v * 1000) / 1000;
  return out.map((r) => ({ start: r3(r.start), end: r3(r.end), track: r.track }));
}

/** Time inside [start, end) by kind, plus untracked ("no data") time from the quality gaps. */
export function selectionStats(day, start, end) {
  const out = { total: Math.max(0, end - start), active: 0, idle: 0, locked: 0, nodata: 0, unassigned: 0, assigned: 0, ignored: 0, pushed: 0 };
  for (const s of day.slices || []) {
    const sec = overlap(s.start, s.end, start, end);
    if (sec <= 0) continue;
    if (s.kind === 'idle') out.idle += sec;
    else if (s.kind === 'locked') out.locked += sec;
    else if (!isOwnUi(s)) {
      out.active += sec;
      const st = assignState(s);
      if (st in out) out[st] += sec;
    }
  }
  const gaps = ((day.quality && day.quality.gaps) || []).filter((g) => g.end > g.start).sort((a, b) => a.start - b.start);
  let cursor = -Infinity;
  for (const g of gaps) {
    const a = Math.max(g.start, cursor);
    const sec = overlap(a, g.end, start, end);
    out.nodata += sec;
    cursor = Math.max(cursor, g.end);
  }
  out.blockable = out.idle + out.locked + out.nodata;
  return out;
}

/** Seconds of a manual block that still lie over locked time: 0 unless the daemon runs with manual blocks not overriding locked time. */
export function lockedUnderBlock(day, block) {
  if (!block || block.app !== 'manual') return 0;
  return (day.slices || []).reduce((sum, s) => sum + (s.kind === 'locked' ? overlap(s.start, s.end, block.start, block.end) : 0), 0);
}

/** ctx_key -> {clause, label} from the /api/activities tree (context level nodes carry the clause). */
export function indexClauses(tree) {
  const map = new Map();
  for (const g of (tree && tree.groups) || []) {
    for (const n of g.nodes || []) {
      if (n && n.ctx_key && n.clause && Object.keys(n.clause).length) map.set(n.ctx_key, { clause: n.clause, label: n.label, app: g.app });
    }
  }
  return map;
}

/**
 * Descriptors for openAssignDialog: {clause, label, seconds, checked}. Contexts the activities tree does not
 * know (no clause, so no rule can be built) are returned in `missing` for the caller to mention.
 */
export function contextDescriptors(contexts, index) {
  const descriptors = [];
  const missing = [];
  for (const c of contexts) {
    const hit = index.get(c.ctx_key);
    if (!hit) missing.push(c);
    else descriptors.push({ clause: hit.clause, label: c.label || hit.label, seconds: Math.round(c.seconds), checked: c.checked });
  }
  return { descriptors, missing };
}

/** The partition of a day's tracked time (SPEC 5.4): the parts sum to tracked_s. */
export function partitionParts(t) {
  const n = (v) => (Number.isFinite(v) && v > 0 ? v : 0);
  const pushed = n(t.pushed_s);
  return [
    { key: 'pushed', label: ASSIGN_STATES.pushed.label, value: pushed },
    { key: 'assigned', label: 'Assigned, not pushed', value: Math.max(0, n(t.assigned_s) - pushed) },
    { key: 'unassigned', label: ASSIGN_STATES.unassigned.label, value: n(t.unassigned_s) },
    { key: 'ignored', label: ASSIGN_STATES.ignored.label, value: n(t.ignored_s) },
    { key: 'locked', label: ASSIGN_STATES.locked.label, value: n(t.locked_s) },
    { key: 'idle', label: ASSIGN_STATES.idle.label, value: n(t.idle_s) },
  ];
}

/** The Claude Code working spans of a day document (`agent_sessions` from the daemon, `agents` once normalised). */
export function agentSpansOf(day) {
  const list = (day && (day.agents || day.agent_sessions)) || [];
  return Array.isArray(list) ? list : [];
}

/** `atlas (task/apex-17-export)`: a Claude Code span in a sentence. */
export function agentWhere(a) {
  const folder = String((a && a.cwd) || '').replace(/\/+$/, '').split('/').pop();
  const name = (a && a.project) || folder || 'a folder';
  return a && a.branch ? `${name} (${a.branch})` : name;
}

/** Claude Code spans that overlap [start, end), largest overlap first (evidence for time on the screen lane, never an owner). */
export function agentSpansOver(day, start, end) {
  return agentSpansOf(day)
    .map((a) => ({ a, s: Math.min(end, a.end) - Math.max(start, a.start) }))
    .filter((x) => x.s > 0)
    .sort((x, y) => y.s - x.s)
    .map((x) => ({ ...x.a, overlap_s: x.s }));
}

/** Legend entries for the lanes, only for what is on screen today. */
export function legendItems(day) {
  const slices = day.slices || [];
  const apps = new Set();
  const flags = { idle: false, locked: false, other: false, private: false };
  const states = new Set();
  for (const s of slices) {
    const key = sliceAppKey(s);
    if (key === 'idle' || key === 'locked') flags[key] = true;
    else if (key === 'private') flags.private = true;
    else if (APP_SLOTS[key]) apps.add(key);
    else flags.other = true;
    if (s.nested && APP_SLOTS[s.nested.app]) apps.add(s.nested.app); // what was in front during a meeting wears its own colour
    else if (s.nested) flags.other = true;
    states.add(assignState(s));
  }
  const items = [...apps].sort((a, b) => APP_SLOTS[a] - APP_SLOTS[b]).map((a) => ({ label: a === 'meeting' ? 'Meeting' : appName(a), color: appColor(a) }));
  if (flags.other) items.push({ label: 'Other apps', color: appColor('other') });
  if (flags.private) items.push({ label: 'Private', color: appColor('private') });
  if (flags.idle) items.push({ label: 'Idle', color: appColor('idle') });
  if (flags.locked) items.push({ label: 'Locked', color: appColor('locked') });
  const assignment = ['assigned', 'pushed', 'unassigned', 'ignored'].filter((k) => states.has(k)).map((k) => ({ label: `Assignment: ${ASSIGN_STATES[k].label}`, color: ASSIGN_STATES[k].color }));
  const extra = [];
  // Meetings share one colour and one name whether they come from the screen lane or the Meetings lane.
  if (!apps.has('meeting') && (day.meetings || []).some((m) => !m.weak)) extra.push({ label: 'Meeting', color: appColor('meeting') });
  if ((day.meetings || []).some((m) => m.weak)) extra.push({ label: 'Meeting to check (weak evidence)', kind: 'weak' });
  if (agentSpansOf(day).length) extra.push({ label: 'Claude Code working (informative, adds no time)', kind: 'agent' });
  if (((day.quality && day.quality.gaps) || []).some((g) => g.end > g.start)) extra.push({ label: 'No data (tracker not running)', kind: 'hatch' });
  if ((day.evidence || []).length) extra.push({ label: 'Commit', kind: 'diamond' });
  return [...items, ...assignment, ...extra];
}

/** Rows for the table twin of the lanes: one per run. */
export function runRows(slices) {
  return buildRuns(slices || []).map((r, i) => ({
    i,
    start: r.start,
    end: r.end,
    seconds: r.end - r.start,
    label: runText(r),
    state: r.state,
    track: r.track,
    assignment: r.assignment,
  }));
}

/** The "Chrome without site info" banner: shown from one minute up. */
export function chromeBanner(quality) {
  const s = Number(quality && quality.chrome_without_site_s) || 0;
  return s >= MIN_ACTIVE_FOR_CHROME_BANNER_S ? { seconds: s } : null;
}

/** Calendar suggestions of kind "block" for the day (ICS events overlapping idle / locked / untracked time). */
export function blockSuggestions(resp) {
  const list = (resp && Array.isArray(resp.suggestions) ? resp.suggestions : []).filter((s) => s && s.kind === 'block' && Number.isFinite(s.start) && Number.isFinite(s.end) && s.end > s.start);
  return list.slice(0, 4).map((s) => ({ start: s.start, end: s.end, title: String(s.title || s.label || 'Calendar event').slice(0, 120) }));
}

// ---- The week by work package and by app (G7)
//
// The day panels only know one day. The week tables add up what the daemon says per day (GET /api/day: `by_wp`, `by_app`), so
// every number in them is a number the day panel shows for that day, and `weekCheck` compares the result with the totals of
// the week strip (GET /api/days) so a table that does not add up says so.

const r3 = (v) => Math.round(v * 1000) / 1000;
const pos = (v) => (Number.isFinite(v) && v > 0 ? v : 0);
const listOf = (v) => (Array.isArray(v) ? v : []);

/** Work packages of several days added up: per day, total, pushed and not pushed (pushed never exceeds the time). */
export function weekByWp(days) {
  const by = new Map();
  const perDay = {};
  const totals = { seconds: 0, pushed_s: 0, unpushed_s: 0, perDay };
  for (const d of days || []) {
    if (!d || typeof d !== 'object') continue;
    for (const w of listOf(d.by_wp)) {
      const sec = pos(w && w.seconds);
      if (!sec || w.wp_id === null || w.wp_id === undefined) continue;
      const pushed = Math.min(pos(w.pushed_s), sec);
      const key = String(w.wp_id);
      const row = by.get(key) || { key, wp_id: w.wp_id, label: `#${w.wp_id}`, perDay: {}, seconds: 0, pushed_s: 0, unpushed_s: 0 };
      if (w.label) row.label = String(w.label);
      row.perDay[d.date] = r3((row.perDay[d.date] || 0) + sec);
      row.seconds = r3(row.seconds + sec);
      row.pushed_s = r3(row.pushed_s + pushed);
      by.set(key, row);
      perDay[d.date] = r3((perDay[d.date] || 0) + sec);
      totals.seconds = r3(totals.seconds + sec);
      totals.pushed_s = r3(totals.pushed_s + pushed);
    }
  }
  const rows = [...by.values()].map((r) => ({ ...r, unpushed_s: r3(Math.max(0, r.seconds - r.pushed_s)) }));
  rows.sort((a, b) => b.seconds - a.seconds || String(a.key).localeCompare(String(b.key), undefined, { numeric: true }));
  totals.unpushed_s = r3(Math.max(0, totals.seconds - totals.pushed_s));
  return { rows, totals };
}

/** Active time per app of several days added up (the `by_app` of the day panel). */
export function weekByApp(days) {
  const by = new Map();
  const perDay = {};
  const totals = { seconds: 0, perDay };
  for (const d of days || []) {
    if (!d || typeof d !== 'object') continue;
    for (const a of listOf(d.by_app)) {
      const sec = pos(a && a.seconds);
      if (!sec || !a.app) continue;
      const row = by.get(a.app) || { key: a.app, app: a.app, label: appName(a.app), perDay: {}, seconds: 0 };
      if (a.label) row.label = String(a.label);
      row.perDay[d.date] = r3((row.perDay[d.date] || 0) + sec);
      row.seconds = r3(row.seconds + sec);
      by.set(a.app, row);
      perDay[d.date] = r3((perDay[d.date] || 0) + sec);
      totals.seconds = r3(totals.seconds + sec);
    }
  }
  const rows = [...by.values()].sort((a, b) => b.seconds - a.seconds || a.app.localeCompare(b.app));
  return { rows, totals };
}

/**
 * The work package table against the week strip: for the days that were loaded, the table's total and pushed time have to
 * equal the strip's assigned and pushed time (both come from the same resolved timeline). `*_diff` is table minus strip.
 */
export function weekCheck(summary, details) {
  const loaded = new Set(listOf(details).map((d) => d && d.date));
  let assigned = 0;
  let pushed = 0;
  for (const s of listOf(summary)) {
    if (!s || !loaded.has(s.date)) continue;
    assigned += pos(s.assigned_s);
    pushed += pos(s.pushed_s);
  }
  const t = weekByWp(details).totals;
  const assignedDiff = r3(t.seconds - assigned);
  const pushedDiff = r3(t.pushed_s - pushed);
  return { ok: Math.abs(assignedDiff) < 1 && Math.abs(pushedDiff) < 1, assigned_diff: assignedDiff, pushed_diff: pushedDiff };
}

/** Tracked time of the week that is in no work package: unassigned, ignored (not work), and idle or locked. */
export function weekRest(summary) {
  const out = { unassigned_s: 0, ignored_s: 0, idle_s: 0 };
  for (const s of listOf(summary)) {
    if (!s || typeof s !== 'object') continue;
    out.unassigned_s += pos(s.unassigned_s);
    out.ignored_s += pos(s.ignored_s);
    out.idle_s += Math.max(0, pos(s.tracked_s) - pos(s.assigned_s) - pos(s.unassigned_s) - pos(s.ignored_s));
  }
  return { unassigned_s: r3(out.unassigned_s), ignored_s: r3(out.ignored_s), idle_s: r3(out.idle_s) };
}

// ---- "Never record this" (G7)
//
// A context is stopped through the two tracking lists the daemon already has (SPEC 5.1): `tracking.ignore_domains` (a browser
// domain, suffix match on label boundaries) and `tracking.ignore_apps` (a substring of the window class or app id). What is
// written is always the value the classifier compares against, shown to the user before it is saved. Everything here fails
// closed: a context that cannot be written exactly (no domain or class, a domain that is not a plain host name, a class so short
// that it would match unrelated apps) simply offers nothing, and the Settings view stays the place for anything unusual.

const DOMAIN_RE = /^(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const UNSAFE_TEXT_RE = /[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/;
export const MIN_APP_ENTRY = 3; // shorter than this matches unrelated apps ("st", "ab") and cannot be scrubbed safely
export const MAX_IGNORE_ENTRIES = 500; // the daemon refuses longer lists
const MAX_APP_ENTRY = 100;

/** The daemon's own reading of a domain entry (enrich/policy.norm_domain): lower case, no "*." or "." prefix, no trailing dot. */
export function normalizeDomain(value) {
  let d = String(value ?? '').trim().toLowerCase();
  for (const prefix of ['*.', '.']) if (d.startsWith(prefix)) d = d.slice(prefix.length);
  return d.replace(/\.+$/, '').slice(0, 253);
}

/** What to write for a browser domain, or null when it is not a plain host name with at least one dot (never a bare TLD). */
export function domainTarget(domain) {
  const value = normalizeDomain(domain);
  if (!DOMAIN_RE.test(value)) return null;
  return { kind: 'domain', value, label: value, key: 'ignore_domains', warn: '' };
}

/** What to write for an app: the window class (else the app id) in lower case, exactly as the classifier compares it. */
export function appTarget(raw, label = '', appId = '') {
  const value = String(raw ?? '').trim().toLowerCase();
  if (value.length < MIN_APP_ENTRY || value.length > MAX_APP_ENTRY || UNSAFE_TEXT_RE.test(value)) return null;
  const browser = appId === 'chrome' || appId === 'firefox';
  return { kind: 'app', value, label: String(label || value).slice(0, 120), key: 'ignore_apps', warn: browser ? 'browser' : 'app' };
}

/**
 * The "Never record this" target of a slice, or null. Only on-screen time of a real app qualifies: idle, locked, private and
 * Kiply's own screen have nothing to stop, and meetings are not a window. A slice that names a domain is stopped by
 * that domain only: a domain that cannot be written exactly gives null, never the whole browser instead.
 */
export function neverRecordTarget(slice) {
  if (!slice || slice.kind !== 'active' || isOwnUi(slice) || slice.track === 'meeting' || slice.app === 'private') return null;
  const f = slice.facets && typeof slice.facets === 'object' ? slice.facets : {};
  if (f.domain !== undefined && f.domain !== null && f.domain !== '') return domainTarget(f.domain);
  for (const raw of [f.wm_class, f.app_id]) {
    const t = typeof raw === 'string' ? appTarget(raw, slice.label, slice.app) : null;
    if (t) return t;
  }
  return null;
}

/**
 * Read-modify-write of one ignore list: the list the daemon has now plus the new entry, no duplicates. An entry the list
 * already covers is not added (a parent domain covers its subdomains; an app entry that is a substring of the class covers
 * it). `list` must be the daemon's current list: anything else throws, because writing "just the new entry" would silently
 * drop the entries that are there (including the defaults).
 */
export function planIgnoreEntry(list, target) {
  if (!Array.isArray(list) || !list.every((x) => typeof x === 'string')) throw new Error('The current list could not be read, so nothing was changed.');
  if (target.kind === 'domain') {
    const hit = list.map(normalizeDomain).find((e) => e && (target.value === e || target.value.endsWith(`.${e}`)));
    if (hit) return { add: false, coveredBy: hit, next: list.slice() };
  } else {
    const hit = list.map((e) => e.trim().toLowerCase()).find((e) => e && target.value.includes(e));
    if (hit) return { add: false, coveredBy: hit, next: list.slice() };
  }
  if (list.length >= MAX_IGNORE_ENTRIES) throw new Error(`The list already has ${MAX_IGNORE_ENTRIES} entries, the most the daemon accepts.`);
  return { add: true, coveredBy: null, next: [...list, target.value] };
}

/** The numbers of a scrub answer (dry run or real), forgiving about missing fields. */
export function scrubSummary(r) {
  const x = r && typeof r === 'object' ? r : {};
  const left = x.matched_not_removed && typeof x.matched_not_removed === 'object' ? x.matched_not_removed : {};
  const counts = x.counts && typeof x.counts === 'object' ? x.counts : {};
  const out = {
    neutralised: pos(x.neutralised),
    neutralised_s: pos(x.neutralised_s),
    deleted: pos(x.deleted),
    // parts of `deleted` that are not inventory: shown on their own
    screenshots: pos(counts.screenshots),
    proposals: pos(counts.proposals),
    undo: pos(counts.undo_log),
    rules: listOf(left.rules).length,
    manual: pos(left.manual_assignments),
    pushes: pos(left.pushes),
    walPending: x.wal_truncated === false,
  };
  out.total = out.neutralised + out.deleted;
  return out;
}

/** Tooltip rows for a point in time (also used by tests). */
export function tooltipRowsFor(info) {
  const rows = [];
  const s = info.slice;
  if (s) {
    const st = assignState(s);
    rows.push({ key: appColor(sliceAppKey(s)), value: fmtDuration(s.seconds ?? s.end - s.start), label: `${s.label || appName(s.app)} · ${fmtClock(s.start)}–${fmtClock(s.end)}` });
    if (s.nested) rows.push({ key: appColor(s.nested.app || 'other'), value: 'In front', label: `${s.nested.label || appName(s.nested.app)} (included in the meeting)` });
    if (st !== 'none' && st !== 'idle' && st !== 'locked') {
      const a = describeAssignment(s.assignment);
      rows.push({ key: ASSIGN_STATES[st].color, value: ASSIGN_STATES[st].label, label: a.wpLabel || '' });
    }
  }
  if (info.meeting) {
    const m = info.meeting;
    rows.push({ key: appColor('meeting'), value: fmtDuration(m.seconds ?? m.end - m.start), label: `Meeting · ${m.title || 'untitled'}${m.weak ? ' (check)' : ''}` });
  }
  for (const a of info.agents || []) {
    rows.push({ key: 'var(--ch-ink2)', value: fmtDuration(a.seconds ?? a.end - a.start), label: `Claude Code · ${agentPlace(a)}` });
  }
  if (info.gap) rows.push({ value: fmtDuration(info.gap.end - info.gap.start), label: 'No data: the tracker was not running' });
  for (const e of info.evidence || []) rows.push({ value: e.kind === 'reflog' ? 'checkout' : 'commit', label: e.label || e.repo || '' });
  return rows;
}

// ---------------------------------------------------------------------------------------------------
// Text of the "Never record this" dialogs (untrusted values only ever go in as text nodes, isolated from the words around them)
// ---------------------------------------------------------------------------------------------------

const quoted = (value) => el('bdi', { class: 'strong' }, value);

function neverRecordBody(target) {
  const box = el('div', { class: 'stack-tight' });
  if (target.kind === 'domain') {
    box.append(
      el('p', null, 'From now on, time on ', quoted(target.value), ' and its subdomains is recorded as private time. It still counts as tracked time, but no page title, address or other detail about it is stored.'),
      el('p', { class: 'muted small' }, 'This adds ', quoted(target.value), ' to Settings → Tracking → Ignore domains. You can take it out there again.'),
    );
  } else {
    box.append(
      el('p', null, 'From now on, time in every window whose application name contains ', quoted(target.value), ' is recorded as private time. It still counts as tracked time, but no window title or other detail about it is stored.'),
      el(
        'p',
        { class: 'notice notice-warn' },
        icon('alert'),
        el('span', null, target.warn === 'browser' ? 'This is a browser: every site opened in it becomes private time, not only the one you were looking at. To stop one site only, cancel and use this action on a block of that site.' : 'This matches every window of the application, not only the one on screen.'),
      ),
      el('p', { class: 'muted small' }, 'This adds ', quoted(target.value), ' to Settings → Tracking → Ignore apps. You can take it out there again.'),
    );
  }
  box.append(el('p', { class: 'muted small' }, 'Time that is already stored is not changed yet; you are asked about it next.'));
  return box;
}

function scrubBody(target, sum) {
  const items = [];
  if (sum.neutralised) items.push(el('li', null, `${sum.neutralised} recorded row${sum.neutralised === 1 ? '' : 's'} (${fmtDuration(sum.neutralised_s)}) would become private time: the time stays, the titles, addresses and details are removed.`));
  const inventory = Math.max(0, sum.deleted - sum.screenshots - sum.proposals - sum.undo);
  if (inventory) items.push(el('li', null, `${inventory} window, tab, commit or cache record${inventory === 1 ? '' : 's'} would be deleted.`));
  if (sum.screenshots) items.push(el('li', null, `${sum.screenshots} screenshot${sum.screenshots === 1 ? '' : 's'} taken while it was on screen would be deleted.`));
  if (sum.proposals) items.push(el('li', null, `${sum.proposals} proposal${sum.proposals === 1 ? '' : 's'} from Claude would be deleted.`));
  if (sum.undo) items.push(el('li', null, `The Undo record${sum.undo === 1 ? '' : 's'} of ${sum.undo} recently created rule${sum.undo === 1 ? '' : 's'} would be deleted (its Undo then removes the whole rule).`));
  const box = el(
    'div',
    { class: 'stack-tight' },
    el('p', null, 'The new setting applies from now on. Stored data that contains ', quoted(target.value), ' is:'),
    el('ul', { class: 'tl-never-list' }, items),
    el(
      'p',
      { class: 'notice notice-warn' },
      icon('alert'),
      el('span', null, 'Hours that a rule assigned to a work package and that are not pushed yet lose that assignment, because rules do not match private time. Manual assignments and pushed time are not affected.'),
    ),
    el('p', { class: 'muted small' }, 'This is a text search, so it also changes other stored rows whose title or address contains the same text. The numbers above are exactly what would change. It cannot be undone.'),
  );
  const kept = [];
  if (sum.rules) kept.push(`${sum.rules} rule${sum.rules === 1 ? '' : 's'}`);
  if (sum.manual) kept.push(`${sum.manual} manual assignment${sum.manual === 1 ? '' : 's'}`);
  if (sum.pushes) kept.push(`${sum.pushes} push record${sum.pushes === 1 ? '' : 's'}`);
  if (kept.length) box.append(el('p', { class: 'muted small' }, `${kept.join(', ')} also contain${kept.length === 1 && sum.rules + sum.manual + sum.pushes === 1 ? 's' : ''} the text. Those are never changed.`));
  return box;
}

function scrubDoneText(sum) {
  const parts = [];
  if (sum.neutralised) parts.push(`${sum.neutralised} recorded row${sum.neutralised === 1 ? '' : 's'} (${fmtDuration(sum.neutralised_s)}) turned into private time`);
  const other = Math.max(0, sum.deleted - sum.screenshots);
  if (other) parts.push(`${other} other record${other === 1 ? '' : 's'} deleted`);
  if (sum.screenshots) parts.push(`${sum.screenshots} screenshot${sum.screenshots === 1 ? '' : 's'} deleted`);
  const text = parts.length ? `Removed the stored details: ${parts.join(', ')}.` : 'Nothing was left to remove.';
  return sum.walPending ? `${text} Some of the text may stay in the database log for a short while; Kiply clears it automatically.` : text;
}

// ---------------------------------------------------------------------------------------------------
// Styles
// ---------------------------------------------------------------------------------------------------

const CSS = `
.tl-root{display:flex;flex-direction:column;gap:16px;min-width:0}
.tl-root .card,.tl-root .card + .card{margin-top:0}
.tl-controls{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.tl-controls input[type=date]{width:auto}
.tl-updated{color:var(--ch-ink2);font-size:12.5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.tl-updated::before{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;background:var(--ch-axis)}
.tl-updated.is-live::before{background:var(--ch-good)}
.tl-week-head{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px}
.tl-week-days{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:6px}
.tl-day{display:flex;flex-direction:column;align-items:center;gap:2px;padding:7px 2px;border:1px solid var(--hair);border-radius:8px;background:var(--surface);color:var(--ink);font:inherit;cursor:pointer;min-width:0}
.tl-day:hover:not(:disabled){background:var(--ch-hover)}
.tl-day:disabled{opacity:.45;cursor:default}
.tl-day[aria-current="date"]{border-color:var(--primary);box-shadow:inset 0 0 0 1px var(--primary);background:var(--info-bg)}
.tl-day-name{font-size:12px;color:var(--ch-ink2)}
.tl-day.is-weekend .tl-day-name{font-style:italic}
.tl-day-num{font-size:15px;font-weight:600}
.tl-day-dur{font-size:12px;color:var(--ch-ink2);font-variant-numeric:tabular-nums;white-space:nowrap}
.tl-dur-short{display:none}
@media (max-width:520px){.tl-dur-long{display:none}.tl-dur-short{display:inline}.tl-week-days{gap:4px}}
.tl-day.is-dismissed .tl-day-num{text-decoration:line-through}
.tl-dots{display:flex;gap:5px;align-items:center;height:12px}
.tl-dot{width:10px;height:10px;display:inline-block;flex:none}
.tl-dot-assigned{border-radius:50%;background:var(--ch-bar)}
.tl-dot-unassigned{background:var(--ch-warn);clip-path:polygon(50% 0,100% 100%,0 100%)}
.tl-dot-pushed{border-radius:50%;background:var(--ch-good);position:relative}
.tl-dot-pushed::after{content:"";position:absolute;left:3px;top:1.5px;width:3px;height:5px;border:solid #0b0b0b;border-width:0 1.5px 1.5px 0;transform:rotate(45deg)}
.tl-week-legend{display:flex;flex-wrap:wrap;gap:4px 16px;margin:8px 0 0;font-size:12.5px;color:var(--ch-ink2)}
.tl-week-legend span{display:inline-flex;align-items:center;gap:6px}
.tl-notes{display:flex;flex-direction:column;gap:8px}
.tl-notes .notice{margin:0}
.tl-notes .notice > div{flex:1 1 auto;min-width:0}
.tl-sel{display:flex;flex-direction:column;gap:10px}
.tl-sel-head{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px}
.tl-sel-actions{display:flex;flex-wrap:wrap;gap:8px}
.tl-ctx{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:2px 20px}
.tl-ctx li{display:flex;align-items:center;gap:8px;min-width:0}
.tl-ctx .ch-sw{margin-right:0}
.tl-ctx-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1 1 auto;min-width:0}
.tl-act{display:flex;flex-direction:column;gap:8px}
.tl-act-title{margin:0;font-size:14px}
.tl-act-hint{margin:0}
.tl-act-tools{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 16px}
.tl-act-body{max-height:min(60vh,520px);overflow:auto;border:1px solid var(--hair);border-radius:8px;padding:4px 8px}
.tl-sel-ticks{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px;margin-top:8px}
.tl-ow-wrap > summary{cursor:pointer;font-weight:600}
.tl-ow-wrap .ow-panel{border:0;box-shadow:none;background:transparent;padding:8px 0 0;margin:0}
.tl-pan-row{margin:2px 0 0;padding:0 12px 0 92px}
.tl-pan{width:100%}
.tl-zoom-info{align-self:center}
.tl-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,380px),1fr));gap:16px;align-items:start}
.tl-details dl{margin:8px 0 0;display:grid;grid-template-columns:auto 1fr;gap:2px 12px;font-size:13px}
.tl-details dt{color:var(--ch-ink2)}
.tl-details dd{margin:0;overflow-wrap:anywhere}
.tl-details h4{margin:0;font-size:14px}
.tl-details .tl-block{margin-top:10px;padding-top:10px;border-top:1px solid var(--hair)}
.tl-details .tl-actions{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.tl-hint{color:var(--ch-ink2)}
.shot-wrap{margin-top:8px}
.shot-strip{display:flex;flex-wrap:wrap;gap:6px;margin-top:4px}
.shot-thumb{padding:0;border:1px solid var(--hair);border-radius:6px;background:var(--page);cursor:zoom-in;width:160px;height:90px;overflow:hidden;line-height:0}
.shot-thumb:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
.shot-thumb img{width:100%;height:100%;object-fit:cover;object-position:top left;display:block}
.shot-view{display:flex;justify-content:center;background:var(--page);border-radius:6px;min-height:200px}
.shot-view img{max-width:100%;max-height:70vh;height:auto;display:block}
.shot-caption{margin:0;text-align:center}
.shot-nav{justify-content:center;align-items:center}
img.shot-missing{opacity:.4}
.tl-menu{position:relative}
.tl-wk .card-head{margin-bottom:2px}
.tl-wk .table th,.tl-wk .table td{white-space:nowrap}
.tl-wk .table th:first-child,.tl-wk .table td:first-child{white-space:normal;min-width:180px;max-width:360px;overflow-wrap:anywhere;unicode-bidi:isolate}
.tl-wk-note{margin:8px 0 0}
.tl-wk-note .btn{margin-left:8px}
.tl-never-list{margin:6px 0 0;padding-left:20px}
`;

// ---------------------------------------------------------------------------------------------------
// Week preference (ui.week_starts_monday): ui.js keeps it, and forgets it when the settings are saved
// ---------------------------------------------------------------------------------------------------

const mondayStart = () => weekStartsMonday(deps.get);

export function _resetWeekPref() {
  forgetWeekStart();
}

// The by-work-package and by-app lists of the days of the week, kept across day navigation (the shell builds a new view for every
// day it opens). An entry is reused while the day's line in the week strip is unchanged and it is not stale; an announced
// change (an assignment, a push, a rule) drops all of them. The viewed day is never read from here: it is always fresh.
const WEEK_TTL_TODAY_MS = 30_000;
const WEEK_TTL_PAST_MS = 600_000;
const WEEK_FETCH_PARALLEL = 3;
const weekCache = new Map();

export function _resetWeekCache() {
  weekCache.clear();
}

/** What a day's line in the week strip says, as one string: when it changes, the cached lists of that day are out of date. */
function dayFingerprint(d) {
  if (!d) return '';
  return ['tracked_s', 'assigned_s', 'unassigned_s', 'ignored_s', 'idle_s', 'meeting_s', 'pushed_s'].map((k) => Number(d[k]) || 0).join('|');
}

// ---------------------------------------------------------------------------------------------------
// The view
// ---------------------------------------------------------------------------------------------------

function dayBoundsTs(day) {
  const d = parseDay(day);
  const start = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000;
  const end = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1).getTime() / 1000;
  return { start, end };
}

class Session {
  constructor(container) {
    this.root = container;
    this.destroyed = false;
    this.today = todayStr();
    this.day = /^\d{4}-\d{2}-\d{2}$/.test(state.day || '') ? state.day : this.today;
    this.mondayStart = true;
    this.fit = true;
    this.zoom = null; // the window ({start, end}) the day chart is zoomed to, inside the fitted axis; null: all of it
    this.zoomDay = this.day;
    this.dayData = null;
    this.weekData = new Map();
    this.selection = null;
    this.rangeCache = null; // {key, tree}: the activities of the selected range, as the daemon last said
    this.rangeFailed = null; // the key of a range whose activities could not be loaded
    this.rangeSeq = 0;
    this.rangeTimer = null;
    // the tree of the selected range with its checkboxes (shared with the Assign view); it keeps its ticks across the 15 s refresh
    this.rangePanel = createRangePanel({ onChange: () => this.renderTicks() });
    this.detailInfo = null;
    this.detailEvidence = null;
    this.shots = []; // the day's screenshots (GET /api/screenshots), empty while they are off
    this.shotImages = new ShotImages();
    this.clauseCache = null;
    this.suggestions = [];
    this.dismissedSuggestions = new Set();
    this.tableMode = { byWp: false, byApp: false }; // "Table view" choice of the bar cards, kept across the 15 s refresh
    this.weekSeq = 0;
    this.weekPending = false;
    this.weekFailed = new Set(); // days of the week whose list could not be loaded the last time
    this.seq = 0;
    this.pollTimer = null;
    this.changeTimer = null;
    this.updatedAt = null;
    this.error = null;
    this.menuOpen = false;
    this.onChanged = () => {
      clearTimeout(this.changeTimer);
      this.changeTimer = setTimeout(() => {
        this.clauseCache = null;
        weekCache.clear();
        this.load({ quiet: true });
      }, 120);
    };
  }

  // ---- lifecycle

  async start() {
    installChartStyles();
    installStyles('timeline', CSS);
    state.day = this.day;
    this.build();
    document.addEventListener('kiply:changed', this.onChanged);
    this.mondayStart = await mondayStart();
    await this.load({ first: true });
    this.schedulePoll();
  }

  stop() {
    this.destroyed = true;
    this.seq += 1;
    this.weekSeq += 1;
    clearInterval(this.pollTimer);
    clearTimeout(this.changeTimer);
    clearTimeout(this.rangeTimer);
    this.pollTimer = null;
    document.removeEventListener('kiply:changed', this.onChanged);
    if (this.chart) this.chart.destroy();
    if (this.ow) this.ow.destroy();
    if (this.closeMenuListener) document.removeEventListener('click', this.closeMenuListener);
    this.shotImages.clear();
  }

  isToday() {
    return this.day === todayStr();
  }

  schedulePoll() {
    clearInterval(this.pollTimer);
    this.pollTimer = setInterval(() => {
      if (this.destroyed) return;
      if (!this.isToday()) return;
      if (globalThis.document && globalThis.document.hidden) return;
      this.load({ quiet: true });
    }, POLL_MS);
  }

  goTo(day) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !parseDay(day)) return;
    const target = day > todayStr() ? todayStr() : day;
    state.day = target;
    deps.navigate(`#/timeline?date=${target}`);
  }

  // ---- data

  async load({ first = false, quiet = false } = {}) {
    const mine = ++this.seq;
    const ws = weekDaysOf(this.day, this.mondayStart);
    if (this.chart) this.chart.setBusy(true);
    try {
      const [dayData, week, shots] = await Promise.all([
        deps.get('/api/day', { date: this.day }),
        deps.get('/api/days', { from: ws[0], to: ws[6] }),
        // the screenshots are a side note: a failure leaves them out, never the day
        Promise.resolve().then(() => deps.get('/api/screenshots', { day: this.day })).catch(() => null),
      ]);
      if (this.destroyed || mine !== this.seq) return;
      this.shots = shots && Array.isArray(shots.screenshots) ? shots.screenshots : [];
      this.dayData = this.normalizeDay(dayData);
      this.weekData = new Map(((week && week.days) || []).map((d) => [d.date, d]));
      this.updatedAt = Date.now() / 1000;
      this.error = null;
      weekCache.set(this.day, { at: Date.now(), fp: dayFingerprint(this.weekData.get(this.day)), by_wp: this.dayData.by_wp, by_app: this.dayData.by_app });
      this.renderAll();
      this.loadWeekDetail();
      if (first) this.loadSuggestions();
      if (this.ow) this.ow.refresh();
    } catch (exc) {
      if (this.destroyed || mine !== this.seq) return;
      if (exc && exc.name === 'AbortError') return;
      this.error = exc;
      if (!this.dayData) {
        clear(this.statusBox).appendChild(errorPanel(exc, () => this.load({ first: true })));
      } else if (quiet) {
        this.renderUpdated();
      }
    } finally {
      if (this.chart && !this.destroyed && mine === this.seq) this.chart.setBusy(false);
    }
  }

  normalizeDay(d) {
    const day = d || {};
    return {
      ...day,
      slices: Array.isArray(day.slices) ? day.slices.slice().sort((a, b) => a.start - b.start) : [],
      meetings: Array.isArray(day.meetings) ? day.meetings : [],
      agents: Array.isArray(day.agent_sessions) ? day.agent_sessions : [],
      evidence: Array.isArray(day.evidence) ? day.evidence : [],
      open_tabs: Array.isArray(day.open_tabs) ? day.open_tabs : [],
      quality: { gaps: [], chrome_without_site_s: 0, ...(day.quality || {}) },
      totals: { ...(day.totals || {}) },
      by_wp: Array.isArray(day.by_wp) ? day.by_wp : [],
      by_app: Array.isArray(day.by_app) ? day.by_app : [],
    };
  }

  async loadSuggestions() {
    try {
      const r = await deps.get('/api/suggestions', { from: this.day, to: this.day });
      if (this.destroyed) return;
      this.suggestions = blockSuggestions(r);
      this.renderNotes();
    } catch {
      this.suggestions = []; // calendar hints are optional; never block the day on them
    }
  }

  async clauseIndex() {
    const fresh = this.clauseCache && this.clauseCache.day === this.day && Date.now() - this.clauseCache.at < 20_000;
    if (fresh) return this.clauseCache.index;
    const tree = await deps.get('/api/activities', { from: this.day, to: this.day });
    this.clauseCache = { day: this.day, at: Date.now(), index: indexClauses(tree) };
    return this.clauseCache.index;
  }

  // ---- DOM skeleton (built once; renderAll fills it)

  build() {
    const r = this.refs = {};
    r.h1 = el('h1', { tabindex: '-1' });
    r.sub = el('p', { class: 'view-sub' });
    r.prev = el('button', { type: 'button', class: 'btn', 'aria-label': 'Previous day', onclick: () => this.goTo(addDays(this.day, -1)) }, '‹');
    r.next = el('button', { type: 'button', class: 'btn', 'aria-label': 'Next day', onclick: () => this.goTo(addDays(this.day, 1)) }, '›');
    r.todayBtn = el('button', { type: 'button', class: 'btn', onclick: () => this.goTo(todayStr()) }, 'Today');
    r.date = el('input', { type: 'date', 'aria-label': 'Go to date', value: this.day, max: todayStr(), onchange: (e) => e.target.value && this.goTo(e.target.value) });
    r.updated = el('span', { class: 'tl-updated', role: 'status' });
    r.exportWrap = el('div', { class: 'menu-wrap tl-menu' });
    r.exportBtn = el('button', { type: 'button', class: 'btn', 'aria-haspopup': 'menu', 'aria-expanded': 'false', onclick: () => this.toggleExportMenu() }, icon('chevron'), 'Export');
    r.exportWrap.appendChild(r.exportBtn);
    r.dismiss = el('button', { type: 'button', class: 'btn', onclick: () => this.toggleDismissed() });
    this.closeMenuListener = (e) => {
      if (this.menuOpen && !r.exportWrap.contains(e.target)) this.closeExportMenu(false);
    };
    document.addEventListener('click', this.closeMenuListener);

    const head = el(
      'div',
      { class: 'view-head' },
      el('div', null, r.h1, r.sub),
      el('div', { class: 'tl-controls' }, r.prev, r.todayBtn, r.next, r.date, r.updated, r.exportWrap, r.dismiss),
    );

    r.week = el('section', { class: 'card tl-week', 'aria-label': 'Week' });
    r.notes = el('div', { class: 'tl-notes' });
    r.tiles = el('div', { class: 'tiles', style: { marginBottom: '0' } });
    r.split = el('section', { class: 'card', 'aria-label': 'How the day splits' });

    // chart card
    this.chart = createTimelineChart({
      tooltipRows: tooltipRowsFor,
      onHover: (info) => {
        if (info) {
          this.detailInfo = info;
          this.detailEvidence = null;
          this.renderDetails();
        }
      },
      onSelect: (sel) => this.setSelection(sel, { fromChart: true }),
      onActivate: () => this.assignSelection(),
      onZoom: (z) => (z.reset ? this.resetZoom() : this.zoomBy(z.factor, z.anchorTs)),
      onPan: (p) => this.panBy(p.seconds),
      onEvidence: (e) => {
        this.detailEvidence = e;
        this.renderDetails();
      },
    });
    r.legend = el('div', null);
    r.tableBox = el('div', null);
    r.fitBtn = el('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': 'true', onclick: () => this.toggleFit() }, 'Fit to data');
    r.zoomOut = el('button', { type: 'button', class: 'btn btn-small', 'aria-label': 'Zoom out', title: 'Zoom out (-, or Ctrl + wheel)', onclick: () => this.zoomBy(2) }, '−');
    r.zoomIn = el('button', { type: 'button', class: 'btn btn-small', 'aria-label': 'Zoom in', title: 'Zoom in (+, or Ctrl + wheel)', onclick: () => this.zoomBy(0.5) }, '+');
    r.zoomSel = el('button', { type: 'button', class: 'btn btn-small', title: 'Zoom to the selected range', onclick: () => this.zoomToSelection() }, 'Zoom to selection');
    r.zoomReset = el('button', { type: 'button', class: 'btn btn-small', title: 'Show the whole axis again (0)', onclick: () => this.resetZoom() }, 'Show all');
    r.zoomInfo = el('span', { class: 'muted small tl-zoom-info', role: 'status' });
    r.pan = el('input', { type: 'range', min: '0', max: '1000', step: '1', value: '0', class: 'tl-pan', 'aria-label': 'Move along the timeline', oninput: (e) => this.panTo(Number(e.target.value) / 1000) });
    r.panRow = el('div', { class: 'tl-pan-row', hidden: true }, r.pan);
    r.chartEmpty = el('div', { hidden: true });
    this.chartCard = chartCard({
      title: 'Day',
      chart: el('div', null, this.chart.node, r.panRow, r.chartEmpty),
      table: r.tableBox,
      actions: [r.zoomInfo, r.zoomOut, r.zoomIn, r.zoomSel, r.zoomReset, r.fitBtn],
      legendNode: r.legend,
      id: 'tl-day-card',
    });

    r.sel = el('section', { class: 'card tl-sel', 'aria-label': 'Selection' });
    r.details = el('section', { class: 'card tl-details', 'aria-label': 'Details', 'aria-live': 'polite' });
    r.owHost = el('div', null);
    r.byWp = el('div', null);
    r.byApp = el('div', null);
    r.weekWp = el('div', null);
    r.weekApp = el('div', null);

    this.content = el('div', { class: 'tl-root', hidden: true });
    this.content.append(
      r.week,
      r.notes,
      r.tiles,
      this.chartCard.node,
      r.sel,
      r.details,
      r.split,
      el('div', { class: 'tl-grid' }, r.byWp, r.byApp),
      r.weekWp,
      r.weekApp,
      // what is open on the computer is a side note to what was done in the range: folded away until asked for
      el('details', { class: 'card tl-ow-wrap' }, el('summary', null, 'Open windows now, or at the cursor'), r.owHost),
    );
    this.statusBox = el('div', { 'aria-live': 'polite' }, loading('Loading the day…'));
    this.ow = mountOpenWindows(r.owHost, {
      onChange: () => this.load({ quiet: true }),
      onNeverRecord: (domain) => this.neverRecord(domainTarget(domain)),
    });
    clear(this.root);
    this.root.append(head, this.statusBox, this.content);
    this.renderHead();
    this.renderDetails();
    this.renderSelection();
  }

  // ---- rendering

  renderAll() {
    clear(this.statusBox);
    this.content.hidden = false;
    const r = this.refs;
    // The refresh runs every 15 s on today: the sections are rebuilt, so the keyboard focus is put back where the user had it.
    keepFocus([r.week, r.notes, r.tiles, r.split, r.byWp, r.byApp, r.weekWp, r.weekApp, r.sel, r.details], () => {
      this.renderHead();
      this.renderWeek();
      this.renderNotes();
      this.renderTiles();
      this.renderChart();
      this.renderSplit();
      this.renderBars();
      this.renderWeekDetail();
      this.renderSelection();
      this.renderDetails();
      this.renderUpdated();
    });
    if (this.ow) this.ow.setDayTabs(this.dayData.open_tabs, this.day);
  }

  renderHead() {
    const r = this.refs;
    const d = this.dayData;
    r.h1.textContent = `${fmtDay(this.day, { year: true })}${this.isToday() ? ' · Today' : ''}`;
    clear(r.sub);
    const bits = [];
    if (d && d.timezone) bits.push(d.timezone);
    if (d && d.first_ts && d.last_ts) bits.push(`data from ${fmtClock(d.first_ts)} to ${fmtClock(d.last_ts)}`);
    r.sub.textContent = bits.join(' · ') || 'No data yet';
    r.date.value = this.day;
    r.date.setAttribute('max', todayStr());
    if (this.day >= todayStr()) r.next.setAttribute('disabled', '');
    else r.next.removeAttribute('disabled');
    r.dismiss.textContent = d && d.dismissed ? 'Restore day' : 'Dismiss day';
    r.dismiss.title = d && d.dismissed ? 'Include this day in Push again' : 'Leave this day out of Push (holiday, sick day, a day you do not bill)';
    if (d) r.dismiss.removeAttribute('disabled');
    else r.dismiss.setAttribute('disabled', '');
  }

  renderUpdated() {
    const r = this.refs;
    clear(r.updated);
    if (!this.updatedAt) return;
    const live = this.isToday();
    r.updated.classList.toggle('is-live', live && !this.error);
    r.updated.textContent = this.error && this.dayData ? `update failed, showing ${fmtClockSeconds(this.updatedAt)}` : `updated ${fmtClockSeconds(this.updatedAt)}${live ? ' · refreshes every 15 s' : ''}`;
  }

  renderWeek() {
    const r = this.refs;
    const days = weekDaysOf(this.day, this.mondayStart);
    const today = todayStr();
    clear(r.week);
    const label = `${fmtDay(days[0])} – ${fmtDay(days[6])}`;
    r.week.appendChild(
      el(
        'div',
        { class: 'tl-week-head' },
        el('h3', null, label),
        el(
          'div',
          { class: 'row gap' },
          el('button', { type: 'button', class: 'btn btn-small', 'aria-label': 'Previous week', onclick: () => this.goTo(addDays(this.day, -7)) }, '‹ Week'),
          el('button', { type: 'button', class: 'btn btn-small', 'aria-label': 'Next week', disabled: days[6] >= today, onclick: () => this.goTo(addDays(this.day, 7)) }, 'Week ›'),
        ),
      ),
    );
    const strip = el('div', { class: 'tl-week-days', role: 'group', 'aria-label': 'Days of the week' });
    for (const day of days) {
      const d = this.weekData.get(day);
      const dots = d ? dayDots(d) : { assigned: false, unassigned: false, pushed: false, empty: true };
      const future = day > today;
      const btn = el(
        'button',
        {
          type: 'button',
          class: ['tl-day', isWeekend(day) && 'is-weekend', d && d.dismissed && 'is-dismissed'],
          'aria-current': day === this.day ? 'date' : null,
          'aria-label': dayAriaLabel(day, d),
          disabled: future,
          onclick: () => this.goTo(day),
        },
        el('span', { class: 'tl-day-name' }, weekdayShort(day)),
        el('span', { class: 'tl-day-num' }, String(parseDay(day).getDate())),
        el('span', { class: 'tl-day-dur tl-dur-long' }, dots.empty ? '–' : fmtDuration(d.tracked_s)),
        el('span', { class: 'tl-day-dur tl-dur-short', 'aria-hidden': 'true' }, dots.empty ? '–' : `${(d.tracked_s / 3600).toFixed(1)}h`),
        el(
          'span',
          { class: 'tl-dots', 'aria-hidden': 'true' },
          dots.assigned ? el('span', { class: 'tl-dot tl-dot-assigned', title: 'Assigned, not pushed yet' }) : null,
          dots.unassigned ? el('span', { class: 'tl-dot tl-dot-unassigned', title: 'Unassigned time' }) : null,
          dots.pushed ? el('span', { class: 'tl-dot tl-dot-pushed', title: 'Pushed to OpenProject' }) : null,
        ),
      );
      strip.appendChild(btn);
    }
    r.week.appendChild(strip);
    r.week.appendChild(
      el(
        'p',
        { class: 'tl-week-legend' },
        el('span', null, el('span', { class: 'tl-dot tl-dot-assigned' }), 'assigned'),
        el('span', null, el('span', { class: 'tl-dot tl-dot-unassigned' }), 'unassigned'),
        el('span', null, el('span', { class: 'tl-dot tl-dot-pushed' }), 'pushed'),
      ),
    );
  }

  renderNotes() {
    const r = this.refs;
    const d = this.dayData;
    clear(r.notes);
    if (!d) return;
    if (d.dismissed) {
      r.notes.appendChild(
        el(
          'div',
          { class: 'notice' },
          icon('info'),
          el('div', null, el('strong', null, 'This day is dismissed. '), 'It is left out of Push plans and of the "ready to push" totals.'),
          el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.toggleDismissed() }, 'Restore day'),
        ),
      );
    }
    const cb = chromeBanner(d.quality);
    if (cb) {
      r.notes.appendChild(
        el(
          'div',
          { class: 'notice notice-warn', role: 'status' },
          icon('alert'),
          el(
            'div',
            null,
            el('strong', null, `Chrome was in front for ${fmtDuration(cb.seconds)} without site information. `),
            'That time is filed under "Chrome (unmatched)" because the browser extension was not connected or no tab matched. Rules by site cannot match it. ',
            el('a', { href: '#/settings' }, 'Check the Chrome extension'),
            '.',
          ),
        ),
      );
    }
    this.suggestions.forEach((s, i) => {
      if (this.dismissedSuggestions.has(i)) return;
      r.notes.appendChild(
        el(
          'div',
          { class: 'notice' },
          icon('info'),
          el('div', null, el('strong', null, `Calendar: ${s.title}`), ` (${fmtClock(s.start)}–${fmtClock(s.end)}) overlaps idle or untracked time. Add it as a block?`),
          el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.addBlock(s.start, s.end) }, 'Add as block…'),
          el('button', { type: 'button', class: 'icon-btn', 'aria-label': 'Hide this suggestion', onclick: () => { this.dismissedSuggestions.add(i); this.renderNotes(); } }, icon('x')),
        ),
      );
    });
  }

  renderTiles() {
    const r = this.refs;
    const t = this.dayData.totals;
    const n = (v) => (Number.isFinite(v) ? v : 0);
    clear(r.tiles);
    r.tiles.append(
      statTile({ label: 'Tracked', value: fmtDuration(n(t.tracked_s)), sub: `${fmtDuration(n(t.active_s))} active` }),
      statTile({
        label: 'Assigned',
        value: fmtDuration(n(t.assigned_s)),
        sub: n(t.pushed_s) > 0 ? `${fmtDuration(n(t.pushed_s))} pushed` : n(t.pushable_s) > 0 ? `${fmtDuration(n(t.pushable_s))} ready to push` : 'nothing pushed yet',
      }),
      statTile({
        label: 'Unassigned',
        value: fmtDuration(n(t.unassigned_s)),
        tone: n(t.unassigned_s) >= 60 ? 'warn' : null,
        sub: n(t.unassigned_s) >= 60 ? 'open the Assign view' : n(t.active_s) > 0 ? 'all work is assigned' : 'no work to assign',
        onClick: () => deps.navigate(`#/assign?from=${this.day}&to=${this.day}`),
        title: 'Review unassigned time of this day',
      }),
      statTile({ label: 'Meetings', value: fmtDuration(n(t.meeting_s)), sub: 'part of active time' }),
      statTile({ label: 'Ignored', value: fmtDuration(n(t.ignored_s)), sub: 'not work' }),
      statTile({ label: 'Idle and locked', value: fmtDuration(n(t.idle_s) + n(t.locked_s)), sub: 'never billable' }),
    );
  }

  axis() {
    const d = this.dayData;
    const b = dayBoundsTs(this.day);
    return computeAxis({
      dayStart: b.start,
      dayEnd: b.end,
      firstTs: d.first_ts,
      lastTs: d.last_ts,
      now: this.isToday() ? Date.now() / 1000 : NaN,
      fit: this.fit,
    });
  }

  renderChart() {
    const r = this.refs;
    const d = this.dayData;
    const hasData = d.slices.length > 0 || d.meetings.length > 0;
    clear(r.chartEmpty);
    r.chartEmpty.hidden = hasData;
    this.chart.node.hidden = !hasData;
    if (!hasData) {
      r.chartEmpty.appendChild(emptyState('Nothing was tracked on this day', this.isToday() ? 'Time appears here a few seconds after the window collector reports in.' : 'The tracker was not running, or the day was paused.'));
    } else {
      const ax = this.viewAxis();
      this.chart.setData({
        axisStart: ax.start,
        axisEnd: ax.end,
        slices: d.slices,
        meetings: d.meetings,
        agents: d.agents,
        gaps: (d.quality.gaps || []).filter((g) => g.end > g.start),
        evidence: d.evidence,
        now: this.isToday() ? Date.now() / 1000 : NaN,
      });
    }
    this.chart.setSelection(this.selection);
    this.renderZoomControls();
    clear(r.legend).appendChild(legend(legendItems(d), { label: 'Timeline legend' }));
    this.renderTable();
  }

  renderTable() {
    const r = this.refs;
    const rows = runRows(this.dayData.slices);
    clear(r.tableBox);
    if (!rows.length) {
      r.tableBox.appendChild(el('p', { class: 'muted' }, 'No activity.'));
      return;
    }
    r.tableBox.appendChild(
      dataTable({
        caption: 'Activity blocks of the day',
        rows,
        columns: [
          { key: 'start', label: 'From', render: (row) => fmtClock(row.start) },
          { key: 'end', label: 'To', render: (row) => fmtClock(row.end) },
          { key: 'seconds', label: 'Duration', num: true, render: (row) => fmtDuration(row.seconds) },
          { key: 'label', label: 'What' },
          { key: 'state', label: 'State', render: (row) => (ASSIGN_STATES[row.state] ? ASSIGN_STATES[row.state].label : '') },
          { key: 'assignment', label: 'Work package', render: (row) => describeAssignment(row.assignment).wpLabel },
          {
            key: 'select',
            label: 'Select',
            render: (row) =>
              el('button', { type: 'button', class: 'btn btn-small', 'aria-label': `Select ${fmtClock(row.start)} to ${fmtClock(row.end)} ${row.label}`, onclick: () => this.setSelection({ start: row.start, end: row.end }, {}) }, 'Select'),
          },
        ],
      }),
    );
  }

  renderSplit() {
    const r = this.refs;
    const parts = partitionParts(this.dayData.totals);
    const styled = parts.map((p) => ({ ...p, color: ASSIGN_STATES[p.key].color, ink: ASSIGN_STATES[p.key].ink }));
    clear(r.split);
    r.split.appendChild(el('div', { class: 'card-head' }, el('h3', null, 'How the day splits')));
    r.split.appendChild(segmentedBar(styled, { tall: true, ariaLabel: 'How the tracked time splits into assigned, unassigned, ignored, idle and locked' }));
    r.split.appendChild(legend(styled.filter((p) => p.value > 0).map((p) => ({ label: `${p.label} ${fmtDuration(p.value)}`, color: p.color })), { label: 'Split legend' }));
  }

  renderBars() {
    const r = this.refs;
    const d = this.dayData;
    const total = d.totals.billable_s || d.by_wp.reduce((a, w) => a + (w.seconds || 0), 0);
    const wpRows = d.by_wp.filter((w) => w.seconds > 0).sort((a, b) => b.seconds - a.seconds).map((w) => ({
      key: String(w.wp_id),
      label: w.label || `#${w.wp_id}`,
      value: w.seconds,
      inner: w.pushed_s || 0,
      extra: w.pushed_s ? [{ value: fmtDuration(w.pushed_s), label: 'already pushed' }] : [],
    }));
    clear(r.byWp);
    r.byWp.appendChild(
      this.rememberTableMode('byWp', chartCard({
        title: 'By work package',
        subtitle: 'Assigned time of the day. The green part of a bar is already pushed.',
        chart: wpRows.length ? barList(wpRows, { total, ariaLabel: 'Time by work package' }) : el('p', { class: 'muted' }, 'Nothing is assigned to a work package yet.'),
        table: dataTable({
          caption: 'Time by work package',
          rows: wpRows,
          columns: [
            { key: 'label', label: 'Work package' },
            { key: 'value', label: 'Time', num: true, render: (row) => fmtDuration(row.value) },
            { key: 'inner', label: 'Pushed', num: true, render: (row) => (row.inner ? fmtDuration(row.inner) : '') },
          ],
        }),
      })).node,
    );
    const appTotal = d.by_app.reduce((a, x) => a + (x.seconds || 0), 0);
    const appRows = d.by_app.filter((a) => a.seconds > 0).sort((a, b) => b.seconds - a.seconds).map((a) => ({ key: a.app, label: a.label || appName(a.app), value: a.seconds, color: appColor(a.app) }));
    clear(r.byApp);
    r.byApp.appendChild(
      this.rememberTableMode('byApp', chartCard({
        title: 'By app',
        subtitle: 'Active time per application, coloured as in the lanes above.',
        chart: appRows.length ? barList(appRows, { total: appTotal, ariaLabel: 'Active time by app' }) : el('p', { class: 'muted' }, 'No active time.'),
        table: dataTable({
          caption: 'Active time by app',
          rows: appRows,
          columns: [
            { key: 'label', label: 'App' },
            { key: 'value', label: 'Time', num: true, render: (row) => fmtDuration(row.value) },
          ],
        }),
      })).node,
    );
  }

  /** The bar cards are rebuilt on every refresh: reopen the one the user switched to its table, and note later switches. */
  rememberTableMode(key, card) {
    if (this.tableMode[key]) card.toggle.click();
    card.toggle.addEventListener('click', () => {
      this.tableMode[key] = card.toggle.getAttribute('aria-pressed') === 'true';
    });
    return card;
  }

  // ---- the week by work package and by app

  /** Days of the viewed week that hold tracked time and are not in the future: the days the week tables add up. */
  weekDetailDays() {
    const today = todayStr();
    return weekDaysOf(this.day, this.mondayStart).filter((d) => d <= today && pos((this.weekData.get(d) || {}).tracked_s) > 0);
  }

  weekEntryStale(day) {
    const e = weekCache.get(day);
    if (!e || e.fp !== dayFingerprint(this.weekData.get(day))) return true;
    return Date.now() - e.at > (day === todayStr() ? WEEK_TTL_TODAY_MS : WEEK_TTL_PAST_MS);
  }

  /**
   * Fetch the by-work-package and by-app lists of the other days of the week (the viewed day is already loaded). Only days that
   * are missing, changed or stale are asked for; a day that fails is named in the table and asked for again on the next refresh.
   */
  async loadWeekDetail({ retry = false } = {}) {
    const mine = ++this.weekSeq;
    const need = this.weekDetailDays().filter((d) => d !== this.day && (retry || this.weekEntryStale(d)));
    this.weekPending = need.length > 0;
    this.renderWeekDetail();
    if (!need.length) return;
    const fps = new Map(need.map((d) => [d, dayFingerprint(this.weekData.get(d))]));
    const failed = new Set();
    let next = 0;
    const worker = async () => {
      while (next < need.length) {
        const day = need[next];
        next += 1;
        try {
          const p = await deps.get('/api/day', { date: day });
          if (this.destroyed) return;
          weekCache.set(day, { at: Date.now(), fp: fps.get(day), by_wp: listOf(p && p.by_wp), by_app: listOf(p && p.by_app) });
        } catch {
          failed.add(day);
        }
      }
    };
    await Promise.all(Array.from({ length: Math.min(WEEK_FETCH_PARALLEL, need.length) }, worker));
    if (this.destroyed || mine !== this.weekSeq) return;
    this.weekFailed = failed;
    this.weekPending = false;
    this.renderWeekDetail();
  }

  renderWeekDetail() {
    const r = this.refs;
    const d = this.dayData;
    if (!d || !r.weekWp) return;
    const ws = weekDaysOf(this.day, this.mondayStart);
    const today = todayStr();
    const summary = ws.filter((x) => x <= today).map((x) => this.weekData.get(x)).filter(Boolean);
    const have = [];
    const failed = [];
    let waiting = 0;
    for (const day of this.weekDetailDays()) {
      const e = day === this.day ? { by_wp: d.by_wp, by_app: d.by_app } : weekCache.get(day);
      if (e) have.push({ date: day, by_wp: e.by_wp, by_app: e.by_app });
      else if (this.weekFailed.has(day)) failed.push(day);
      else waiting += 1;
    }
    const range = `${fmtDay(ws[0])} – ${fmtDay(ws[6])}`;
    const retry = () => this.loadWeekDetail({ retry: true });
    const base = state.status && state.status.openproject && state.status.openproject.base_url;
    const dayCols = ws.map((day) => ({ key: day, label: `${weekdayShort(day)} ${parseDay(day).getDate()}`, num: true, render: (row) => (row.perDay[day] ? fmtDuration(row.perDay[day]) : '') }));
    const strong = (row, text) => (row.isTotal ? el('strong', null, text) : text);
    const incomplete = () =>
      failed.length
        ? el(
            'p',
            { class: 'tl-wk-note small', role: 'status' },
            `The table is incomplete. These days could not be loaded: ${failed.map((x) => fmtDay(x)).join(', ')}. `,
            el('button', { type: 'button', class: 'btn btn-small', onclick: retry }, 'Try again'),
          )
        : null;
    const card = (cls, title, subtitle, body) =>
      el('section', { class: `card tl-wk ${cls}`, 'aria-label': title }, el('div', { class: 'card-head' }, el('h3', null, title)), el('p', { class: 'muted small' }, subtitle), body, incomplete());

    keepFocus([r.weekWp, r.weekApp], () => {
      clear(r.weekWp);
      clear(r.weekApp);
      const wait = waiting > 0 ? loading('Loading the week…') : null;
      // by work package
      const wp = weekByWp(have);
      let wpBody;
      if (wait) wpBody = wait;
      else if (!wp.rows.length) wpBody = el('p', { class: 'muted' }, 'Nothing is assigned to a work package this week.');
      else {
        const rows = [...wp.rows, { isTotal: true, perDay: wp.totals.perDay, seconds: wp.totals.seconds, pushed_s: wp.totals.pushed_s, unpushed_s: wp.totals.unpushed_s }];
        const none = (v) => (v > 0 ? fmtDuration(v) : '');
        wpBody = dataTable({
          caption: 'Time by work package and day over the week',
          rows,
          columns: [
            {
              key: 'label',
              label: 'Work package',
              render: (row) => {
                if (row.isTotal) return el('strong', null, 'Total');
                const href = wpHref(base, row.wp_id);
                return href ? el('a', { href, target: '_blank', rel: 'noopener noreferrer' }, row.label) : row.label;
              },
            },
            ...dayCols.map((c) => ({ ...c, render: (row) => strong(row, c.render(row)) })),
            { key: 'seconds', label: 'Total', num: true, render: (row) => strong(row, fmtDuration(row.seconds)) },
            { key: 'pushed_s', label: 'Pushed', num: true, render: (row) => strong(row, none(row.pushed_s)) },
            { key: 'unpushed_s', label: 'Not pushed', num: true, render: (row) => strong(row, none(row.unpushed_s)) },
          ],
        });
      }
      const notes = [];
      if (!wait && !failed.length && !this.weekPending) {
        const check = weekCheck(summary, have);
        if (!check.ok) {
          const pushedOnly = Math.abs(check.assigned_diff) < 1;
          const by = fmtDuration(Math.abs(pushedOnly ? check.pushed_diff : check.assigned_diff));
          notes.push(
            el(
              'p',
              { class: 'tl-wk-note small', role: 'status' },
              `This table differs from the week strip by ${by} of ${pushedOnly ? 'pushed' : 'assigned'} time: something changed while it was loading. `,
              el('button', { type: 'button', class: 'btn btn-small', onclick: retry }, 'Try again'),
            ),
          );
        }
      }
      const rest = weekRest(summary);
      const bits = [];
      if (rest.unassigned_s >= 60) bits.push(`${fmtDuration(rest.unassigned_s)} unassigned`);
      if (rest.ignored_s >= 60) bits.push(`${fmtDuration(rest.ignored_s)} ignored (not work)`);
      if (rest.idle_s >= 60) bits.push(`${fmtDuration(rest.idle_s)} idle or locked`);
      if (bits.length) notes.push(el('p', { class: 'tl-wk-note muted small' }, `Not in the table: ${bits.join(' · ')}.`));
      // the Push preview leaves dismissed days out; this table, like the day panel, does not
      const dismissed = summary.filter((x) => x.dismissed && pos(x.assigned_s) > 0).map((x) => fmtDay(x.date));
      if (dismissed.length) notes.push(el('p', { class: 'tl-wk-note muted small' }, `Dismissed days are included here but left out of Push: ${dismissed.join(', ')}.`));
      r.weekWp.appendChild(card('tl-wk-wp', 'Work packages this week', `${range}. Assigned time of every day of the week, pushed and not pushed.`, el('div', null, wpBody, ...notes)));
      // by app
      const apps = weekByApp(have);
      let appBody;
      if (wait) appBody = loading('Loading the week…');
      else if (!apps.rows.length) appBody = el('p', { class: 'muted' }, 'No active time this week.');
      else {
        const rows = [...apps.rows, { isTotal: true, perDay: apps.totals.perDay, seconds: apps.totals.seconds }];
        appBody = dataTable({
          caption: 'Active time by app and day over the week',
          rows,
          columns: [
            { key: 'label', label: 'App', render: (row) => (row.isTotal ? el('strong', null, 'Total') : row.label) },
            ...dayCols.map((c) => ({ ...c, render: (row) => strong(row, c.render(row)) })),
            { key: 'seconds', label: 'Total', num: true, render: (row) => strong(row, fmtDuration(row.seconds)) },
          ],
        });
      }
      r.weekApp.appendChild(card('tl-wk-app', 'Apps this week', `${range}. Active time per application, as in the day panel.`, appBody));
    });
  }

  // ---- never record this

  /**
   * Stop recording a site or an app: after the user confirmed what exactly will be written, the daemon's current list gets the
   * entry (read, add, write: never "just the new entry"), then the stored data that already contains it is offered for removal
   * (a dry run first, then a second explicit confirmation).
   */
  async neverRecord(target) {
    if (!target) {
      deps.toast('This cannot be added from here. Settings → Tracking lets you write the entry yourself.', { kind: 'info' });
      return { changed: false };
    }
    const go = await deps.confirmDialog({
      title: target.kind === 'domain' ? 'Never record this site?' : 'Never record this app?',
      body: neverRecordBody(target),
      confirmLabel: 'Stop recording this',
    });
    if (!go) return { changed: false };
    let plan;
    try {
      const resp = await deps.get('/api/settings');
      const cfg = (resp && resp.settings) || resp || {};
      plan = planIgnoreEntry(cfg.tracking && cfg.tracking[target.key], target);
      if (plan.add) await deps.put('/api/settings', { tracking: { [target.key]: plan.next } });
    } catch (exc) {
      deps.toast(`Could not change the setting: ${exc && exc.message ? exc.message : 'unknown error'}`, { kind: 'error' });
      return { changed: false };
    }
    deps.announceChange();
    deps.toast(plan.add ? `${target.value} is not recorded from now on.` : `${target.value} was already covered by the entry "${plan.coveredBy}".`, { kind: 'success' });
    await this.offerScrub(target);
    return { changed: true, added: plan.add };
  }

  async offerScrub(target) {
    const query = { match: target.value, mode: 'text' };
    let dry;
    try {
      dry = scrubSummary(await deps.post('/api/maintenance/scrub', { ...query, dry_run: true }));
    } catch (exc) {
      deps.toast(`Could not check the stored data: ${exc && exc.message ? exc.message : 'unknown error'}`, { kind: 'error' });
      return;
    }
    if (!dry.total) {
      deps.toast('Nothing that is already stored contains it, so there is nothing to remove.', { kind: 'info' });
      return;
    }
    const go = await deps.confirmDialog({ title: 'Also remove what is already stored?', body: scrubBody(target, dry), confirmLabel: 'Remove matching data', cancelLabel: 'Keep stored data', danger: true });
    if (!go) return;
    try {
      const done = scrubSummary(await deps.post('/api/maintenance/scrub', { ...query, confirm: true }));
      deps.announceChange();
      deps.toast(scrubDoneText(done), { kind: 'success' });
    } catch (exc) {
      deps.toast(`Could not remove the stored data: ${exc && exc.message ? exc.message : 'unknown error'}`, { kind: 'error' });
    }
  }

  // ---- selection

  /**
   * The range the activities panel works on: what the user selected or, with nothing selected, the whole day, so the day's
   * activities are listed without having to select anything first. `implicit` marks the second case: it is only a view, so
   * nothing is assigned from it unless rows are ticked.
   */
  range() {
    if (this.selection) return { ...this.selection, implicit: false };
    if (!this.dayData) return null;
    return { ...dayBoundsTs(this.day), implicit: true };
  }

  setSelection(sel, { fromChart = false } = {}) {
    const before = this.selection;
    this.selection = sel && sel.end > sel.start ? { start: sel.start, end: sel.end } : null;
    if (!this.selection || !before || before.start !== this.selection.start || before.end !== this.selection.end) {
      // another range: what was ticked and loaded belongs to the old one
      this.rangePanel.reset();
      this.rangeCache = null;
      this.rangeFailed = null;
      this.selSig = null;
    }
    if (!fromChart) this.chart.setSelection(this.selection);
    this.renderSelection();
    this.renderZoomControls();
    if (this.ow && this.selection) this.ow.setCursor((this.selection.start + this.selection.end) / 2);
    else if (this.ow) this.ow.setCursor(null);
  }

  renderSelection() {
    const r = this.refs;
    const range = this.range();
    if (!range || !this.dayData) {
      clear(r.sel);
      this.selSig = null;
      r.sel.hidden = true;
      return;
    }
    const { start, end, implicit } = range;
    const shownKey = this.rangeKey(range);
    if (this.shownKey && this.shownKey !== shownKey) {
      // another day (or range): what was ticked and loaded belongs to the old one
      this.rangePanel.reset();
      this.rangeCache = null;
      this.rangeFailed = null;
      this.selSig = null;
    }
    this.shownKey = shownKey;
    this.rangePanel.setWholeDay(implicit);
    const stats = selectionStats(this.dayData, start, end);
    const { contexts, activeSeconds } = contextsInRange(this.dayData.slices, start, end);
    const canAssign = activeSeconds >= 1;
    if (implicit && !canAssign) {
      // nothing to list for a day without active time (the chart already says so): no empty card
      clear(r.sel);
      this.selSig = null;
      r.sel.hidden = true;
      return;
    }
    const bits = [];
    if (stats.active) bits.push(`${fmtDuration(stats.active)} active`);
    if (stats.idle) bits.push(`${fmtDuration(stats.idle)} idle`);
    if (stats.locked) bits.push(`${fmtDuration(stats.locked)} locked`);
    if (stats.nodata) bits.push(`${fmtDuration(stats.nodata)} no data`);
    if (stats.unassigned && stats.active) bits.push(`${fmtDuration(stats.unassigned)} unassigned`);
    // Everything this card shows besides the activities list. The day is reloaded every 15 s and the card was rebuilt each time,
    // which put the activities list back at its top (a node taken out of the page forgets how far it was scrolled), dropped the
    // keyboard focus and flickered. When nothing shown has changed the very same nodes stay.
    const shots = shotsIn(this.shots, start, end);
    const sig = JSON.stringify([start, end, implicit, bits, canAssign, stats.blockable >= 30, contexts.length, contexts.slice(0, 8).map((c) => [c.label, c.app, c.track, c.seconds, c.share]), shots.map((x) => x.id)]);
    if (sig === this.selSig && r.actHost && r.actHost.parentNode === r.sel) {
      r.sel.hidden = false;
      if (canAssign) this.scheduleRangeActivities();
      return;
    }
    this.selSig = sig;
    const listScroll = this.rangePanel.scrollTop; // read while the panel is still on the page
    clear(r.sel);
    r.sel.hidden = false;
    r.sel.appendChild(
      el(
        'div',
        { class: 'tl-sel-head' },
        el('h3', null, implicit ? 'Whole day' : `Selection ${fmtClock(start)}–${fmtClock(end)} · ${fmtDuration(end - start)}`),
        el('span', { class: 'muted' }, bits.join(' · ') || (implicit ? 'nothing tracked this day' : 'nothing tracked in this range')),
      ),
    );
    const strip = thumbStrip(shots, this.shotImages, { max: 8, label: 'Screenshots in the selection' });
    if (strip) r.sel.appendChild(strip);
    // The activities of the range: the main contexts straight away (from the day already on screen), replaced by the full
    // app > context > detail list as soon as the daemon has it.
    r.actHost = el('div', { class: 'tl-act-host' });
    if (contexts.length) {
      r.actHost.appendChild(
        el(
          'ul',
          { class: 'tl-ctx', 'aria-label': 'What the selection contains' },
          contexts.slice(0, 8).map((c) => {
            const sw = el('span', { class: 'ch-sw', 'aria-hidden': 'true' });
            sw.style.background = appColor(c.track === 'meeting' ? 'meeting' : c.app);
            return el('li', null, sw, el('span', { class: 'tl-ctx-label', title: c.label }, c.label), el('span', { class: 'muted nowrap' }, `${fmtDuration(c.seconds)} · ${Math.round(c.share * 100)}%`));
          }),
          contexts.length > 8 ? el('li', { class: 'muted' }, `and ${contexts.length - 8} more`) : null,
        ),
      );
    }
    r.sel.appendChild(r.actHost);
    this.fillRangeActivities();
    if (listScroll && this.rangePanel.node.parentNode) this.rangePanel.scrollTop = listScroll; // a changed card still keeps the list where the user had it
    if (canAssign) this.scheduleRangeActivities();
    r.tickInfo = el('div', { class: 'tl-sel-ticks', role: 'status', hidden: true });
    r.sel.appendChild(r.tickInfo);
    const actions = el('div', { class: 'tl-sel-actions' });
    actions.appendChild(el('button', { type: 'button', class: 'btn btn-primary', disabled: !canAssign, onclick: () => this.assignSelection() }, 'Assign to work package…'));
    actions.appendChild(el('button', { type: 'button', class: 'btn', disabled: !canAssign, onclick: () => this.assignSelection({ action: 'ignore' }) }, 'Ignore as not work…'));
    if (!implicit && (stats.blockable >= 30 || !canAssign)) {
      actions.appendChild(el('button', { type: 'button', class: 'btn', onclick: () => this.addBlock(start, end) }, 'Add as work or meeting block…'));
    }
    if (!implicit) actions.appendChild(el('button', { type: 'button', class: 'btn btn-quiet', onclick: () => this.setSelection(null) }, 'Clear selection'));
    r.sel.appendChild(actions);
    if (implicit) {
      r.sel.appendChild(el('p', { class: 'muted small tl-sel-whole' }, 'Nothing is selected, so the whole day is listed. Tick what you want to assign, or drag across the lanes to pick a stretch of time.'));
    }
    if (!canAssign) {
      r.sel.appendChild(el('p', { class: 'muted small' }, 'There is no active time in this range (idle, locked and untracked time cannot be assigned). A block records time you spent away from the computer.'));
    }
    this.renderTicks();
  }

  /** What is ticked in the range's tree, as dialog descriptors; null while the tree of the CURRENT range is not what is on screen. */
  ticked() {
    const sel = this.range();
    if (!sel || !this.rangeCache || this.rangeCache.key !== this.rangeKey(sel)) return null;
    const picked = this.rangePanel.tree.selection();
    return picked.descriptors.length ? picked : null;
  }

  /** The line above the buttons: what the ticks add up to, and that Assign and Ignore now apply to them only. */
  renderTicks() {
    const info = this.refs.tickInfo;
    if (!info) return;
    clear(info);
    const picked = this.ticked();
    info.hidden = !picked;
    if (!picked) return;
    info.appendChild(el('strong', null, `${picked.descriptors.length} selected · ${fmtDuration(picked.seconds)}${picked.unassigned ? ` (${fmtDuration(picked.unassigned)} unassigned)` : ''}`));
    info.appendChild(el('span', { class: 'muted small' }, 'Assign and Ignore apply to the ticked activities only, inside the selected time.'));
    if (picked.generic) info.appendChild(el('span', { class: 'muted small' }, 'Includes the generic "Call" meeting: it will not be remembered as a rule unless you switch that on.'));
    info.appendChild(el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => this.rangePanel.tree.clearSelection() }, 'Clear ticks'));
  }

  rangeKey(sel) {
    return `${this.day}|${sel.start}|${sel.end}`;
  }

  /** Ask (once the selection has settled) for the activities inside the selected range. */
  scheduleRangeActivities() {
    clearTimeout(this.rangeTimer);
    const sel = this.range();
    if (!sel || !this.dayData) return;
    this.rangeTimer = setTimeout(() => this.loadRangeActivities(sel), RANGE_DEBOUNCE_MS);
  }

  async loadRangeActivities(sel) {
    const mine = ++this.rangeSeq;
    const key = this.rangeKey(sel);
    const stale = () => this.destroyed || mine !== this.rangeSeq || !this.range() || this.rangeKey(this.range()) !== key;
    try {
      const tree = await deps.get('/api/activities', { from: this.day, to: this.day, start: sel.start, end: sel.end });
      if (stale()) return;
      const json = JSON.stringify(tree);
      const before = this.rangeCache && this.rangeCache.key === key ? this.rangeCache : null;
      this.rangeCache = { key, tree, json };
      this.rangeFailed = null;
      // an answer identical to the one on screen changes nothing: the tree keeps its focus, scroll and ticks through the 15 s refresh
      if (!before || before.json !== json) this.rangePanel.setTree(tree, { open: !before });
    } catch {
      if (stale()) return;
      this.rangeFailed = key;
    }
    this.fillRangeActivities();
    this.renderTicks();
  }

  /** Put what is known about the selected range into the panel: the tree when loaded, the main contexts (and a note if the load failed) otherwise. */
  fillRangeActivities() {
    const host = this.refs.actHost;
    const sel = this.range();
    if (!host || !sel) return;
    const key = this.rangeKey(sel);
    const loaded = this.rangeCache && this.rangeCache.key === key && this.rangePanel.hasRows;
    if (loaded) {
      if (host.firstChild !== this.rangePanel.node || host.children.length !== 1) clear(host).appendChild(this.rangePanel.node);
    } else if (this.rangeFailed === key && !host.querySelector('.tl-act-note')) {
      host.appendChild(el('p', { class: 'muted small tl-act-note', role: 'status' }, 'The detail of this range could not be loaded, so only its main contexts are listed.'));
    }
  }

  /** The shell calls this for the "a" key; it is also what the Assign button runs. */
  async assignSelection(extraDefaults = {}) {
    const sel = this.range();
    if (!sel || !this.dayData) {
      deps.toast('Select some time first: drag across the lanes, click a block, or focus the timeline and use the arrow keys.', { kind: 'info' });
      return { changed: false };
    }
    const picked = this.ticked();
    if (picked) return this.assignTicked(sel, picked, extraDefaults);
    if (sel.implicit) {
      // the whole day is only what is listed, not a choice: one click must not assign all of it
      deps.toast('Tick the activities to assign, or select a stretch of time on the chart first.', { kind: 'info' });
      return { changed: false };
    }
    const ranges = rangesFromSelection(this.dayData.slices, sel.start, sel.end);
    const { contexts, activeSeconds } = contextsInRange(this.dayData.slices, sel.start, sel.end);
    if (!ranges.length) {
      deps.toast('There is no active time in this selection to assign.', { kind: 'info' });
      return { changed: false };
    }
    let descriptors = [];
    try {
      const index = await this.clauseIndex();
      const res = contextDescriptors(contexts, index);
      descriptors = res.descriptors;
      if (res.missing.length) deps.toast(`${res.missing.length} context${res.missing.length === 1 ? '' : 's'} in this range cannot become a rule, but their time is still assigned.`, { kind: 'info' });
    } catch {
      deps.toast('Could not load the recurring contexts. The time can still be assigned, just not remembered as a rule.', { kind: 'info' });
    }
    const first = contexts[0] ? contexts[0].label : 'Selected time';
    const label = `${fmtClock(sel.start)}–${fmtClock(sel.end)} · ${first}${contexts.length > 1 ? ` +${contexts.length - 1}` : ''}`;
    const defaults = { persist: descriptors.some((d) => d.checked), ...extraDefaults };
    const result = await deps.openAssignDialog({ clauses: descriptors, ranges, label, seconds: Math.round(activeSeconds), defaults, scope: { from: this.day, to: this.day } });
    if (result && result.changed && !this.destroyed) {
      this.setSelection(null);
      await this.load({ quiet: true });
    }
    return result;
  }

  /**
   * The Assign screen's flow on the selected time: the dialog gets the clauses of the ticked rows and the `window`, so the daemon
   * assigns the time those clauses match INSIDE the selection (and, with "Remember", also creates the rule), nothing else.
   */
  async assignTicked(sel, picked, extraDefaults = {}) {
    const n = picked.descriptors.length;
    const what = n === 1 ? picked.descriptors[0].label : `${n} activities`;
    const label = `${fmtClock(sel.start)}–${fmtClock(sel.end)} · ${what}`;
    const defaults = { persist: !picked.generic, ...extraDefaults };
    const result = await deps.openAssignDialog({
      clauses: picked.descriptors,
      ranges: null,
      window: { start: sel.start, end: sel.end },
      label,
      seconds: Math.round(picked.seconds),
      defaults,
      scope: { from: this.day, to: this.day },
    });
    if (result && result.changed && !this.destroyed) {
      // The range stays: the user ticks the next activities and assigns those too. What was ticked is assigned now, so its
      // ticks go, and the tree is asked again so every row shows its new assignment (it keeps its scroll and what is open).
      this.rangePanel.tree.clearSelection();
      await this.load({ quiet: true });
      if (!this.destroyed && this.range() && this.rangeKey(this.range()) === this.rangeKey(sel)) await this.loadRangeActivities(this.range());
    }
    return result;
  }

  async addBlock(start, end) {
    const result = await deps.openBlockDialog({ start, end });
    if (result && result.changed && !this.destroyed) {
      this.setSelection(null);
      await this.load({ quiet: true });
    }
    return result;
  }

  // ---- details

  renderDetails() {
    const r = this.refs;
    clear(r.details);
    r.details.appendChild(el('div', { class: 'card-head' }, el('h3', null, 'Details')));
    const info = this.detailInfo;
    if (!info || (!info.slice && !info.meeting && !(info.agents || []).length && !info.gap && !(info.evidence || []).length && !this.detailEvidence)) {
      r.details.appendChild(el('p', { class: 'tl-hint' }, 'Point at the lanes or select a block to see what it is, why it has its assignment and what you can do with it.'));
      return;
    }
    if (info.slice) r.details.appendChild(this.sliceDetails(info.slice));
    if (info.meeting) r.details.appendChild(this.meetingDetails(info.meeting));
    if ((info.agents || []).length) r.details.appendChild(this.agentDetails(info.agents));
    if (info.gap) r.details.appendChild(this.gapDetails(info.gap));
    const ev = this.detailEvidence ? [this.detailEvidence] : info.evidence || [];
    if (ev.length) r.details.appendChild(this.evidenceDetails(ev));
  }

  assignmentBlock(slice) {
    const a = describeAssignment(slice.assignment);
    const base = state.status && state.status.openproject && state.status.openproject.base_url;
    const href = wpHref(base, a.wpId);
    const wrap = el('div', null);
    const state_ = assignState(slice);
    if (state_ === 'idle' || state_ === 'locked' || state_ === 'none') {
      wrap.appendChild(el('p', { class: 'muted' }, state_ === 'none' ? "Kiply's own screen is never counted." : `${ASSIGN_STATES[state_].label} time is never billable and cannot be assigned.`));
      const cover = state_ === 'locked' ? ((this.dayData && this.dayData.meetings) || []).find((m) => m.app === 'manual' && overlap(m.start, m.end, slice.start, slice.end) > 0) : null;
      if (cover) wrap.appendChild(el('p', { class: 'muted small' }, `Your block "${cover.title || 'untitled'}" covers it, which does not make it count.`));
      return wrap;
    }
    const kindBadge = a.kind === 'unassigned' ? badge('Unassigned', 'warn') : a.kind === 'push' ? badge('Pushed', 'info') : a.kind === 'ignored' ? badge('Ignored', 'neutral') : a.kind === 'mixed' ? badge('Mixed', 'warn') : badge('Assigned', 'ok');
    wrap.appendChild(el('div', { class: 'row gap' }, kindBadge, el('span', { class: 'strong break' }, a.title)));
    if (a.ruleId) wrap.appendChild(el('a', { href: `#/rules?edit=${encodeURIComponent(a.ruleId)}`, class: 'small' }, `Edit rule #${a.ruleId}`));
    if (a.wpLabel) {
      wrap.appendChild(el('p', { class: 'break', style: { margin: '6px 0 0' } }, 'Work package: ', href ? el('a', { href, target: '_blank', rel: 'noopener noreferrer' }, a.wpLabel) : a.wpLabel));
    }
    if (a.detail) wrap.appendChild(el('p', { class: 'muted small' }, a.detail));
    return wrap;
  }

  sliceDetails(s) {
    const box = el('div', null);
    box.appendChild(el('h4', { class: 'break' }, s.label || appName(s.app)));
    box.appendChild(el('p', { class: 'muted', style: { margin: '2px 0 8px' } }, `${fmtClock(s.start)}–${fmtClock(s.end)} · ${fmtDuration(s.seconds ?? s.end - s.start)} · ${s.track === 'meeting' ? 'meeting' : 'on screen'}`));
    if (s.nested) {
      // The meeting owns this time: what was in front is shown inside it and goes wherever the meeting goes (SPEC 5.4).
      box.appendChild(
        el('p', { class: 'notice' }, icon('info'), el('span', null, 'In front: ', el('bdi', { class: 'strong' }, s.nested.label || appName(s.nested.app)),
          '. This time is part of the meeting and is assigned with it, never on its own. To assign it, assign the meeting.')),
      );
    }
    box.appendChild(this.assignmentBlock(s));
    if (assignState(s) === 'unassigned' && s.track !== 'meeting') {
      // evidence only: what Claude Code worked on meanwhile (the time stays the screen's, and stays unassigned)
      const over = agentSpansOver(this.dayData, s.start, s.end).slice(0, 3);
      if (over.length) box.appendChild(el('p', { class: 'muted small break tl-agent-hint' }, `Meanwhile Claude Code worked in ${over.map(agentWhere).join(', ')}. A hint only: it assigns nothing.`));
    }
    const f = s.facets || {};
    const shown = ['project', 'branch', 'domain', 'cwd', 'chat', 'channel', 'section', 'subject', 'to', 'file', 'page_title', 'meeting'].filter((k) => f[k]);
    const dl = el('dl', null);
    if (s.title) {
      dl.appendChild(el('dt', null, 'Window'));
      dl.appendChild(el('dd', null, String(s.title).slice(0, 200)));
    }
    for (const k of shown.slice(0, 5)) {
      dl.appendChild(el('dt', null, k.replace('_', ' ')));
      dl.appendChild(el('dd', null, String(f[k]).slice(0, 200)));
    }
    if (dl.childNodes.length) box.appendChild(dl);
    if (s.kind === 'active' && s.track !== 'meeting') {
      const strip = thumbStrip(shotsIn(this.shots, s.start, s.end), this.shotImages, { max: 4, label: 'Screenshots of this block' });
      if (strip) box.appendChild(strip);
    }
    const st = assignState(s);
    const actions = el('div', { class: 'tl-actions' });
    if (st !== 'idle' && st !== 'locked' && st !== 'none' && st !== 'pushed') {
      actions.appendChild(el('button', { type: 'button', class: 'btn btn-small', onclick: () => { this.setSelection({ start: s.start, end: s.end }); this.assignSelection(); } }, st === 'unassigned' ? 'Assign this block…' : 'Change assignment…'));
      if (s.assignment && s.assignment.source === 'manual') {
        actions.appendChild(el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.removeManual(s) }, 'Remove manual assignment'));
      }
    }
    const link = st !== 'pushed' && st !== 'locked' ? branchLinkOf(f) : null;
    if (link) {
      // a rule for this branch of this repository in any app, until the branch is merged or deleted (the view reloads on kiply:changed)
      actions.appendChild(el('button', { type: 'button', class: 'btn btn-small', title: 'A rule for this branch in any app, until it is merged or deleted', onclick: () => deps.openBranchLinkDialog(link, { seconds: s.seconds ?? s.end - s.start }) }, 'Link branch…'));
    }
    const never = neverRecordTarget(s);
    if (never) {
      actions.appendChild(
        el(
          'button',
          { type: 'button', class: 'btn btn-small', title: never.kind === 'domain' ? 'Stop recording what you do on this site' : 'Stop recording what you do in this app', onclick: () => this.neverRecord(never) },
          'Never record this…',
        ),
      );
    }
    if (actions.childNodes.length) box.appendChild(actions);
    return box;
  }

  meetingDetails(m) {
    const box = el('div', { class: 'tl-block' });
    box.appendChild(el('h4', { class: 'break' }, `Meeting: ${m.title || 'untitled'}`));
    const bits = [`${fmtClock(m.start)}–${fmtClock(m.end)}`, fmtDuration(m.seconds ?? m.end - m.start), m.app === 'manual' ? 'added by you' : `detected in ${appName(m.app)}`];
    box.appendChild(el('p', { class: 'muted', style: { margin: '2px 0 4px' } }, bits.join(' · ')));
    if (m.evidence && m.evidence.length) box.appendChild(el('p', { class: 'muted small' }, `Evidence: ${m.evidence.join(', ')}`));
    if (m.weak) {
      box.appendChild(el('p', { class: 'notice notice-warn' }, icon('alert'), el('span', null, 'Weak evidence: only the microphone and speaker suggested a meeting. Check that this was a real one before assigning it.')));
    }
    if (isGenericCall({ track: 'meeting', label: m.title })) {
      box.appendChild(el('p', { class: 'notice notice-warn' }, icon('alert'), el('span', null, 'The title "Call" is generic. A rule on it would catch every call, so it is never remembered by default.')));
    }
    const locked = lockedUnderBlock(this.dayData || {}, m);
    if (locked >= 1) box.appendChild(el('p', { class: 'notice notice-warn' }, icon('alert'), el('span', null, lockedBlockText(locked))));
    const nested = Array.isArray(m.nested) ? m.nested : [];
    if (nested.length) {
      box.appendChild(el('p', { class: 'muted small', style: { margin: '6px 0 2px' } }, 'Also in front during the meeting (included in it, assigned with it):'));
      box.appendChild(
        el('ul', { class: 'tl-ctx tl-nested', style: { gridTemplateColumns: '1fr' } },
          nested.slice(0, 8).map((n) => el('li', null, el('span', { class: 'break' }, n.label || appName(n.app)), el('span', { class: 'muted nowrap' }, fmtDuration(n.seconds))))),
      );
      if (nested.length > 8) box.appendChild(el('p', { class: 'muted small' }, `and ${nested.length - 8} more`));
    }
    if (m.app === 'manual' && m.id) {
      box.appendChild(el('div', { class: 'tl-actions' }, el('button', { type: 'button', class: 'btn btn-small btn-danger', onclick: () => this.deleteBlock(m) }, 'Delete this block')));
    }
    return box;
  }

  agentDetails(list) {
    const box = el('div', { class: 'tl-block tl-agents' });
    box.appendChild(el('h4', null, list.length === 1 ? 'Claude Code was working' : `${list.length} Claude Code sessions were working`));
    box.appendChild(
      el('ul', { class: 'tl-ctx', style: { gridTemplateColumns: '1fr' } },
        list.slice(0, 6).map((a) => el('li', null,
          el('span', { class: 'break' }, el('bdi', { class: 'strong' }, agentWhere(a)), a.cwd ? el('span', { class: 'muted small' }, ` · ${a.cwd}`) : null),
          el('span', { class: 'muted nowrap' }, `${fmtClock(a.start)}–${a.live ? 'now' : fmtClock(a.end)} · ${fmtDuration(a.seconds ?? a.end - a.start)}`)))),
    );
    box.appendChild(el('p', { class: 'muted small' }, 'Informative only: this lane adds no time. What counts, and what you assign, is the time on the screen lane.'));
    return box;
  }

  gapDetails(g) {
    return el(
      'div',
      { class: 'tl-block' },
      el('h4', null, 'No data'),
      el('p', { class: 'muted', style: { margin: '2px 0 4px' } }, `${fmtClock(g.start)}–${fmtClock(g.end)} · ${fmtDuration(g.end - g.start)} · the tracker was not running or tracking was paused`),
      el('div', { class: 'tl-actions' }, el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.addBlock(g.start, g.end) }, 'Add as work or meeting block…')),
    );
  }

  evidenceDetails(list) {
    return el(
      'div',
      { class: 'tl-block' },
      el('h4', null, list.length === 1 ? 'Git evidence' : 'Git evidence nearby'),
      el(
        'ul',
        { class: 'tl-ctx', style: { gridTemplateColumns: '1fr' } },
        list.map((e) =>
          el(
            'li',
            null,
            el('span', { class: 'muted nowrap' }, fmtClock(e.ts)),
            el('span', { class: 'break' }, e.label || e.repo || 'commit'),
            e.repo ? el('span', { class: 'badge' }, e.repo) : null,
            ...((e.wp_hints || []).slice(0, 2).map((h) => el('span', { class: 'badge badge-info' }, h.value))),
          ),
        ),
      ),
    );
  }

  // ---- actions

  async removeManual(s) {
    const ok = await deps.confirmDialog({
      title: 'Remove the manual assignment?',
      body: `The block ${fmtClock(s.start)}–${fmtClock(s.end)} goes back to what the rules say (or becomes unassigned).`,
      confirmLabel: 'Remove',
      danger: true,
    });
    if (!ok) return;
    const prev = s.assignment;
    try {
      await deps.post('/api/unassign', { ranges: [{ start: s.start, end: s.end, track: s.track || 'foreground' }] });
      deps.announceChange();
      deps.toast('Manual assignment removed.', {
        kind: 'success',
        actionLabel: 'Undo',
        onAction: async () => {
          try {
            const body = { ranges: [{ start: s.start, end: s.end, track: s.track || 'foreground' }], action: prev.action || 'assign', persist: false };
            if (body.action === 'assign' && prev.wp_id) body.wp = { id: prev.wp_id };
            await deps.post('/api/assign', body);
            deps.announceChange();
          } catch (exc) {
            deps.toast(`Could not undo: ${exc.message}`, { kind: 'error' });
          }
        },
      });
    } catch (exc) {
      deps.toast(`Could not remove it: ${exc.message}`, { kind: 'error' });
    }
  }

  async deleteBlock(m) {
    const ok = await deps.confirmDialog({ title: 'Delete this block?', body: `"${m.title || 'untitled'}" ${fmtClock(m.start)}–${fmtClock(m.end)} will be removed.`, confirmLabel: 'Delete', danger: true });
    if (!ok) return;
    try {
      await deps.del(`/api/meetings/${encodeURIComponent(m.id)}`);
      deps.announceChange();
      deps.toast('Block deleted.', { kind: 'success' });
    } catch (exc) {
      deps.toast(`Could not delete it: ${exc.message}`, { kind: 'error' });
    }
  }

  async toggleDismissed() {
    const d = this.dayData;
    if (!d) return;
    const next = !d.dismissed;
    try {
      await deps.post(`/api/days/${encodeURIComponent(this.day)}/dismiss`, { dismissed: next });
      deps.announceChange();
      deps.toast(next ? 'Day dismissed. It will not be offered for push.' : 'Day restored.', {
        kind: 'success',
        actionLabel: 'Undo',
        onAction: async () => {
          try {
            await deps.post(`/api/days/${encodeURIComponent(this.day)}/dismiss`, { dismissed: !next });
            deps.announceChange();
          } catch (exc) {
            deps.toast(`Could not undo: ${exc.message}`, { kind: 'error' });
          }
        },
      });
    } catch (exc) {
      deps.toast(`Could not change the day: ${exc.message}`, { kind: 'error' });
    }
  }

  // ---- zoom: the chart shows a window of the fitted axis; the buttons, Ctrl + wheel and + / - change it

  /** The window the chart shows: the zoom window held inside the current axis (the axis grows while today goes on), else the axis. */
  viewAxis() {
    const base = this.axis();
    if (this.zoomDay !== this.day) {
      this.zoomDay = this.day;
      this.zoom = null;
    }
    if (!this.zoom) return base;
    const span = Math.min(this.zoom.end - this.zoom.start, base.end - base.start);
    const start = Math.min(base.end - span, Math.max(base.start, this.zoom.start));
    return isZoomed(base, { start, end: start + span }) ? { start, end: start + span } : base;
  }

  setZoom(view) {
    const base = this.axis();
    this.zoom = view && isZoomed(base, view) ? { start: view.start, end: view.end } : null;
    if (this.dayData) this.renderChart();
  }

  zoomBy(factor, anchorTs) {
    if (!this.dayData) return;
    this.setZoom(zoomWindow(this.axis(), this.viewAxis(), factor, anchorTs));
  }

  panBy(seconds) {
    if (!this.dayData || !this.zoom) return;
    this.setZoom(panWindow(this.axis(), this.viewAxis(), seconds));
  }

  /** The slider: `fraction` (0..1) of the way along the axis. */
  panTo(fraction) {
    if (!this.dayData || !this.zoom) return;
    const base = this.axis();
    const view = this.viewAxis();
    const room = (base.end - base.start) - (view.end - view.start);
    this.setZoom({ start: base.start + room * Math.min(1, Math.max(0, fraction)), end: base.start + room * Math.min(1, Math.max(0, fraction)) + (view.end - view.start) });
  }

  zoomToSelection() {
    if (!this.dayData || !this.selection) return;
    this.setZoom(windowAround(this.axis(), this.selection));
  }

  resetZoom() {
    this.setZoom(null);
  }

  renderZoomControls() {
    const r = this.refs;
    if (!this.dayData || !r.zoomIn) return;
    const base = this.axis();
    const view = this.viewAxis();
    const zoomed = isZoomed(base, view);
    r.zoomReset.hidden = !zoomed;
    r.zoomSel.hidden = !this.selection;
    r.zoomOut.disabled = !zoomed;
    r.zoomIn.disabled = (view.end - view.start) <= MIN_ZOOM_SPAN_S + 1e-6;
    r.zoomInfo.textContent = zoomed ? `${fmtClock(view.start)}–${fmtClock(view.end)}` : '';
    r.panRow.hidden = !zoomed;
    if (zoomed) {
      const room = (base.end - base.start) - (view.end - view.start);
      r.pan.value = String(room > 0 ? Math.round(((view.start - base.start) / room) * 1000) : 0);
    }
  }

  toggleFit() {
    this.zoom = null; // the zoom window is a part of the axis that is going away
    this.fit = !this.fit;
    const b = this.refs.fitBtn;
    b.setAttribute('aria-pressed', this.fit ? 'true' : 'false');
    b.textContent = this.fit ? 'Fit to data' : 'Whole day';
    if (this.dayData) this.renderChart();
  }

  closeExportMenu(focusBack) {
    const r = this.refs;
    if (r.exportMenu) r.exportMenu.remove();
    r.exportMenu = null;
    this.menuOpen = false;
    r.exportBtn.setAttribute('aria-expanded', 'false');
    if (focusBack) r.exportBtn.focus();
  }

  toggleExportMenu() {
    const r = this.refs;
    if (this.menuOpen) return this.closeExportMenu(true);
    const week = weekDaysOf(this.day, this.mondayStart);
    const item = (label, from, to, format) =>
      el('button', { type: 'button', role: 'menuitem', onclick: () => this.exportRange(from, to, format) }, label);
    r.exportMenu = el(
      'div',
      { class: 'menu', role: 'menu', 'aria-label': 'Export' },
      item('This day as CSV', this.day, this.day, 'csv'),
      item('This day as JSON', this.day, this.day, 'json'),
      el('hr', { role: 'separator' }),
      item('This week as CSV', week[0], week[6], 'csv'),
      item('This week as JSON', week[0], week[6], 'json'),
    );
    r.exportMenu.addEventListener('keydown', (e) => {
      const btns = [...r.exportMenu.querySelectorAll('button')];
      const i = btns.indexOf(document.activeElement);
      if (e.key === 'ArrowDown') { e.preventDefault(); btns[(i + 1) % btns.length].focus(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); btns[(i - 1 + btns.length) % btns.length].focus(); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); this.closeExportMenu(true); }
      else if (e.key === 'Tab') this.closeExportMenu(false);
    });
    r.exportWrap.appendChild(r.exportMenu);
    this.menuOpen = true;
    r.exportBtn.setAttribute('aria-expanded', 'true');
    const first = r.exportMenu.querySelector('button');
    if (first) first.focus();
  }

  async exportRange(from, to, format) {
    this.closeExportMenu(true);
    try {
      const name = await deps.downloadFile('/api/export', { from, to, format }, `kiply-${from}${from === to ? '' : `_${to}`}.${format}`);
      deps.toast(`Exported ${name}`, { kind: 'success' });
    } catch (exc) {
      deps.toast(`Export failed: ${exc.message}`, { kind: 'error' });
    }
  }
}

let session = null;

export default {
  id: 'timeline',
  title: 'Timeline',
  /** The shell navigates days with the arrow keys for this view (see app.js dayNavAllowed). */
  dayNav: true,
  async render(container) {
    this.destroy();
    session = new Session(container);
    await session.start();
  },
  destroy() {
    if (session) session.stop();
    session = null;
  },
  /** Called by the shell for the "a" key. */
  assignSelection() {
    return session ? session.assignSelection() : Promise.resolve({ changed: false });
  },
  /** Test hook: the live session (null when not rendered). */
  _session() {
    return session;
  },
};

