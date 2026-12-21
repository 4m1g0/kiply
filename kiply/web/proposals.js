// "Proposals from Claude": what a model left through `kiply mcp` (SPEC 7.11), shown for the user to decide.
//
// Claude can only PROPOSE. A proposal is stored, never applied: Accept runs the very same POST /api/assign a click on "Assign to work
// package" runs (the daemon does it, from the stored proposal), so it has the same rules, the same checks and an Undo; "Edit…" opens
// the shared assign dialog with the proposal filled in; "Reject" drops it. A push proposal only offers a range to preview: the
// preview and the confirmation stay in the Push view.
//
// Everything Claude wrote (label, rationale, note) is shown through textContent only: it is text from a model that read your activity.

import { get, post } from './api.js';
import { describeClause } from './clauses.js';
import { announceChange, badge, clear, confirmDialog, el, fmtClock, fmtDay, fmtDuration, openAssignDialog, toast, undoBody } from './ui.js';

/** Injection point for tests. */
export const deps = { get, post, confirmDialog, openAssignDialog, toast, announceChange };

// --------------------------------------------------------------------------- pure logic (unit tested in tests/js/proposals.test.mjs)

const num = (v) => (Number.isFinite(v) ? v : 0);

/** "Permanent rule", "This day only" or "Only 09:30–10:00": what the user is agreeing to. */
export function scopeText(p) {
  if (p && p.scope === 'rule') return 'Permanent rule';
  if (p && p.scope === 'window' && p.window) return `Only ${fmtClock(p.window.start)}–${fmtClock(p.window.end)}`;
  return 'This day only';
}

export const scopeKind = (p) => (p && p.scope === 'rule' ? 'warn' : 'info');

export function confidenceText(c) {
  const v = num(c);
  if (v >= 0.8) return { text: 'High confidence', kind: 'ok' };
  if (v >= 0.5) return { text: 'Medium confidence', kind: 'neutral' };
  return { text: 'Low confidence', kind: 'warn' };
}

/** The assign proposals of an /api/proposals answer, newest day first and the longest first within a day. */
export function assignProposals(resp) {
  return ((resp && resp.proposals) || []).filter((p) => p && p.kind === 'assign' && p.status === 'pending').sort((a, b) => (a.day < b.day ? 1 : a.day > b.day ? -1 : num(b.seconds) - num(a.seconds) || a.id - b.id));
}

export function pushProposals(resp) {
  return ((resp && resp.proposals) || []).filter((p) => p && p.kind === 'push' && p.status === 'pending').sort((a, b) => b.id - a.id);
}

/** [{day, items, seconds}] in the order of `list` (already sorted by assignProposals). */
export function groupByDay(list) {
  const out = [];
  for (const p of list) {
    let g = out[out.length - 1];
    if (!g || g.day !== p.day) out.push((g = { day: p.day, items: [], seconds: 0 }));
    g.items.push(p);
    g.seconds += num(p.seconds);
  }
  return out;
}

export const wpLabel = (wp, id) => (wp ? `${wp.key || `#${wp.id}`}${wp.subject ? ` ${wp.subject}` : ''}` : `#${id}`);

/** What the proposal does, in one line: "→ APEX-17 Add CSV export", or "Ignore as not work". */
export function targetText(p) {
  return p.action === 'ignore' ? 'Ignore as not work' : `→ ${wpLabel(p.wp, p.wp_id)}`;
}

/** The options that open the shared assign dialog with this proposal filled in (the user may change anything before saving). */
export function dialogOptions(p) {
  const defaults = { action: p.action, persist: p.scope === 'rule', name: p.label || '' };
  if (p.action === 'assign' && p.wp) defaults.wp = p.wp;
  if (p.activity_id) defaults.activity_id = p.activity_id;
  if (p.comment) defaults.comment = p.comment;
  if (p.scope === 'rule' && p.applies_from) defaults.applies_from = p.applies_from;
  return {
    clauses: [{ clause: p.clause, label: p.label || describeClause(p.clause), seconds: Math.round(num(p.seconds)), checked: true }],
    ranges: null,
    window: p.scope === 'window' && p.window ? { start: p.window.start, end: p.window.end } : null,
    label: p.label || describeClause(p.clause),
    seconds: Math.round(num(p.seconds)),
    defaults,
    scope: { from: p.day, to: p.day },
  };
}

/** "Assigned 2 h to APEX-17 (this day only)." for the toast after an accept. */
export function acceptedText(p, assign) {
  const secs = num(assign && assign.affected_s);
  const what = p.action === 'ignore' ? 'Ignored' : 'Assigned';
  if (!secs && !(assign && assign.rule)) return 'Nothing was left to assign for that proposal.';
  const to = p.action === 'ignore' ? '' : ` to ${wpLabel(p.wp, p.wp_id)}`;
  return `${what} ${secs ? fmtDuration(secs) : 'time'}${to} (${scopeText(p).toLowerCase()}).`;
}

/** "3 entries, 5 h" for a push proposal's summary. */
export function pushSummaryText(p) {
  const s = p.summary || {};
  const entries = num(s.entries);
  const minutes = num(s.minutes);
  const hours = `${Math.floor(minutes / 60)} h${minutes % 60 ? ` ${minutes % 60} min` : ''}`;
  const unassigned = num(s.unassigned_s);
  return `${entries} entr${entries === 1 ? 'y' : 'ies'}, ${hours}${unassigned > 0 ? `; ${fmtDuration(unassigned)} still unassigned` : ''}`;
}

/** The days of a push proposal, "Tue 1 Dec" or "Mon 30 Nov – Tue 1 Dec". */
export function pushRangeText(p) {
  return p.from === p.to ? fmtDay(p.from) : `${fmtDay(p.from)} – ${fmtDay(p.to)}`;
}

// --------------------------------------------------------------------------- data

/** The pending proposals, or an empty answer when the daemon is older or the call fails: a convenience, never a blocker. */
export async function loadProposals(getter = deps.get) {
  try {
    return await getter('/api/proposals', { status: 'pending' });
  } catch {
    return { proposals: [], pending: 0 };
  }
}

// --------------------------------------------------------------------------- the panel (Assign view)

/**
 * The panel. `onChanged` runs after the user changed anything (accepted, edited or rejected), so the view reloads its tree.
 * Returns {node, setProposals(resp), load(), count}.
 */
export function createProposalsPanel({ onChanged = () => {} } = {}) {
  const node = el('section', { class: 'card cl-panel', 'aria-label': 'Proposals from Claude', hidden: true });
  const panel = { node, count: 0, busy: false, items: [] };

  async function changed() {
    await panel.load();
    onChanged();
  }

  async function accept(p) {
    if (panel.busy) return;
    panel.busy = true;
    try {
      const r = await deps.post(`/api/proposals/${p.id}/accept`, {});
      deps.announceChange();
      const assign = r && r.assign;
      deps.toast(acceptedText(p, assign), {
        kind: 'success',
        actionLabel: 'Undo',
        onAction: async () => {
          try {
            await deps.post('/api/assign/undo', undoBody(assign));
            deps.announceChange();
            deps.toast('Undone.', { kind: 'success' });
          } catch (exc) {
            deps.toast(`Could not undo: ${exc.message}`, { kind: 'error' });
          }
        },
      });
      if (assign && (assign.warnings || []).includes('out_of_scope')) {
        deps.toast('A work package is outside the allowed scope. It is assigned, but pushing it will be blocked.', { kind: 'info', timeoutMs: 9000 });
      }
    } catch (exc) {
      deps.toast(`Could not accept: ${exc.message}`, { kind: 'error' });
    } finally {
      panel.busy = false;
    }
    await changed();
  }

  async function acceptDay(group) {
    if (panel.busy) return;
    const n = group.items.length;
    const rules = group.items.filter((p) => p.scope === 'rule').length;
    const body = el(
      'div',
      { class: 'stack-tight' },
      el('p', null, `Accept ${n} proposal${n === 1 ? '' : 's'} for ${fmtDay(group.day)}? Each is applied exactly as if you had assigned it yourself, and you can undo all of them right after.`),
      el('ul', null, group.items.map((p) => el('li', { class: 'break' }, `${p.label}: ${targetText(p)} (${fmtDuration(num(p.seconds))}, ${scopeText(p).toLowerCase()})`))),
      rules ? el('p', { class: 'strong' }, `${rules} of them ${rules === 1 ? 'is a permanent rule' : 'are permanent rules'}: ${rules === 1 ? 'it' : 'they'} will keep assigning that activity on later days too.`) : null,
    );
    if (!(await deps.confirmDialog({ title: `Accept ${n} proposal${n === 1 ? '' : 's'}?`, body, confirmLabel: `Accept ${n}` }))) return;
    panel.busy = true;
    const done = [];
    let failure = null;
    try {
      for (const p of group.items) {
        try {
          const r = await deps.post(`/api/proposals/${p.id}/accept`, {});
          if (r && r.assign) done.push(r.assign);
        } catch (exc) {
          failure = exc;
          break;
        }
      }
    } finally {
      panel.busy = false;
    }
    if (done.length) {
      deps.announceChange();
      const secs = done.reduce((a, r) => a + num(r.affected_s), 0);
      deps.toast(`${done.length} of ${n} accepted${secs ? `, ${fmtDuration(secs)} assigned` : ''}${failure ? `. Stopped: ${failure.message}` : '.'}`, {
        kind: failure ? 'error' : 'success',
        actionLabel: 'Undo',
        onAction: async () => {
          try {
            await deps.post('/api/assign/undo', undoBody(done));
            deps.announceChange();
            deps.toast('Undone.', { kind: 'success' });
          } catch (exc) {
            deps.toast(`Could not undo: ${exc.message}`, { kind: 'error' });
          }
        },
      });
    } else if (failure) {
      deps.toast(`Could not accept: ${failure.message}`, { kind: 'error' });
    }
    await changed();
  }

  async function edit(p) {
    const res = await deps.openAssignDialog(dialogOptions(p));
    if (res && res.changed) {
      try {
        await deps.post(`/api/proposals/${p.id}/resolve`, { status: 'accepted' });
      } catch {
        /* the assignment is made; the proposal staying in the list is harmless and can be rejected */
      }
      await changed();
    }
  }

  async function reject(p) {
    try {
      await deps.post(`/api/proposals/${p.id}/reject`, {});
    } catch (exc) {
      deps.toast(`Could not reject: ${exc.message}`, { kind: 'error' });
    }
    await changed();
  }

  function row(p) {
    const conf = confidenceText(p.confidence);
    const extra = (p.warnings || []).includes('out_of_scope') ? 'This work package is outside the allowed project scope: it can be assigned, but pushing it will be blocked.' : null;
    return el(
      'div',
      { class: 'cl-row' },
      el(
        'div',
        { class: 'cl-main' },
        el('div', { class: 'row gap' }, el('strong', { class: 'break' }, p.label || describeClause(p.clause)), el('span', { class: 'muted nowrap' }, fmtDuration(num(p.seconds))), badge(scopeText(p), scopeKind(p)), badge(conf.text, conf.kind)),
        el('div', { class: 'break' }, targetText(p)),
        p.rationale ? el('div', { class: 'muted small break cl-note' }, p.rationale) : null,
        p.comment ? el('div', { class: 'muted small break cl-note' }, `Comment: ${p.comment}`) : null,
        extra ? el('div', { class: 'status-warn small cl-note' }, extra) : null,
      ),
      el(
        'div',
        { class: 'cl-actions' },
        el('button', { type: 'button', class: 'btn btn-small btn-primary', onclick: () => accept(p) }, 'Accept'),
        el('button', { type: 'button', class: 'btn btn-small', onclick: () => edit(p) }, 'Edit…'),
        el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => reject(p) }, 'Reject'),
      ),
    );
  }

  panel.setProposals = (resp) => {
    const items = assignProposals(resp);
    panel.items = items;
    panel.count = items.length;
    clear(node);
    node.hidden = items.length === 0;
    if (!items.length) return;
    node.append(
      el('div', { class: 'card-head' }, el('h3', null, 'Proposals from Claude ', badge(String(items.length), 'info'))),
      el('p', { class: 'muted small' }, 'Claude only proposes: nothing is assigned until you accept it here, and every accept can be undone. A rule is permanent; "This day only" and a time window override rules.'),
    );
    for (const g of groupByDay(items)) {
      node.append(
        el(
          'div',
          { class: 'cl-day' },
          el('h4', { style: { margin: 0 } }, fmtDay(g.day, { year: true })),
          el('span', { class: 'muted small' }, `${g.items.length} proposal${g.items.length === 1 ? '' : 's'} · ${fmtDuration(g.seconds)}`),
          g.items.length > 1 ? el('button', { type: 'button', class: 'btn btn-small', onclick: () => acceptDay(g) }, `Accept all ${g.items.length}`) : null,
        ),
        ...g.items.map(row),
      );
    }
  };

  panel.load = async () => {
    panel.setProposals(await loadProposals());
  };
  return panel;
}

// --------------------------------------------------------------------------- the banner (Push view)

/**
 * The push proposals as a notice above the range controls. `onUse(p)` previews that range (the view fills the dates and runs the
 * preview); the proposal is closed as accepted when the user does, or rejected on Dismiss. Returns {node, setProposals(resp)}.
 */
/** What opening a push proposal does (it never sends anything). */
export function pushFillText(p) {
  const n = Array.isArray(p && p.comments) ? p.comments.length : 0;
  const comments = n ? ` and the comments of ${n} entr${n === 1 ? 'y' : 'ies'}, which you can edit` : '';
  return `Nothing is sent: this only fills in the range${comments}. You still preview the hours and confirm.`;
}

export function createPushBanner({ onUse }) {
  const node = el('section', { class: 'card', 'aria-label': 'Claude suggests a push', hidden: true });
  const banner = { node, items: [] };

  async function close(p, status, endpoint) {
    try {
      await deps.post(`/api/proposals/${p.id}/${endpoint}`, status ? { status } : {});
    } catch (exc) {
      deps.toast(`Could not update the proposal: ${exc.message}`, { kind: 'error' });
    }
    banner.setProposals(await loadProposals());
    deps.announceChange();
  }

  banner.setProposals = (resp) => {
    const items = pushProposals(resp);
    banner.items = items;
    clear(node);
    node.hidden = items.length === 0;
    for (const p of items) {
      const blocking = (p.summary && p.summary.blocking_errors) || [];
      node.append(
        el(
          'div',
          { class: 'row gap', style: { alignItems: 'flex-start', justifyContent: 'space-between' } },
          el(
            'div',
            { class: 'stack-tight', style: { minWidth: 0 } },
            el('div', { class: 'row gap' }, el('strong', null, `Claude suggests pushing ${pushRangeText(p)}`), badge(pushSummaryText(p), 'info')),
            p.note ? el('div', { class: 'break' }, p.note) : null,
            blocking.length ? el('div', { class: 'status-warn small break' }, `Blocked: ${blocking.join('; ')}`) : null,
            el('div', { class: 'muted small' }, pushFillText(p)),
          ),
          el(
            'div',
            { class: 'row gap' },
            el('button', { type: 'button', class: 'btn btn-small btn-primary', onclick: async () => { await close(p, 'accepted', 'resolve'); onUse(p); } }, 'Preview this range'),
            el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => close(p, null, 'reject') }, 'Dismiss'),
          ),
        ),
      );
    }
  };

  banner.load = async () => banner.setProposals(await loadProposals());
  return banner;
}
