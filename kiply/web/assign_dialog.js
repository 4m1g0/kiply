// The assign dialog (and the manual block dialog). Loaded on demand by ui.js.
//
// Assigning is never a write to OpenProject: it stores a work-package id in a rule or a manual
// assignment. The dialog still shows the impact of a rule before it is created and always offers Undo.

import { get, post, del, ApiError } from './api.js';
import { createWpPicker, normalizeWp, wpTitle } from './wp_picker.js';
import { describeClause, describeCondition, clauseNodes, matcherOf } from './clauses.js';
import {
  el, clear, icon, field, uid, openDialog, toast, state, announceChange, fmtDuration, fmtClock, fmtDay, fmtDateTime, todayStr,
  addDays, mondayOf, shortText, statusMark, loading, badge, isolate, lockedBlockText, earliestClaimMonday, previewStartDay,
  assignBodies, postAssignBodies, undoBody,
} from './ui.js';

const PRESELECT_SHARE = 0.15; // a context is ticked by default when it makes up at least 15 % of the selection
const COMMENT_MAX = 255;
// Mirror of pushplan._SPANISH_STOPWORDS (tests/test_web_static.py fails when the two lists drift apart).
export const SPANISH_STOPWORDS = new Set(('al arreglar cambios como con correccion cuando de del desde donde durante el en entre es esta este fue ha hasta hay la las llamada lo los muy nos para pero '
  + 'por porque proyecto pruebas que reunion revision se sin sobre su sus tambien tarea todo todos trabajo un una y ya').split(' '));

/** Same heuristic as the daemon (SPEC 8.2): a non-ASCII letter, or at least two Spanish stopwords. The daemon decides at push time. */
export function looksNonEnglish(text) {
  const t = String(text || '');
  if (/[^\x00-\x7f]/.test(t) && /\p{L}/u.test(t.replace(/[\x00-\x7f]/g, ''))) return true;
  const words = t.toLowerCase().match(/[a-z]+/g) || [];
  return words.filter((w) => SPANISH_STOPWORDS.has(w)).length >= 2;
}

function normalizeItems(clauses, ranges, total) {
  const items = (clauses || []).map((c) => {
    const descriptor = c && typeof c.clause === 'object' && c.clause !== null;
    const clause = descriptor ? c.clause : c;
    return {
      clause,
      ruleClause: descriptor && c.ruleClause && typeof c.ruleClause === 'object' ? c.ruleClause : null,
      label: descriptor && c.label ? c.label : describeClause(clause),
      seconds: descriptor && Number.isFinite(c.seconds) ? c.seconds : null,
      checked: descriptor && typeof c.checked === 'boolean' ? c.checked : null,
    };
  });
  const sum = items.reduce((a, i) => a + (i.seconds || 0), 0) || total || 0;
  for (const it of items) {
    if (it.checked === null) it.checked = ranges && it.seconds !== null && sum > 0 ? it.seconds / sum >= PRESELECT_SHARE : true;
  }
  if (ranges && items.length && !items.some((i) => i.checked)) {
    const top = items.reduce((a, b) => ((b.seconds || 0) > (a.seconds || 0) ? b : a));
    top.checked = true;
  }
  return items;
}

async function loadActivities(wpId) {
  try {
    const r = await get('/api/op/activities', { wp_id: wpId });
    return r.activities || [];
  } catch {
    return null; // unreachable or unknown: the dialog falls back to "decided when pushing"
  }
}

/**
 * What the toast after "Assign" or "Ignore" says. The daemon reports how much time the change really touched (`affected_s`): a
 * rule that starts after the ticked time touches none of it, and saying "15m ignored" then would be false.
 */
export function resultMessage(r, { action, wp, seconds }) {
  const affected = Number.isFinite(r?.affected_s) ? r.affected_s : null;
  const rule = (r?.created_rule_ids || []).length > 0;
  if (affected === 0 && rule) {
    return 'A rule was saved, but it covers none of the time you ticked. Choose "All history" or an earlier date to include it.';
  }
  if (affected === 0) return 'No recorded time matched, so nothing was changed.';
  const target = action === 'ignore' ? 'ignored' : `assigned to ${wp ? isolate(wpTitle(wp)) : 'the work package'}`;
  const amount = affected && affected > 0 ? affected : seconds;
  return `${amount ? fmtDuration(amount) : 'Time'} ${target}.${rule ? ' A rule will keep doing this.' : ''}`;
}

/** One response standing for the calls of a chunked assign, as far as the result toast is concerned. */
function mergeResponses(responses) {
  if (responses.length === 1) return responses[0];
  const all = (key) => responses.flatMap((r) => (Array.isArray(r && r[key]) ? r[key] : []));
  const seen = responses.map((r) => r && r.affected_s).filter(Number.isFinite);
  return {
    created_rule_ids: all('created_rule_ids'),
    created_manual_ids: all('created_manual_ids'),
    warnings: [...new Set(all('warnings'))],
    affected_s: seen.length ? seen.reduce((a, b) => a + b, 0) : undefined,
  };
}

/** The clause sent for a ticked context: the stable "rule clause" for a permanent rule when the daemon proposed one, else the exact one. */
export function clauseFor(item, persist) {
  return persist && item.ruleClause ? item.ruleClause : item.clause;
}

/** One clause holds every condition of the other (same operator and value, text compared without case). */
function clauseContains(general, specific) {
  return Object.entries(general || {}).every(([facet, m]) => {
    if (!specific || !(facet in specific)) return false;
    const a = matcherOf(m);
    const b = matcherOf(specific[facet]);
    return a.op === b.op && a.value.toLowerCase() === b.value.toLowerCase();
  });
}

/** True when the suggestion's clause and the selected clause select overlapping time: one extends the other. */
export function clausesRelated(a, b) {
  return clauseContains(a, b) || clauseContains(b, a);
}

/**
 * The candidates the picker's Suggestions tab lists for the selected contexts, best score first. A suggestion's default clause
 * may carry extra conditions (a VS Code suggestion keeps the branch that names the work package, SPEC 7.7) while the selected
 * context is the plain `{app, project}` clause: an exact comparison would drop exactly the strongest candidates, so any
 * suggestion whose clause extends or is extended by a selected one counts. Without any such suggestion, the ones of the same app.
 */
export function suggestionCandidates(suggestions, items, limit = 12) {
  const matches = (suggestions || []).filter((s) => s && s.kind !== 'block' && Array.isArray(s.candidates) && s.clause);
  const related = matches.filter((s) => items.some((i) => clausesRelated(i.clause, s.clause)));
  const apps = new Set(items.map((i) => i.clause && i.clause.app));
  const pool = related.length ? related : matches.filter((s) => apps.has(s.clause.app));
  const seen = new Map();
  for (const s of pool) {
    for (const cand of s.candidates) {
      const prev = seen.get(cand.wp_id);
      if (!prev || (cand.score || 0) > (prev.score || 0)) seen.set(cand.wp_id, cand);
    }
  }
  return [...seen.values()].sort((a, b) => (b.score || 0) - (a.score || 0)).slice(0, limit);
}

function suggestionProvider(items, scope) {
  return async () => {
    const from = scope?.from || addDays(todayStr(), -7);
    const to = scope?.to || todayStr();
    const r = await get('/api/suggestions', { from, to });
    return suggestionCandidates(r.suggestions, items);
  };
}

/**
 * The narrow start of a rule: the Monday of the week that holds the END of the viewed range. It is where a rule starts when none
 * of the ticked time can be located (it claims nothing in the range), so that it does not claim every unpushed day since the start
 * of a long range (Last 30 days, a hand-picked span). When the ticked time lies earlier, the rule starts at the Monday of its
 * earliest day instead (earliestClaimMonday): a Monday-morning catch-up on last week must not start a rule this very Monday.
 */
export function viewedMonday(scope, fallbackDay) {
  return mondayOf((scope && (scope.to || scope.from)) || fallbackDay);
}

/** "This rule also assigns 3h 10m today and 11h 20m over 4 earlier unpushed days." (the days counted exclude the viewed day). */
export function impactSentence(r, day) {
  const days = (r && r.days) || {};
  const todayS = Number(days[day] || 0);
  const earlierDays = Object.entries(days).filter(([d, s]) => d !== day && Number(s || 0) > 0);
  const earlier = earlierDays.reduce((a, [, s]) => a + Number(s || 0), 0);
  if (!todayS && !earlier) return 'This rule does not match any recorded time yet. It will apply to future activity.';
  const n = earlierDays.length;
  const parts = [];
  if (todayS) parts.push(`${fmtDuration(todayS)} today`);
  if (earlier) parts.push(`${fmtDuration(earlier)} over ${n} earlier unpushed day${n === 1 ? '' : 's'}`);
  return `This rule also assigns ${parts.join(' and ')}.`;
}

/**
 * `window` ({start, end}, seconds since the epoch) limits what the clauses select to that time: the daemon assigns the time they match
 * inside the window, exactly, and a rule (when remembered) is made as usual. It is how the Day view assigns what was ticked in the
 * activities of a selected range. It is an alternative to `ranges` (explicit time) and needs clauses.
 *
 * @param {{clauses?: Array, ranges?: Array<{start:number,end:number,track?:string}>, window?: {start:number,end:number},
 *          label?: string, seconds?: number, defaults?: object, scope?: {from:string,to:string}}} options
 * @returns {Promise<{changed: boolean}>}
 */
export function openAssignDialog({ clauses = [], ranges = null, window: timeWindow = null, label = '', seconds = 0, defaults = {}, scope = null } = {}) {
  return new Promise((resolve) => {
    const viewScope = scope || { from: state.day, to: state.day };
    const hasRanges = Array.isArray(ranges) && ranges.length > 0;
    const hasWindow = !hasRanges && !!timeWindow && Number.isFinite(timeWindow.start) && Number.isFinite(timeWindow.end) && timeWindow.end > timeWindow.start;
    const items = normalizeItems(clauses, hasRanges, seconds);
    const monday = viewedMonday(viewScope, state.day);
    // The viewed days, in order. One day has one answer for "Monday"; a longer span asks the daemon which days the ticked contexts
    // would claim, so that time from an earlier week is not left out by a rule that starts this Monday.
    const spanA = viewScope.from || viewScope.to || state.day;
    const spanB = viewScope.to || spanA;
    const span = spanA <= spanB ? { from: spanA, to: spanB } : { from: spanB, to: spanA };
    const multiDay = span.from < span.to;
    // kind: single (one viewed day) | pending (asking) | earliest (Monday of the first day with time) | end (no time found: Monday of the
    // end of the span) | viewed (could not ask: Monday of the START of the span, which covers all the time that was counted)
    const start = { day: multiDay ? mondayOf(span.from) : monday, kind: multiDay ? 'pending' : 'single' };
    const startCache = new Map();
    let startSeq = 0;
    let fromDateLocked = typeof defaults.applies_from === 'string';
    const m = {
      action: defaults.action === 'ignore' ? 'ignore' : 'assign',
      wp: normalizeWp(defaults.wp),
      persist: defaults.persist ?? items.length > 0,
      from: defaults.applies_from === null ? 'all' : typeof defaults.applies_from === 'string' ? 'date' : 'monday',
      fromDate: typeof defaults.applies_from === 'string' ? defaults.applies_from : start.day,
      name: defaults.name || '',
      activityId: defaults.activity_id ?? null,
      comment: defaults.comment || '',
      busy: false,
      changed: false,
    };
    const root = el('form', { class: 'stack', novalidate: true, onsubmit: (e) => { e.preventDefault(); submit(); } });
    const errorBox = el('div', { role: 'alert', class: 'stack-tight' });
    let impactSeq = 0;
    let impactTimer = null;
    let previewMissing = false;
    const impactBox = el('div', { class: 'impact', 'aria-live': 'polite' });

    // --- what is being assigned
    const summary = el('div', { class: 'stack-tight' });
    summary.append(el('div', { class: 'row gap' }, el('strong', { class: 'break' }, label || (items[0] ? items[0].label : 'Selected time')), seconds ? badge(fmtDuration(seconds), 'info') : null));
    if (hasRanges) {
      const first = Math.min(...ranges.map((r) => r.start));
      const last = Math.max(...ranges.map((r) => r.end));
      summary.append(el('p', { class: 'muted small' }, `${ranges.length === 1 ? '1 time range' : `${ranges.length} time ranges`}, ${fmtDay(todayStr(new Date(first * 1000)))} ${fmtClock(first)}–${fmtClock(last)}. Exactly this time is assigned.`));
    }
    if (hasWindow) {
      summary.append(el('p', { class: 'muted small' }, `Only the time of ${items.length === 1 ? 'this activity' : 'these activities'} between ${fmtClock(timeWindow.start)} and ${fmtClock(timeWindow.end)} is assigned.`));
    }
    const ctxIds = [];
    let ctxList = null;
    if (items.length > 1 || (hasRanges && items.length >= 1)) {
      ctxList = el('ul', { class: 'ctx-list', 'aria-label': 'Contexts inside the selection' });
      items.forEach((it, i) => {
        const id = uid('ctx');
        ctxIds.push(id);
        ctxList.append(el('li', { class: 'ctx-item' },
          el('input', { type: 'checkbox', id, checked: it.checked, onchange: (e) => { it.checked = e.target.checked; syncRuleMatch(); refreshStart(); scheduleImpact(); } }),
          el('label', { for: id, class: 'grow', title: it.label }, it.label),
          it.seconds !== null ? el('span', { class: 'muted nowrap' }, fmtDuration(it.seconds)) : null));
      });
      summary.append(el('p', { class: 'hint' }, hasRanges ? 'Tick the contexts to remember as a rule. The selected time is always assigned.' : 'Tick the contexts to include.'), ctxList);
    } else if (items.length === 1) {
      summary.append(el('div', null, clauseNodes([items[0].clause])));
    }
    root.append(summary);

    // --- action
    const actionName = uid('act');
    const picker = createWpPicker({
      suggestions: items.length ? suggestionProvider(items, viewScope) : null,
      selected: m.wp,
      onSelect: (wp) => { m.wp = wp; m.activityId = null; refreshActivities(); scheduleImpact(); },
    });
    const pickerBox = el('div', { class: 'stack-tight' }, el('h3', null, 'Work package'), picker.node);
    const actionRadios = el('div', { class: 'row gap', role: 'radiogroup', 'aria-label': 'What to do with this time' },
      el('label', { class: 'check' }, el('input', { type: 'radio', name: actionName, value: 'assign', checked: m.action === 'assign', onchange: () => setAction('assign') }), el('span', null, 'Assign to a work package')),
      el('label', { class: 'check' }, el('input', { type: 'radio', name: actionName, value: 'ignore', checked: m.action === 'ignore', onchange: () => setAction('ignore') }), el('span', { class: 'check-label' }, 'Ignore (not work)', el('small', null, 'Excluded from totals and never pushed'))));
    root.append(el('div', { class: 'stack-tight' }, actionRadios), pickerBox);

    // --- persistence and scope
    const persistBox = el('input', { type: 'checkbox', id: uid('persist'), checked: m.persist, disabled: items.length === 0, onchange: (e) => { m.persist = e.target.checked; syncVisibility(); refreshStart(); scheduleImpact(); } });
    const fromName = uid('from');
    const dateInput = el('input', { type: 'date', 'aria-label': 'Apply from date', value: m.fromDate, max: todayStr(), onchange: (e) => { m.fromDate = e.target.value; fromDateLocked = true; scheduleImpact(); } });
    const mondayName = el('span', null, mondayLabel());
    const fromRadios = el('div', { class: 'stack-tight', role: 'radiogroup', 'aria-label': 'Apply the rule from' },
      el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, value: 'monday', checked: m.from === 'monday', onchange: () => setFrom('monday') }), el('span', null, mondayName, ' ', el('small', { class: 'muted' }, 'recommended'))),
      el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, value: 'all', checked: m.from === 'all', onchange: () => setFrom('all') }), el('span', null, 'All history (every unpushed day)')),
      el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, value: 'date', checked: m.from === 'date', onchange: () => setFrom('date') }), el('span', { class: 'nowrap' }, 'From date'), dateInput));
    const nameInput = el('input', { type: 'text', maxlength: 120, placeholder: label || 'Rule name (optional)', value: m.name, oninput: (e) => { m.name = e.target.value; } });
    const ruleMatch = el('p', { class: 'hint', role: 'status' });
    const ruleBox = el('div', { class: 'stack-tight' }, ruleMatch, fromRadios, field('Rule name', nameInput, { hint: 'Optional. Shown in the Rules list.' }));
    root.append(el('div', { class: 'stack-tight' },
      el('label', { class: 'check' }, persistBox, el('span', { class: 'check-label' }, 'Remember for the future (rule)', el('small', null, items.length ? 'New time in this context is assigned automatically. History is re-resolved; pushed time is never changed.' : 'Not available: this selection has no recurring context.'))),
      ruleBox));

    // --- activity and comment
    const activitySel = el('select', { 'aria-label': 'Activity', onchange: (e) => { m.activityId = e.target.value ? Number(e.target.value) : null; } },
      el('option', { value: '' }, 'Automatic (decided when pushing)'));
    const commentInput = el('input', { type: 'text', maxlength: COMMENT_MAX, placeholder: 'Leave empty to generate it from the apps used', value: m.comment });
    const commentWarn = el('p', { class: 'hint', role: 'status' });
    commentInput.addEventListener('input', () => {
      m.comment = commentInput.value;
      clear(commentWarn);
      if (looksNonEnglish(m.comment)) commentWarn.append(statusMark('warn', 'This does not look English. Text sent to OpenProject must be English.'));
    });
    const extras = el('details', { class: 'stack-tight' }, el('summary', null, 'Activity and comment (optional)'),
      field('Activity', activitySel, { hint: 'Leave on automatic unless this work needs a specific OpenProject activity.' }),
      field('Time entry comment', commentInput, { hint: 'English only. Replaces the generated comment when set.' }), commentWarn);
    if (m.activityId !== null || m.comment) extras.setAttribute('open', '');
    root.append(extras);

    // --- impact and actions
    root.append(impactBox, errorBox);
    const submitBtn = el('button', { type: 'submit', class: 'btn btn-primary' });
    const cancelBtn = el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel');
    root.append(el('div', { class: 'dlg-actions' }, cancelBtn, submitBtn));

    function setAction(a) { m.action = a; syncVisibility(); scheduleImpact(); }
    function setFrom(f) { m.from = f; syncVisibility(); scheduleImpact(); }

    function syncRuleMatch() {
      // the daemon's proposal for a meeting: the whole title, its dates and numbers as wildcards (a title with none of them
      // is matched as it is, whatever app the meeting is held in)
      const widened = items.filter((i) => i.checked && i.ruleClause && i.ruleClause.meeting !== undefined
        && typeof i.ruleClause.meeting === 'object');
      ruleMatch.textContent = widened.length
        ? `A rule cannot lean on a date or a number in a title, so those parts match anything: ${widened.map((i) => describeCondition('meeting', i.ruleClause.meeting)).join('; ')}. The time you ticked is assigned either way.`
        : '';
      ruleMatch.hidden = !widened.length;
    }

    function syncVisibility() {
      syncRuleMatch();
      const assign = m.action === 'assign';
      pickerBox.hidden = !assign;
      extras.hidden = !assign;
      ruleBox.hidden = !(m.persist && items.length);
      dateInput.disabled = m.from !== 'date';
      submitBtn.textContent = assign ? 'Assign' : 'Ignore this time';
      submitBtn.disabled = m.busy;
      impactBox.hidden = !(m.persist && items.length);
    }

    async function refreshActivities() {
      clear(activitySel);
      activitySel.append(el('option', { value: '' }, 'Automatic (decided when pushing)'));
      if (!m.wp) return;
      const wpId = m.wp.id;
      const list = await loadActivities(wpId);
      if (!m.wp || m.wp.id !== wpId || !list) return;
      list.forEach((a) => activitySel.append(el('option', { value: String(a.id), selected: a.id === m.activityId }, `${a.name}${a.is_default ? ' (default)' : ''}`)));
    }

    function chosenClauses() {
      return items.filter((i) => i.checked).map((i) => clauseFor(i, !!(m.persist && items.length)));
    }

    function appliesFrom(startDay = start.day) {
      if (m.from === 'all') return null;
      if (m.from === 'date') return m.fromDate || startDay;
      return startDay;
    }

    function mondayLabel() {
      if (start.kind === 'pending') return 'Monday of the first week with this time (calculating…)';
      if (start.kind === 'viewed') return `Monday of the first viewed week (${fmtDay(start.day)})`;
      if (start.day === mondayOf(todayStr())) return `Monday of this week (${fmtDay(start.day)})`;
      return `Monday of the first week with this time (${fmtDay(start.day)})`;
    }

    function setStart(r) {
      start.day = r.day;
      start.kind = r.kind;
      mondayName.textContent = mondayLabel();
      if (!fromDateLocked) {
        m.fromDate = start.day;
        dateInput.value = start.day;
      }
    }

    /** Ask the daemon which days the rule would claim and start at the Monday of the first one (cached per set of clauses). */
    async function lookupStart(chosen) {
      const viewed = { day: mondayOf(span.from), kind: 'viewed' };
      if (previewMissing) return viewed;
      const today = todayStr();
      try {
        const r = await post('/api/rules/preview', { clauses: chosen, action: m.action, applies_from: null, from: previewStartDay(span.from, today), to: today });
        const day = earliestClaimMonday(r, span);
        return day ? { day, kind: 'earliest' } : { day: monday, kind: 'end' };
      } catch (exc) {
        if (exc instanceof ApiError && [404, 405, 501].includes(exc.status)) previewMissing = true;
        return viewed;
      }
    }

    function resolveStart(chosen) {
      if (!multiDay || !chosen.length) return Promise.resolve({ day: monday, kind: 'single' });
      const key = JSON.stringify(chosen);
      if (!startCache.has(key)) {
        const asked = lookupStart(chosen);
        startCache.set(key, asked);
        // a failure other than "no such endpoint" may be temporary: ask again next time
        asked.then((r) => { if (r.kind === 'viewed' && !previewMissing) startCache.delete(key); });
      }
      return startCache.get(key);
    }

    /** The start day for these clauses, which is also shown in the "Monday" option. The last call wins when answers arrive out of order. */
    async function syncStart(chosen) {
      const seq = ++startSeq;
      const r = await resolveStart(chosen);
      if (seq === startSeq) setStart(r);
      return r.day;
    }

    function refreshStart() {
      if (m.persist && items.length) syncStart(chosenClauses());
    }

    function scheduleImpact() {
      clearTimeout(impactTimer);
      impactTimer = setTimeout(runImpact, 350);
    }

    async function runImpact() {
      const seq = ++impactSeq;
      clear(impactBox);
      if (!(m.persist && items.length)) return;
      const chosen = chosenClauses();
      if (!chosen.length || (m.action === 'assign' && !m.wp)) {
        impactBox.append(el('span', { class: 'muted' }, m.action === 'assign' && !m.wp ? 'Pick a work package to see the impact of the rule.' : 'Tick at least one context.'));
        return;
      }
      if (!previewMissing) impactBox.append(loading('Calculating impact…'));
      const day = await syncStart(chosen); // where the rule starts (may ask the daemon, once per set of contexts)
      if (seq !== impactSeq) return;
      if (previewMissing) {
        clear(impactBox);
        impactBox.append(el('span', { class: 'muted' }, 'The impact is shown after you apply. You can undo it right away.'));
        return;
      }
      const from = appliesFrom(day) || addDays(todayStr(), -180);
      try {
        const r = await post('/api/rules/preview', { clauses: chosen, action: m.action, wp: m.wp ? { id: m.wp.id } : null, applies_from: appliesFrom(day), from, to: todayStr() });
        if (seq !== impactSeq) return;
        clear(impactBox);
        impactBox.append(icon('info'), ' ', impactSentence(r, todayStr()));
      } catch (exc) {
        if (seq !== impactSeq) return;
        clear(impactBox);
        if (exc instanceof ApiError && [404, 405, 501].includes(exc.status)) {
          previewMissing = true;
          impactBox.append(el('span', { class: 'muted' }, 'The impact is shown after you apply. You can undo it right away.'));
        } else {
          impactBox.append(el('span', { class: 'muted' }, `Impact preview unavailable: ${shortText(exc.message, 160)}`));
        }
      }
    }

    function showError(exc) {
      clear(errorBox);
      const message = exc instanceof ApiError ? exc.message : 'Unexpected error';
      errorBox.append(el('div', { class: 'notice notice-error' }, icon('x'), el('div', null, el('p', { class: 'strong' }, 'Could not apply'), el('p', null, shortText(message)))));
    }

    async function submit() {
      if (m.busy) return;
      clear(errorBox);
      if (m.action === 'assign' && !m.wp) return showError(new ApiError('Choose a work package first.'));
      const chosen = chosenClauses();
      if (m.persist && items.length && !chosen.length) return showError(new ApiError('Tick at least one context to remember, or switch off "Remember for the future".'));
      if (!hasRanges && !chosen.length) return showError(new ApiError('There is nothing selected to assign.'));
      const body = { action: m.action, persist: !!(m.persist && items.length), name: m.name.trim() || null, activity_id: m.action === 'assign' ? m.activityId : null, comment: m.action === 'assign' ? (m.comment.trim() || null) : null };
      if (m.action === 'assign') body.wp = { id: m.wp.id };
      if (hasRanges) body.ranges = ranges.map((r) => ({ start: r.start, end: r.end, track: r.track || 'any' }));
      if (chosen.length && (body.persist || !hasRanges)) body.clauses = chosen;
      if (hasWindow) body.window = { start: timeWindow.start, end: timeWindow.end };
      else if (!body.persist && !hasRanges) body.scope = { from: viewScope.from, to: viewScope.to };
      m.busy = true;
      syncVisibility();
      submitBtn.textContent = 'Working…';
      try {
        // the start of a "Monday" rule is settled before anything is written, even when the user applies at once
        if (body.persist) body.applies_from = appliesFrom(m.from === 'monday' ? await syncStart(chosen) : start.day);
        const bodies = assignBodies(body);
        const run = await postAssignBodies(bodies, post);
        if (run.error) {
          if (!run.responses.length) throw run.error; // nothing was applied: the error stays in the dialog
          // some calls were applied: say so, offer to take them back, and close (the caller reloads what changed)
          m.changed = true;
          announceChange();
          const why = run.error instanceof ApiError ? run.error.message : 'Unexpected error';
          toast(`Stopped after ${run.responses.length} of ${bodies.length}: ${shortText(why)}`, { kind: 'error', actionLabel: 'Undo those', onAction: () => undoAssign(run.responses) });
          handle.close();
          return;
        }
        const r = mergeResponses(run.responses);
        m.changed = true;
        announceChange();
        toast(resultMessage(r, { action: m.action, wp: m.wp, seconds }), {
          kind: 'success',
          actionLabel: 'Undo',
          onAction: () => undoAssign(run.responses.length === 1 ? run.responses[0] : run.responses),
        });
        if ((r?.warnings || []).includes('out_of_scope')) {
          toast('This work package is outside the allowed scope. It can be assigned, but pushing it will be blocked.', { kind: 'info', timeoutMs: 9000 });
        }
        handle.close();
      } catch (exc) {
        m.busy = false;
        syncVisibility();
        showError(exc);
      }
    }

    syncVisibility();
    const handle = openDialog(root, { title: m.action === 'ignore' ? 'Ignore time' : 'Assign time', wide: true, onClose: () => { clearTimeout(impactTimer); resolve({ changed: m.changed }); } });
    if (m.wp) refreshActivities();
    refreshStart();
    scheduleImpact();
  });
}

/** Undo what POST /api/assign reported (one response, or the list of a chunked assign). */
export async function undoAssign(response) {
  try {
    await post('/api/assign/undo', undoBody(response));
    announceChange();
    toast('Undone. The time is back as it was.', { kind: 'success' });
  } catch (exc) {
    toast(`Could not undo: ${exc.message}`, { kind: 'error' });
  }
}

// --------------------------------------------------------------------------- manual blocks

const pad = (n) => String(n).padStart(2, '0');
export function toLocalInput(ts) {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
export function fromLocalInput(value) {
  const t = new Date(value).getTime();
  return Number.isNaN(t) ? null : t / 1000;
}

/** Add a manual work or meeting block over time the tracker could not see (idle, locked, offline). */
export function openBlockDialog({ start, end } = {}) {
  return new Promise((resolve) => {
    let changed = false;
    let wp = null;
    const now = Date.now() / 1000;
    const s0 = Number.isFinite(start) ? start : now - 3600;
    const e0 = Number.isFinite(end) ? end : s0 + 3600;
    const title = el('input', { type: 'text', maxlength: 120, placeholder: 'e.g. Design review (in person)', 'aria-required': 'true' });
    const startIn = el('input', { type: 'datetime-local', value: toLocalInput(s0) });
    const endIn = el('input', { type: 'datetime-local', value: toLocalInput(e0) });
    const picker = createWpPicker({ onSelect: (w) => { wp = w; } });
    const errorBox = el('div', { role: 'alert' });
    const submitBtn = el('button', { type: 'submit', class: 'btn btn-primary' }, 'Add block');
    const root = el('form', { class: 'stack', novalidate: true, onsubmit: (e) => { e.preventDefault(); submit(); } },
      el('p', { class: 'muted' }, 'A block is time you spent away from the computer or in a meeting that was not detected. It overrides idle, locked and missing data.'),
      field('Title', title, { hint: 'English. It is only used for your own reference and is never written to OpenProject.' }),
      el('div', { class: 'form-grid' }, field('From', startIn), field('To', endIn)),
      el('details', { class: 'stack-tight' }, el('summary', null, 'Assign to a work package (optional)'), picker.node),
      errorBox,
      el('div', { class: 'dlg-actions' }, el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel'), submitBtn));

    function fail(message) {
      clear(errorBox);
      errorBox.append(el('div', { class: 'notice notice-error' }, icon('x'), el('p', null, shortText(message))));
    }

    async function submit() {
      clear(errorBox);
      const a = fromLocalInput(startIn.value);
      const b = fromLocalInput(endIn.value);
      if (!title.value.trim()) return fail('Give the block a title.');
      if (a === null || b === null || !(b > a)) return fail('The end must be after the start.');
      if (b - a > 86400) return fail('A block can be at most 24 hours long.');
      if (b > Date.now() / 1000 + 60) return fail('A block cannot end in the future.');
      submitBtn.disabled = true;
      try {
        const body = { start: a, end: b, title: title.value.trim() };
        if (wp) body.wp = { id: wp.id };
        const r = await post('/api/blocks', body);
        changed = true;
        announceChange();
        const blockId = r?.meeting?.id ?? r?.id ?? r?.meeting_id ?? null;
        toast(`Block added (${fmtDuration(b - a)}).`, {
          kind: 'success',
          actionLabel: blockId !== null ? 'Undo' : undefined,
          onAction: blockId !== null ? async () => {
            try {
              await del(`/api/meetings/${encodeURIComponent(blockId)}`);
              announceChange();
              toast('Block removed.', { kind: 'success' });
            } catch (exc) {
              toast(`Could not undo: ${exc.message}`, { kind: 'error' });
            }
          } : undefined,
        });
        // the daemon says how much of the block lies over locked time, which never counts: the block is shorter than it looks
        if ((r?.warnings || []).includes('block_overlaps_locked') || Number(r?.locked_s) > 0) {
          toast(lockedBlockText(r?.locked_s), { kind: 'info', timeoutMs: 9000 });
        }
        handle.close();
      } catch (exc) {
        submitBtn.disabled = false;
        fail(exc.message);
      }
    }

    const handle = openDialog(root, { title: 'Add a work or meeting block', onClose: () => resolve({ changed }) });
    title.focus();
  });
}
