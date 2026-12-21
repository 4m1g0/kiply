// Assign view: every recorded activity of a date range as a tree (app -> context -> detail), so that whole
// contexts can be assigned to a work package, remembered as a rule, or ignored as "not work".
//
// The tree comes from GET /api/activities, whose nodes carry the exact `clause` selecting their time. This
// view never builds a clause itself: it collects the clauses of the ticked nodes and hands them to the
// shared assign dialog (webui-a), which owns the picker, persistence options and the Undo toast. The only
// writes made here are the one-click "Accept suggestion" actions, which always show an Undo toast too.
//
// Suggestions (GET /api/suggestions) are listed first; "Accept N suggestions >= 0.8" applies the best
// candidate of every strong suggestion in one confirmed step (grouped per work package, one Undo for all).
// Each accepted suggestion becomes a rule that starts at the Monday of the first day with time it would claim in the viewed range
// (found with POST /api/rules/preview, a read), so accepting a catch-up on last week does not start the rule this Monday and assign
// nothing. The confirmation shows that start day and what each rule assigns, computed exactly as POST /api/assign computes it.
// Suggestions of the user's own suggest-only rules (kind "rule") are listed apart: accepting one assigns exactly its time ranges for
// those days (a day assignment, no new rule), and they are never part of the bulk accept.

import { get, post } from '../api.js';
import {
  addDays, announceChange, assignBodies, badge, clear, confirmDialog, dayString, earliestClaimMonday, el, errorPanel, fmtClock, fmtDay, fmtDuration, loading, mondayOf, navigate,
  openAssignDialog, openBlockDialog, openBranchLinkDialog, postAssignBodies, previewStartDay, state, toast, todayStr, undoBody, weekRange, weekStartOf, weekStartsMonday,
} from '../ui.js';
import { installChartStyles, installStyles, uniqueClauses } from '../charts.js';
import { describeClause } from '../clauses.js';
import { ActivityTree, contextKey, detailKey, filterTree, isGenericCallNode, selectionDescriptors, visibleContextKeys } from '../activity_tree.js';
import { nodeBadge } from '../tree_nodes.js';
import { createProposalsPanel, loadProposals } from '../proposals.js';

// The tree, its rows and its selection are shared with the Day view's "Activities in this range" panel (activity_tree.js); they are
// re-exported because the tests and callers know them here.
export { ActivityTree, contextKey, detailKey, filterTree, isGenericCallNode, nodeBadge, selectionDescriptors, visibleContextKeys };

/** The address without a history entry or a route change (a typed date must not rebuild the view). */
function replaceHash(hash) {
  const history = globalThis.history;
  const loc = globalThis.location;
  if (history && typeof history.replaceState === 'function' && loc) history.replaceState(null, '', `${loc.pathname}${loc.search}${hash}`);
}

/**
 * Injection point for tests. `rangeDelayMs`: a date input fires `change` after every segment the user types, so the range is applied
 * this long after the last edit (or at once on Enter or when focus leaves the two inputs).
 */
export const deps = { get, post, openAssignDialog, openBlockDialog, openBranchLinkDialog, confirmDialog, toast, navigate, announceChange, replaceHash, rangeDelayMs: 600 };

const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
const MIN_DAY = '2000-01-01'; // a date input holds 0002-11-30 after the first digit of the year: that is a half-typed date, not a range

export const DEFAULT_MIN_MINUTES = 2;
export const ACCEPT_THRESHOLD = 0.8;

// ---------------------------------------------------------------------------------------------------
// Pure logic (unit tested in tests/js/view-assign.test.mjs)
// ---------------------------------------------------------------------------------------------------

const num = (v) => (Number.isFinite(v) ? v : 0);

/** The best candidate of a suggestion (highest score) or null. */
export function bestCandidate(s) {
  const list = Array.isArray(s && s.candidates) ? s.candidates.filter((c) => c && c.wp_id) : [];
  if (!list.length) return null;
  return list.slice().sort((a, b) => num(b.score) - num(a.score))[0];
}

/**
 * Context suggestions (not calendar blocks), best score first; `acceptable` are those at or above the threshold. `fromRules` are the
 * suggestions of suggest-only rules (kind "rule", with the exact `ranges` to assign), largest first: never in the bulk accept.
 */
export function splitSuggestions(resp, threshold = ACCEPT_THRESHOLD) {
  const all = ((resp && resp.suggestions) || []).filter((s) => s && s.kind !== 'block' && s.kind !== 'rule' && s.clause && Object.keys(s.clause).length);
  const scored = all.map((s) => ({ s, cand: bestCandidate(s) })).filter((x) => x.cand).sort((a, b) => num(b.cand.score) - num(a.cand.score) || num(b.s.seconds) - num(a.s.seconds));
  return {
    acceptable: scored.filter((x) => num(x.cand.score) >= threshold),
    others: scored.filter((x) => num(x.cand.score) < threshold),
    fromRules: ((resp && resp.suggestions) || [])
      .filter((s) => s && s.kind === 'rule' && Array.isArray(s.ranges) && s.ranges.length)
      .map((s) => ({ s, cand: bestCandidate(s) }))
      .filter((x) => x.cand)
      .sort((a, b) => num(b.s.seconds) - num(a.s.seconds)),
    blocks: ((resp && resp.suggestions) || [])
      .filter((s) => s && s.kind === 'block' && Number.isFinite(s.start) && Number.isFinite(s.end) && s.end > s.start)
      .map((s) => ({ start: s.start, end: s.end, title: String(s.title || s.label || 'Calendar event').slice(0, 120) })),
  };
}

/** One group per work package: bulk accept makes one request (and one rule) per work package. */
export function groupByWp(items) {
  const by = new Map();
  for (const { s, cand } of items) {
    const g = by.get(cand.wp_id) || { wp_id: cand.wp_id, wp_key: cand.wp_key || null, subject: cand.subject || '', clauses: [], labels: [], seconds: 0 };
    g.clauses.push(s.clause);
    g.labels.push(s.label || describeClause(s.clause));
    g.seconds += num(s.seconds);
    by.set(cand.wp_id, g);
  }
  return [...by.values()].map((g) => ({ ...g, clauses: uniqueClauses(g.clauses) }));
}

const acceptAllLabel = (n) => `Accept ${n} suggestion${n === 1 ? '' : 's'} ≥ ${ACCEPT_THRESHOLD}`;

export const wpText = (c) => `${c.wp_key || `#${c.wp_id}`}${c.subject ? ` ${c.subject}` : ''}`;

/**
 * Body of POST /api/assign for accepting a suggestion group: a persistent rule from `appliesFrom` (see startPlan). Without one the
 * rule starts at the Monday of the START of the viewed range, which cannot leave out any of the time the suggestion counted.
 */
export function acceptBody(group, range, appliesFrom = mondayOf(range.from)) {
  return {
    clauses: group.clauses,
    action: 'assign',
    wp: { id: group.wp_id },
    persist: true,
    applies_from: appliesFrom,
    activity_id: null,
    comment: null,
    scope: { from: range.from, to: range.to },
  };
}

/** Most explicit ranges one POST /api/assign takes (api.MAX_RANGES in the daemon). */
export const MAX_RANGES_PER_CALL = 1000;

/**
 * The calls that accept a suggest-only rule's suggestion: exactly its time ranges go to the candidate (day assignments, no rule), in runs
 * of at most MAX_RANGES_PER_CALL.
 */
export function ruleAcceptBodies(s, cand, max = MAX_RANGES_PER_CALL) {
  const ranges = (s.ranges || []).filter((r) => r && Number.isFinite(r.start) && Number.isFinite(r.end) && r.end > r.start)
    .map((r) => ({ start: r.start, end: r.end, track: r.track || 'any' }));
  const bodies = [];
  for (let i = 0; i < ranges.length; i += max) {
    bodies.push({ action: 'assign', wp: { id: cand.wp_id }, persist: false, ranges: ranges.slice(i, i + max), activity_id: null, comment: null });
  }
  return bodies;
}

/** The calls that accept a group: acceptBody cut into runs of at most 20 clauses, the most one POST /api/assign takes (see assignBodies). */
export function acceptBodies(group, range, appliesFrom) {
  return assignBodies(acceptBody(group, range, appliesFrom));
}

/**
 * Where an accepted rule starts and what it assigns, from POST /api/rules/preview asked over [Monday of range.from, today] with no
 * start day. The rule starts at the Monday of the earliest day of the viewed range it would claim (the whole suggestion total lies
 * in the range, so nothing is left out); with no claimed day in the range it keeps the narrow start, the Monday of range.to.
 * `seconds` adds up the preview from that start to today, which is what POST /api/assign reports as `affected_s`.
 */
export function startPlan(preview, range) {
  const earliest = earliestClaimMonday(preview, range);
  const appliesFrom = earliest || mondayOf(range.to);
  let ms = 0;
  for (const [d, s] of Object.entries((preview && preview.days) || {})) {
    if (/^\d{4}-\d{2}-\d{2}$/.test(d) && d >= appliesFrom && Number(s) > 0) ms += Math.round(Number(s) * 1000);
  }
  return { appliesFrom, kind: earliest ? 'earliest' : 'none', seconds: ms / 1000 };
}

/** The impact could not be computed: start at the Monday of the START of the range, so nothing the suggestion counted is left out. */
export function unknownPlan(range) {
  return { appliesFrom: mondayOf(range.from), kind: 'unknown', seconds: null };
}

/** "Mon 23 Nov", or "Mon 23 Nov to Mon 30 Nov" when the rules do not all start on the same day. */
export function startSpan(plans) {
  const days = [...new Set(plans.map((p) => p.appliesFrom))].sort();
  return days.length === 1 ? fmtDay(days[0]) : `${fmtDay(days[0])} to ${fmtDay(days[days.length - 1])}`;
}

function planText(plan) {
  const start = `Rule from ${fmtDay(plan.appliesFrom)}`;
  if (plan.seconds === null) return `${start}; impact unavailable.`;
  return plan.seconds > 0 ? `${start}: assigns ${fmtDuration(plan.seconds)} now.` : `${start}: no recorded time to assign yet.`;
}

export function rangeLabel(range) {
  return range.from === range.to ? fmtDay(range.from, { year: true }) : `${fmtDay(range.from)} – ${fmtDay(range.to, { year: true })}`;
}

/**
 * Preset ranges of the picker; all end today (the day being recorded) except "Last week", the whole week before this one. Weeks
 * start on Monday, or on Sunday when `mondayStart` is false (ui.week_starts_monday; default: the setting as last read).
 */
export function presetRanges(today = todayStr(), mondayStart = undefined) {
  return [
    { id: 'today', label: 'Today', from: today, to: today },
    { id: 'week', label: 'This week', ...weekRange(today, today, mondayStart) },
    { id: 'lastweek', label: 'Last week', ...weekRange(addDays(weekStartOf(today, mondayStart), -7), today, mondayStart) },
    { id: '7', label: 'Last 7 days', from: addDays(today, -6), to: today },
    { id: '30', label: 'Last 30 days', from: addDays(today, -29), to: today },
  ];
}

// ---------------------------------------------------------------------------------------------------
// Styles
// ---------------------------------------------------------------------------------------------------

const CSS = `
.as-root{display:flex;flex-direction:column;gap:16px;min-width:0}
.as-root .card,.as-root .card + .card{margin-top:0}
.as-ranges{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.as-ranges input[type=date]{width:auto}
.as-filters{display:flex;flex-wrap:wrap;align-items:center;gap:10px 18px}
.as-filters label{display:inline-flex;align-items:center;gap:8px}
.as-filters input[type=search]{width:240px;max-width:100%}
.as-filters input[type=range]{width:150px;min-height:0;padding:0;accent-color:var(--primary)}
.as-min{font-variant-numeric:tabular-nums;min-width:4.5em}
.as-sug{display:grid;grid-template-columns:1fr auto;gap:2px 12px;padding:8px 4px;border-top:1px solid var(--hair);align-items:center}
.as-sug:first-child{border-top:0}
.as-sug-main{min-width:0}
.as-sug-actions{display:flex;gap:6px;align-items:center}
.as-score{font-variant-numeric:tabular-nums}
@media (max-width:640px){.as-sug{grid-template-columns:1fr}}
`;

// ---------------------------------------------------------------------------------------------------
// The view
// ---------------------------------------------------------------------------------------------------

/** Filters survive navigation inside the view (changing the range re-renders the whole view). */
const filters = { unassignedOnly: false, search: '', minMinutes: DEFAULT_MIN_MINUTES };

class Session {
  constructor(container) {
    this.root = container;
    this.destroyed = false;
    this.range = state.range && state.range.from ? { ...state.range } : weekRange(todayStr(), todayStr());
    this.sugg = { acceptable: [], others: [], blocks: [] };
    this.seq = 0;
    this.searchTimer = null;
    this.rangeTimer = null;
    this.changeTimer = null;
    this.onChanged = () => {
      clearTimeout(this.changeTimer);
      this.changeTimer = setTimeout(() => this.load({ quiet: true }), 120);
    };
  }

  // the tree component owns the data and the ticks; these keep the names the view and its tests use
  get tree() {
    return this.activityTree.tree;
  }

  get selected() {
    return this.activityTree.selected;
  }

  set selected(value) {
    this.activityTree.selected = value;
  }

  get opened() {
    return this.activityTree.opened;
  }

  set opened(value) {
    this.activityTree.opened = value;
  }

  set closedGroups(value) {
    this.activityTree.closedGroups = value;
  }

  async start() {
    installChartStyles();
    installStyles('assign', CSS);
    this.mondayStart = await weekStartsMonday(); // the presets' weeks (read again after the settings are saved)
    this.build();
    document.addEventListener('kiply:changed', this.onChanged);
    await this.load({ first: true });
  }

  stop() {
    this.destroyed = true;
    this.seq += 1;
    clearTimeout(this.searchTimer);
    clearTimeout(this.rangeTimer);
    clearTimeout(this.changeTimer);
    document.removeEventListener('kiply:changed', this.onChanged);
  }

  // ---- data

  async load({ first = false, quiet = false } = {}) {
    const mine = ++this.seq;
    const q = { from: this.range.from, to: this.range.to };
    try {
      const [tree, sugg, claude] = await Promise.all([
        deps.get('/api/activities', q),
        deps.get('/api/suggestions', q).catch(() => ({ suggestions: [] })), // suggestions are a convenience, never a blocker
        loadProposals(deps.get), // so are Claude's proposals (Settings, Claude): an empty answer when there are none
      ]);
      if (this.destroyed || mine !== this.seq) return;
      this.sugg = splitSuggestions(sugg);
      clear(this.statusBox);
      this.content.hidden = false;
      this.renderSuggestions();
      this.proposals.setProposals(claude);
      this.activityTree.setTree(tree); // sorts, forgets the ticks of rows that no longer exist, and draws

    } catch (exc) {
      if (this.destroyed || mine !== this.seq) return;
      if (this.content.hidden) clear(this.statusBox).appendChild(errorPanel(exc, () => this.load({ first: true })));
      else if (!quiet || first) deps.toast(`Could not refresh: ${exc.message}`, { kind: 'error' });
    }
  }

  // ---- skeleton

  build() {
    const r = (this.refs = {});
    r.sub = el('p', { class: 'view-sub' });
    const today = todayStr();
    r.presets = el('div', { class: 'seg', role: 'group', 'aria-label': 'Date range' });
    r.from = el('input', { type: 'date', 'aria-label': 'From date', value: this.range.from, max: today });
    r.to = el('input', { type: 'date', 'aria-label': 'To date', value: this.range.to, max: today });
    // Typing a date fires `change` per segment: wait for a pause (Enter or leaving the pair of inputs apply at once), and update the
    // view in place so that the input being typed in is not replaced (a navigation rebuilds the view and focus falls to <body>).
    for (const input of [r.from, r.to]) {
      input.addEventListener('change', () => {
        clearTimeout(this.rangeTimer);
        this.rangeTimer = setTimeout(() => this.applyRange(), deps.rangeDelayMs);
      });
      input.addEventListener('keydown', (e) => { if (e.key === 'Enter') this.applyRange({ done: true }); });
      input.addEventListener('blur', (e) => this.applyRange({ done: e.relatedTarget !== r.from && e.relatedTarget !== r.to }));
    }
    const head = el(
      'div',
      { class: 'view-head' },
      el('div', null, el('h1', { tabindex: '-1' }, 'Assign'), r.sub),
      el('div', { class: 'as-ranges' }, r.presets, r.from, el('span', { class: 'muted' }, 'to'), r.to),
    );

    r.suggest = el('section', { class: 'card', 'aria-label': 'Suggestions', hidden: true });
    this.proposals = createProposalsPanel({ onChanged: () => this.onChanged() });
    // filters
    r.unassigned = el('input', { type: 'checkbox', id: 'as-unassigned', checked: filters.unassignedOnly, onchange: (e) => { filters.unassignedOnly = e.target.checked; this.activityTree.render(); } });
    r.search = el('input', { type: 'search', 'aria-label': 'Search activities', placeholder: 'Search by name…', value: filters.search });
    r.search.addEventListener('input', () => {
      clearTimeout(this.searchTimer);
      this.searchTimer = setTimeout(() => {
        filters.search = r.search.value;
        this.activityTree.render();
      }, 150);
    });
    r.minOut = el('output', { class: 'as-min', for: 'as-min' });
    r.min = el('input', { type: 'range', id: 'as-min', min: '0', max: '60', step: '1', value: String(filters.minMinutes), 'aria-label': 'Hide activities shorter than' });
    r.min.addEventListener('input', () => {
      filters.minMinutes = Number(r.min.value);
      this.syncMin();
      this.activityTree.render();
    });
    r.selectVisible = el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.activityTree.selectVisible() }, 'Select visible');
    r.clearSel = el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => this.activityTree.clearSelection() }, 'Clear selection');
    r.expandAll = el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => this.activityTree.expandAll(true) }, 'Expand all');
    r.collapseAll = el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => this.activityTree.expandAll(false) }, 'Collapse all');
    r.filtersCard = el(
      'section',
      { class: 'card', 'aria-label': 'Filters' },
      el(
        'div',
        { class: 'as-filters' },
        el('label', { for: 'as-unassigned' }, r.unassigned, 'Unassigned only'),
        r.search,
        el('label', { for: 'as-min' }, 'Hide shorter than', r.min, r.minOut),
        el('span', { class: 'row gap' }, r.selectVisible, r.clearSel, r.expandAll, r.collapseAll),
      ),
      (r.summary = el('p', { class: 'muted small', style: { margin: '10px 0 0' }, role: 'status' })),
    );
    r.tree = el('section', { class: 'card', 'aria-label': 'Activities' });
    this.activityTree = new ActivityTree(r.tree, {
      filter: () => ({ unassignedOnly: filters.unassignedOnly, search: filters.search, minSeconds: filters.minMinutes * 60 }),
      onChange: () => this.renderBar(),
      onBranchLink: (link, node) => this.linkBranch(link, { seconds: node.seconds }),
      onRender: ({ filtered, total, shown }) => {
        r.summary.textContent = `${shown} context${shown === 1 ? '' : 's'} shown${filtered.hiddenShort ? `, ${filtered.hiddenShort} hidden because they are shorter than ${filters.minMinutes} min` : ''}. ${fmtDuration(total)} recorded in this range.`;
      },
    });
    r.bar = el('div', { class: 'sticky-bar', role: 'region', 'aria-label': 'Selection actions', hidden: true });
    this.content = el('div', { class: 'as-root', hidden: true });
    this.content.append(this.proposals.node, r.suggest, r.filtersCard, r.tree, r.bar);
    this.statusBox = el('div', { 'aria-live': 'polite' }, loading('Loading activities…'));
    clear(this.root);
    this.root.append(head, this.statusBox, this.content);
    this.syncMin();
    this.renderRange();
  }

  syncMin() {
    const m = filters.minMinutes;
    this.refs.minOut.textContent = m === 0 ? 'show all' : `${m} min`;
  }

  setRange(from, to) {
    if (!DAY_RE.test(from) || !DAY_RE.test(to)) return;
    const a = from <= to ? from : to;
    const b = from <= to ? to : from;
    deps.navigate(`#/assign?from=${a}&to=${b}`);
  }

  /**
   * Apply what the date inputs hold, in place. A reversed pair is only put in order when the user is `done` (Enter, or focus left
   * both inputs): while the user types a later From the old To is still there, and swapping would replace what he is typing.
   */
  applyRange({ done = false } = {}) {
    clearTimeout(this.rangeTimer);
    if (this.destroyed) return;
    const r = this.refs;
    let a = r.from.value;
    let b = r.to.value;
    if (!DAY_RE.test(a) || !DAY_RE.test(b) || a < MIN_DAY || b < MIN_DAY) return;
    if (a > b) {
      if (!done) return;
      [a, b] = [b, a];
      r.from.value = a;
      r.to.value = b;
    }
    if (a === this.range.from && b === this.range.to) return;
    this.range = { from: a, to: b };
    state.range = { ...this.range };
    deps.replaceHash(`#/assign?from=${a}&to=${b}`);
    // what the old range showed no longer applies (a navigation used to start from scratch too)
    this.activityTree.reset();
    this.renderRange();
    this.content.hidden = true;
    clear(this.statusBox).appendChild(loading('Loading activities…'));
    this.load({ first: true });
  }

  renderRange() {
    const r = this.refs;
    clear(r.presets);
    for (const p of presetRanges(todayStr(), this.mondayStart)) {
      const on = p.from === this.range.from && p.to === this.range.to;
      r.presets.appendChild(el('button', { type: 'button', 'aria-pressed': on ? 'true' : 'false', onclick: () => this.setRange(p.from, p.to) }, p.label));
    }
    r.sub.textContent = `${rangeLabel(this.range)}. Tick what you want to assign, then use the action bar.`;
  }

  // ---- rendering

  renderSuggestions() {
    const box = this.refs.suggest;
    clear(box);
    const { acceptable, others, blocks, fromRules = [] } = this.sugg;
    box.hidden = !(acceptable.length || others.length || blocks.length || fromRules.length);
    if (box.hidden) return;
    const head = el('div', { class: 'card-head' }, el('h3', null, 'Suggestions'));
    this.refs.acceptAll = null;
    if (acceptable.length) {
      this.refs.acceptAll = el('button', { type: 'button', class: 'btn btn-primary', onclick: () => this.acceptAll() }, acceptAllLabel(acceptable.length));
      head.appendChild(this.refs.acceptAll);
    }
    box.appendChild(head);
    box.appendChild(el('p', { class: 'muted small' }, 'Suggestions come from branch names, commits, open pages and earlier assignments. Nothing is applied until you accept it, and every accept can be undone.'));
    const row = ({ s, cand }) => {
      const reasons = (cand.reasons || []).slice(0, 2).join(' · ');
      return el(
        'div',
        { class: 'as-sug' },
        el(
          'div',
          { class: 'as-sug-main' },
          el('div', { class: 'row gap' }, el('strong', { class: 'break' }, s.label || describeClause(s.clause)), el('span', { class: 'muted nowrap' }, fmtDuration(s.seconds)), s.strong ? badge('strong', 'ok') : null),
          el('div', { class: 'break' }, '→ ', wpText(cand), ' ', el('span', { class: 'muted as-score' }, `score ${num(cand.score).toFixed(2)}`)),
          reasons ? el('div', { class: 'muted small break' }, reasons) : null,
        ),
        el(
          'div',
          { class: 'as-sug-actions' },
          el('button', { type: 'button', class: 'btn btn-small btn-primary', onclick: () => this.acceptOne({ s, cand }) }, 'Accept'),
          el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.chooseFor({ s, cand }) }, 'Choose…'),
          this.linkButton(s, cand),
        ),
      );
    };
    if (fromRules.length) {
      box.appendChild(el('h4', { style: { margin: '4px 0' } }, 'From your suggest-only rules'));
      fromRules.forEach((x) => box.appendChild(this.ruleRow(x)));
    }
    acceptable.forEach((x) => box.appendChild(row(x)));
    if (others.length) {
      const more = el('details', null, el('summary', { class: 'muted', style: { cursor: 'pointer', margin: '8px 0' } }, `${others.length} weaker suggestion${others.length === 1 ? '' : 's'} (below ${ACCEPT_THRESHOLD})`));
      others.forEach((x) => more.appendChild(row(x)));
      box.appendChild(more);
    }
    if (blocks.length) {
      box.appendChild(el('h4', { style: { margin: '12px 0 4px' } }, 'Calendar events over untracked time'));
      for (const b of blocks) {
        box.appendChild(
          el(
            'div',
            { class: 'as-sug' },
            el('div', { class: 'as-sug-main' }, el('strong', { class: 'break' }, b.title), ' ', el('span', { class: 'muted' }, `${fmtDay(dayString(new Date(b.start * 1000)))} ${fmtClock(b.start)}–${fmtClock(b.end)}`)),
            el('div', { class: 'as-sug-actions' }, el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.addBlock(b) }, 'Add as block…')),
          ),
        );
      }
    }
  }

  /** A suggestion of a suggest-only rule: Accept assigns exactly its time (no rule is made); Choose… opens the dialog on that time. */
  ruleRow({ s, cand }) {
    const days = Object.keys(s.days || {}).sort();
    const when = days.length ? (days.length === 1 ? fmtDay(days[0]) : `${days.length} days, ${fmtDay(days[0])} to ${fmtDay(days[days.length - 1])}`) : '';
    return el(
      'div',
      { class: 'as-sug' },
      el(
        'div',
        { class: 'as-sug-main' },
        el('div', { class: 'row gap' }, el('strong', { class: 'break' }, s.label || describeClause(s.clause)), el('span', { class: 'muted nowrap' }, fmtDuration(s.seconds)), when ? el('span', { class: 'muted small' }, when) : null),
        el('div', { class: 'break' }, '→ ', wpText(cand)),
        el('div', { class: 'muted small break' }, `Rule "${s.rule_name || `#${s.rule_id}`}" suggests it; nothing is assigned until you accept.`),
      ),
      el(
        'div',
        { class: 'as-sug-actions' },
        el('button', { type: 'button', class: 'btn btn-small btn-primary', onclick: () => this.acceptRuleSuggestion({ s, cand }) }, 'Accept'),
        el('button', { type: 'button', class: 'btn btn-small', onclick: () => this.chooseForRule({ s, cand }) }, 'Choose…'),
        this.linkButton(s, cand),
      ),
    );
  }

  linkButton(s, cand) {
    const link = s && s.branch_link;
    if (!link || !link.branch) return null;
    return el('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Link branch ${link.branch} to a work package`, onclick: () => this.linkBranch(link, { seconds: s.seconds, candidates: [cand] }) }, 'Link branch…');
  }

  renderBar() {
    const bar = this.refs.bar;
    clear(bar);
    const sel = selectionDescriptors(this.tree, this.selected);
    bar.hidden = sel.descriptors.length === 0;
    if (bar.hidden) return;
    const info = el('div', { class: 'stack-tight' }, el('strong', null, `${sel.descriptors.length} selected · ${fmtDuration(sel.seconds)}${sel.unassigned ? ` (${fmtDuration(sel.unassigned)} unassigned)` : ''}`));
    if (sel.generic) info.appendChild(el('span', { class: 'muted small' }, 'Includes the generic "Call" meeting: it will not be remembered as a rule unless you switch that on.'));
    bar.appendChild(info);
    bar.appendChild(
      el(
        'div',
        { class: 'row gap' },
        el('button', { type: 'button', class: 'btn btn-primary', onclick: () => this.assignSelection() }, 'Assign to work package…'),
        el('button', { type: 'button', class: 'btn', onclick: () => this.assignSelection({ action: 'ignore' }) }, 'Ignore selected as not work…'),
        el('button', { type: 'button', class: 'btn btn-quiet', onclick: () => this.activityTree.clearSelection() }, 'Clear'),
      ),
    );
  }

  // ---- actions

  /** The shell calls this for the "a" key. */
  async assignSelection(extra = {}) {
    const sel = selectionDescriptors(this.tree, this.selected);
    if (!sel.descriptors.length) {
      deps.toast('Tick some rows first, then press a.', { kind: 'info' });
      return { changed: false };
    }
    const label = sel.descriptors.length === 1 ? sel.descriptors[0].label : `${sel.descriptors.length} activities`;
    const defaults = { persist: !sel.generic, ...extra };
    const res = await deps.openAssignDialog({ clauses: sel.descriptors, ranges: null, label, seconds: Math.round(sel.seconds), defaults, scope: { from: this.range.from, to: this.range.to } });
    if (res && res.changed && !this.destroyed) {
      this.selected = new Set();
      await this.load({ quiet: true });
    }
    return res;
  }

  chooseFor({ s, cand }) {
    return deps
      .openAssignDialog({
        clauses: [{ clause: s.clause, label: s.label || describeClause(s.clause), seconds: Math.round(num(s.seconds)), checked: true }],
        ranges: null,
        label: s.label || describeClause(s.clause),
        seconds: Math.round(num(s.seconds)),
        defaults: { persist: true, wp: cand },
        scope: { from: this.range.from, to: this.range.to },
      })
      .then((res) => {
        if (res && res.changed && !this.destroyed) return this.load({ quiet: true });
        return undefined;
      });
  }

  async linkBranch(link, { seconds = 0, candidates = null } = {}) {
    const res = await deps.openBranchLinkDialog(link, { seconds: Math.round(num(seconds)), candidates });
    if (res && res.changed && !this.destroyed) await this.load({ quiet: true });
    return res;
  }

  /** Accept a suggest-only rule's suggestion: its exact time ranges go to the candidate, with one Undo for all the calls. */
  async acceptRuleSuggestion({ s, cand }) {
    if (this.planning) return;
    const bodies = ruleAcceptBodies(s, cand);
    if (!bodies.length) return;
    this.planning = true;
    try {
      const { responses, error } = await postAssignBodies(bodies, deps.post);
      if (error) {
        if (responses.length) deps.toast(`Stopped after ${responses.length} of ${bodies.length}: ${error.message}`, { kind: 'error', actionLabel: 'Undo those', onAction: () => this.undoAll(responses) });
        else deps.toast(`Could not apply: ${error.message}`, { kind: 'error' });
        deps.announceChange();
        return;
      }
      deps.announceChange();
      const seconds = responses.reduce((a, r) => a + num(r && r.affected_s), 0);
      deps.toast(`${fmtDuration(seconds || s.seconds)} assigned to ${wpText(cand)}.`, { kind: 'success', actionLabel: 'Undo', onAction: () => this.undoAll(responses) });
    } finally {
      this.planning = false;
    }
  }

  chooseForRule({ s, cand }) {
    return deps
      .openAssignDialog({
        clauses: [{ clause: s.clause, label: s.label || describeClause(s.clause), seconds: Math.round(num(s.seconds)), checked: true }],
        ranges: s.ranges,
        label: s.label || describeClause(s.clause),
        seconds: Math.round(num(s.seconds)),
        defaults: { persist: false, wp: cand },
        scope: { from: this.range.from, to: this.range.to },
      })
      .then((res) => {
        if (res && res.changed && !this.destroyed) return this.load({ quiet: true });
        return undefined;
      });
  }

  async addBlock(b) {
    const res = await deps.openBlockDialog({ start: b.start, end: b.end });
    if (res && res.changed && !this.destroyed) await this.load({ quiet: true });
  }

  async undoAll(responses) {
    try {
      await deps.post('/api/assign/undo', undoBody(responses)); // one transaction: the calls of a chunked group share a rule
      deps.announceChange();
      deps.toast('Undone. Those suggestions are back to unassigned.', { kind: 'success' });
    } catch (exc) {
      deps.toast(`Could not undo: ${exc.message}`, { kind: 'error' });
    }
  }

  /** Where the rule of one group would start and what it would assign: a read (POST /api/rules/preview), nothing is written. */
  async planGroup(group) {
    const today = todayStr();
    try {
      const preview = await deps.post('/api/rules/preview', { clauses: group.clauses, action: 'assign', wp: { id: group.wp_id }, applies_from: null, from: previewStartDay(this.range.from, today), to: today });
      return { group, ...startPlan(preview, this.range) };
    } catch {
      return { group, ...unknownPlan(this.range) }; // an older daemon, or a hiccup: the dialog says the impact is unavailable
    }
  }

  async planGroups(groups) {
    const plans = [];
    for (const g of groups) plans.push(await this.planGroup(g));
    return plans;
  }

  async applyGroups(plans) {
    // one call per work package, or several when a package has more clauses than one call takes
    const bodies = plans.flatMap((p) => acceptBodies(p.group, this.range, p.appliesFrom));
    const { responses, error } = await postAssignBodies(bodies, deps.post);
    if (error) {
      if (responses.length) {
        deps.toast(`Stopped after ${responses.length} of ${bodies.length}: ${error.message}`, { kind: 'error', actionLabel: 'Undo those', onAction: () => this.undoAll(responses) });
      } else deps.toast(`Could not apply: ${error.message}`, { kind: 'error' });
      deps.announceChange();
      return false;
    }
    deps.announceChange();
    const seconds = responses.reduce((a, r) => a + num(r && r.affected_s), 0);
    deps.toast(`${seconds ? fmtDuration(seconds) : 'Time'} assigned by ${responses.reduce((a, r) => a + ((r && r.created_rule_ids) || []).length, 0) || plans.length} rule(s) starting ${startSpan(plans)}.`, {
      kind: 'success',
      actionLabel: 'Undo',
      onAction: () => this.undoAll(responses),
    });
    if (responses.some((r) => ((r && r.warnings) || []).includes('out_of_scope'))) {
      deps.toast('A work package is outside the allowed scope. It is assigned, but pushing it will be blocked.', { kind: 'info', timeoutMs: 9000 });
    }
    return true;
  }

  async acceptOne({ s, cand }) {
    if (this.planning) return;
    this.planning = true;
    try {
      const plans = await this.planGroups(groupByWp([{ s, cand }]));
      if (!this.destroyed) await this.applyGroups(plans);
    } finally {
      this.planning = false;
    }
  }

  async acceptAll() {
    const items = this.sugg.acceptable;
    if (!items.length || this.planning) return;
    this.planning = true;
    const button = this.refs.acceptAll;
    if (button) {
      button.disabled = true;
      button.textContent = 'Calculating impact…';
    }
    let plans;
    try {
      plans = await this.planGroups(groupByWp(items));
    } finally {
      this.planning = false;
      if (button) {
        button.disabled = false;
        button.textContent = acceptAllLabel(items.length);
      }
    }
    if (this.destroyed) return;
    const unknown = plans.filter((p) => p.seconds === null).length;
    const total = plans.reduce((a, p) => a + (p.seconds || 0), 0);
    const body = el(
      'div',
      { class: 'stack-tight' },
      el('p', null, `These ${items.length} suggestion${items.length === 1 ? '' : 's'} score at least ${ACCEPT_THRESHOLD}. Each becomes a rule that starts on the Monday of the first week with matching time, and you can undo all of them right after.`),
      el('ul', null, plans.map((p) => el('li', { class: 'break' }, `${wpText(p.group)}: ${p.group.labels.join(', ')} (${fmtDuration(p.group.seconds)}). ${planText(p)}`))),
      el('p', { class: 'strong' }, unknown === plans.length
        ? 'The impact could not be calculated. The rules start on the Monday of the first viewed week, so none of the suggested time is left out.'
        : `Together they assign ${fmtDuration(total)} of recorded, unpushed time now${unknown ? `; the impact of ${unknown} rule${unknown === 1 ? '' : 's'} is unavailable` : ''}.`),
    );
    const ok = await deps.confirmDialog({ title: `Accept ${items.length} suggestion${items.length === 1 ? '' : 's'}?`, body, confirmLabel: 'Accept all' });
    if (ok && !this.destroyed) await this.applyGroups(plans);
  }
}

let session = null;

export default {
  id: 'assign',
  title: 'Assign',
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
  _session() {
    return session;
  },
};

export const _filters = filters;
