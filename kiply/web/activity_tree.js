// The activities tree with its checkboxes: app -> context -> detail, each row with its assignment badge, a bar and its time, a twist
// button to open it, and a selection that becomes the clauses handed to the assign dialog.
//
// The Assign view (a whole date range) and the Day view's "Activities in this range" panel (the time the user selected on the
// timeline) both show this component, so ticking, opening, "Select visible" and the selection numbers behave the same in both.
//
// The tree comes from GET /api/activities, whose nodes carry the exact `clause` selecting their time. This module never builds a
// clause itself: it collects the clauses of the ticked nodes.

import { badge, clear, el, emptyState, fmtDuration, icon } from './ui.js';
import { appColor, appName, clauseKey, installStyles, uniqueClauses } from './charts.js';
import { NESTED_HINT, RESIDUAL_HINT, isNestedNode, nodeBadge } from './tree_nodes.js';

const num = (v) => (Number.isFinite(v) ? v : 0);

export const contextKey = (group, node) => `${group.app}|${node.id}`;
export const detailKey = (group, node, child, i) => `${group.app}|${node.id}|${child.id ?? `#${i}`}`;

/** The generic Teams/Zoom "Call" meeting: a rule on that title would swallow every ad-hoc call. */
export function isGenericCallNode(group, node) {
  if (!group || group.app !== 'meeting') return false;
  const label = String(node.label || '').replace(/^meeting\s*[·:\-–]\s*/i, '').trim();
  return /^call$/i.test(label);
}

const unassignedOf = (n) => (Number.isFinite(n.unassigned_s) ? n.unassigned_s : n.assignment ? 0 : num(n.seconds));

/**
 * Apply the filters to the tree. Returns [{group, rows:[{key, node, forceOpen, children:[{key, node}]}]}] with empty
 * groups removed, plus how many context nodes the minimum duration hid. A context stays when it passes
 * the duration and "unassigned only" filters and matches the search itself or through a detail child (then only
 * the matching children are listed and the row opens).
 */
export function filterTree(tree, { unassignedOnly = false, search = '', minSeconds = 0 } = {}) {
  const q = String(search || '').trim().toLowerCase();
  const groups = [];
  let hiddenShort = 0;
  for (const g of (tree && tree.groups) || []) {
    const rows = [];
    for (const node of g.nodes || []) {
      const passes = (n) => num(n.seconds) >= minSeconds && (!unassignedOnly || unassignedOf(n) > 0);
      const matches = (n) => !q || String(n.label || '').toLowerCase().includes(q) || String(n.ctx_key || '').toLowerCase().includes(q);
      if (num(node.seconds) < minSeconds) {
        if (!unassignedOnly || unassignedOf(node) > 0) hiddenShort += 1;
        continue;
      }
      if (unassignedOnly && unassignedOf(node) <= 0) continue;
      const selfMatch = matches(node) || (q && String(g.label || '').toLowerCase().includes(q));
      const children = (node.children || []).map((child, i) => ({ key: detailKey(g, node, child, i), node: child }));
      const shownChildren = children.filter((c) => passes(c.node) && (selfMatch || matches(c.node)));
      if (!selfMatch && !shownChildren.length) continue;
      rows.push({ key: contextKey(g, node), node, forceOpen: !!q && !selfMatch, children: shownChildren });
    }
    if (rows.length) groups.push({ group: g, rows });
  }
  return { groups, hiddenShort };
}

/** All context-level keys currently visible (what "Select visible" selects). */
export function visibleContextKeys(filtered) {
  return filtered.groups.flatMap((g) => g.rows.map((r) => r.key));
}

/**
 * Descriptors for the dialog from the ticked keys. A detail clause extends its context clause, so when both are
 * ticked the detail is redundant and dropped. `generic` tells the caller a generic Call is included.
 */
export function selectionDescriptors(tree, selectedKeys) {
  const descriptors = [];
  const seen = new Set();
  let seconds = 0;
  let unassigned = 0;
  let generic = false;
  for (const g of (tree && tree.groups) || []) {
    for (const node of g.nodes || []) {
      const ck = contextKey(g, node);
      const ctxSelected = selectedKeys.has(ck);
      const add = (n, label) => {
        if (!n.clause || !Object.keys(n.clause).length) return;
        const id = clauseKey(n.clause); // not JSON.stringify with a key list: that would blank {op, value} and merge every url clause
        if (seen.has(id)) return;
        seen.add(id);
        const d = { clause: n.clause, label, seconds: Math.round(num(n.seconds)), checked: true };
        // A meeting selects its time by its exact title, which may carry a date ("Weekly sync 2026-12-03"): a PERMANENT rule
        // uses the daemon's proposal, the whole title with its dates and numbers as wildcards (SPEC 3). None for the generic
        // "Call": never remembered.
        if (n.proposed_clause && typeof n.proposed_clause === 'object' && Object.keys(n.proposed_clause).length) d.ruleClause = n.proposed_clause;
        descriptors.push(d);
        seconds += num(n.seconds);
        unassigned += unassignedOf(n);
      };
      if (ctxSelected) {
        add(node, node.label);
        if (isGenericCallNode(g, node)) generic = true;
        continue;
      }
      (node.children || []).forEach((child, i) => {
        // what was in front during a meeting is part of the meeting's time: never selected on its own (it has no clause)
        if (!isNestedNode(child) && selectedKeys.has(detailKey(g, node, child, i))) add(child, child.label || node.label);
      });
    }
  }
  return { descriptors, clauses: uniqueClauses(descriptors.map((d) => d.clause)), seconds, unassigned, generic };
}

/** Every key a tree can tick (contexts and their details). */
function knownKeys(tree) {
  const known = new Set();
  for (const g of tree.groups) {
    for (const n of g.nodes) {
      known.add(contextKey(g, n));
      (n.children || []).forEach((c, i) => {
        if (!isNestedNode(c)) known.add(detailKey(g, n, c, i));
      });
    }
  }
  return known;
}

const CSS = `
.as-group + .as-group{margin-top:12px}
.as-ghead{display:flex;align-items:center;gap:8px;padding:6px 4px;border-bottom:1px solid var(--hair);min-width:0}
.as-ghead h3{font-size:14px;flex:1 1 auto;min-width:0;display:flex;align-items:center;gap:8px}
.as-sw{width:10px;height:10px;border-radius:3px;flex:none}
.as-list{list-style:none;margin:0;padding:0}
.as-row{display:flex;align-items:center;gap:8px;padding:5px 4px;min-width:0;border-radius:6px}
.as-row:hover{background:var(--ch-hover)}
.as-row.is-detail{padding-left:44px}
.as-row.is-nested{padding-left:68px}
.as-row.is-nested .as-label{color:var(--ink-2)}
.as-row .as-twist{flex:none;width:24px;height:24px}
.as-row .as-twist .icon,.as-ghead .as-twist .icon{transition:transform .12s}
.as-row .as-twist[aria-expanded="false"] .icon,.as-ghead .as-twist[aria-expanded="false"] .icon{transform:rotate(-90deg)}
.as-spacer{flex:none;width:24px}
.as-label{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.as-label label{cursor:pointer}
.as-badges{display:flex;gap:6px;align-items:center;flex:none}
.as-dur{flex:none;min-width:4.6em;text-align:right;font-variant-numeric:tabular-nums}
.as-bar{flex:none;display:flex;gap:1px;width:80px;height:8px}
.as-bar span{display:block;height:100%;min-width:2px}
.as-bar-assigned{background:var(--ch-assigned);border-radius:4px 0 0 4px}
.as-bar-unassigned{background:var(--ch-warn)}
.as-bar-ignored{background:var(--ch-ignored);border-radius:0 4px 4px 0}
.as-bar span:only-child{border-radius:4px}
@media (max-width:640px){.as-bar{display:none}.as-row{flex-wrap:wrap;row-gap:2px}.as-label{flex:1 1 40%}.as-badges{order:9;flex:1 1 100%;padding-left:62px}.as-row.is-detail .as-badges{padding-left:38px}.as-row.is-detail{padding-left:28px}}
`;

/**
 * The tree inside `host`.
 *
 * options:
 *  - idPrefix: prefix of the checkbox ids (two trees on one page must not share ids);
 *  - filter(): the current filters ({unassignedOnly, search, minSeconds}), read at every render;
 *  - onChange(): the ticks changed (the owner redraws its action bar);
 *  - onRender({filtered, total, shown}): the tree was rebuilt (the owner writes its summary);
 *  - emptyNone / emptyFiltered: [title, text] for "nothing recorded" and "everything filtered out";
 *  - onBranchLink(link, node): when set, a detail row whose node carries `branch_link` (one branch of one repository) gets a
 *    "Link branch" button that calls it.
 */
export class ActivityTree {
  constructor(host, options = {}) {
    this.host = host;
    this.idPrefix = options.idPrefix || 'as';
    this.filter = options.filter || (() => ({}));
    this.onChange = options.onChange || (() => {});
    this.onRender = options.onRender || (() => {});
    this.emptyNone = options.emptyNone || ['No activity in this range', 'Pick another range, or wait for the tracker to record something.'];
    this.emptyFiltered = options.emptyFiltered || ['Nothing matches the filters', 'Lower the minimum duration, clear the search, or untick "Unassigned only".'];
    this.onBranchLink = typeof options.onBranchLink === 'function' ? options.onBranchLink : null;
    this.tree = { groups: [] };
    this.selected = new Set();
    this.opened = new Set(); // expanded context rows
    this.closedGroups = new Set();
    this.checks = new Map();
    installStyles('activity-tree', CSS);
  }

  /** Show `tree` (largest first). Ticks of rows that no longer exist are forgotten (an assignment can make a row disappear). */
  setTree(tree) {
    const groups = Array.isArray(tree && tree.groups) ? tree.groups.slice().sort((a, b) => num(b.seconds) - num(a.seconds)) : [];
    for (const g of groups) g.nodes = (g.nodes || []).slice().sort((a, b) => num(b.seconds) - num(a.seconds));
    this.tree = { ...tree, groups };
    const known = knownKeys(this.tree);
    this.selected = new Set([...this.selected].filter((k) => known.has(k)));
    this.render();
  }

  /** Forget the data, the ticks and what was opened (a new range was chosen). */
  reset() {
    this.tree = { groups: [] };
    this.selected = new Set();
    this.opened = new Set();
    this.closedGroups = new Set();
    this.checks = new Map();
    clear(this.host);
  }

  filtered() {
    return filterTree(this.tree, this.filter());
  }

  selection() {
    return selectionDescriptors(this.tree, this.selected);
  }

  /**
   * Redraw the whole list. The list is emptied and rebuilt, and a node that leaves the page forgets how far it was scrolled
   * and which button had the focus: opening one row sent a long list back to its top. So the scroll of the host and of
   * everything it sits in, and the focused twist button, are put back afterwards.
   */
  render() {
    const keep = this.holdPlace();
    this.draw();
    this.restorePlace(keep);
  }

  holdPlace() {
    const scrolls = [];
    for (let n = this.host; n; n = n.parentNode) {
      if (n.scrollTop || n.scrollLeft) scrolls.push([n, n.scrollTop, n.scrollLeft]);
    }
    const doc = this.host.ownerDocument;
    const active = doc && doc.activeElement;
    const focus = active && this.host.contains && this.host.contains(active) && active.getAttribute ? active.getAttribute('data-focus-key') : null;
    return { scrolls, focus };
  }

  restorePlace({ scrolls, focus }) {
    for (const [n, top, left] of scrolls) {
      n.scrollTop = top;
      n.scrollLeft = left;
    }
    if (!focus || !this.host.querySelectorAll) return;
    const again = [...this.host.querySelectorAll('[data-focus-key]')].find((n) => n.getAttribute('data-focus-key') === focus);
    if (again && again.focus) again.focus({ preventScroll: true });
  }

  draw() {
    const f = this.filtered();
    this.checks = new Map();
    clear(this.host);
    const total = this.tree.groups.reduce((a, g) => a + num(g.seconds), 0);
    const shown = f.groups.reduce((a, g) => a + g.rows.length, 0);
    this.onRender({ filtered: f, total, shown });
    if (!this.tree.groups.length) {
      this.host.appendChild(emptyState(this.emptyNone[0], this.emptyNone[1]));
      this.onChange();
      return;
    }
    if (!f.groups.length) {
      this.host.appendChild(emptyState(this.emptyFiltered[0], this.emptyFiltered[1]));
      this.onChange();
      return;
    }
    for (const { group, rows } of f.groups) this.host.appendChild(this.renderGroup(group, rows));
    this.syncChecks();
  }

  renderGroup(group, rows) {
    const name = group.label || appName(group.app);
    const groupBox = el('input', {
      type: 'checkbox',
      'aria-label': `Select all shown in ${name}`,
      onchange: (e) => {
        for (const row of rows) {
          if (e.target.checked) this.selected.add(row.key);
          else this.selected.delete(row.key);
        }
        this.syncChecks();
      },
    });
    this.checks.set(`group:${group.app}`, { box: groupBox, keys: rows.map((x) => x.key) });
    const sw = el('span', { class: 'as-sw', 'aria-hidden': 'true' });
    sw.style.background = appColor(group.app);
    const closed = this.closedGroups.has(group.app);
    const twist = el('button', {
      type: 'button',
      class: 'icon-btn as-twist',
      'data-focus-key': `group:${group.app}`,
      'aria-expanded': closed ? 'false' : 'true',
      'aria-label': `${closed ? 'Expand' : 'Collapse'} ${name}`,
      onclick: () => {
        if (this.closedGroups.has(group.app)) this.closedGroups.delete(group.app);
        else this.closedGroups.add(group.app);
        this.render();
      },
    }, icon('chevron'));
    const list = el('ul', { class: 'as-list' });
    const section = el(
      'div',
      { class: 'as-group' },
      el('div', { class: 'as-ghead' }, twist, groupBox, el('h3', null, sw, name), el('span', { class: 'muted nowrap' }, `${rows.length} · ${fmtDuration(group.seconds)}`)),
      list,
    );
    if (!closed) {
      for (const row of rows) this.renderRow(list, group, row);
    } else list.hidden = true;
    return section;
  }

  barNode(node) {
    const a = num(node.assigned_s);
    const u = num(node.unassigned_s);
    const ig = num(node.ignored_s);
    const bar = el('span', { class: 'as-bar', role: 'img', 'aria-label': `${fmtDuration(a)} assigned, ${fmtDuration(u)} unassigned, ${fmtDuration(ig)} ignored`, title: `${fmtDuration(a)} assigned · ${fmtDuration(u)} unassigned · ${fmtDuration(ig)} ignored` });
    const total = a + u + ig;
    if (!(total > 0)) return bar;
    for (const [v, cls] of [[a, 'as-bar-assigned'], [u, 'as-bar-unassigned'], [ig, 'as-bar-ignored']]) {
      if (v > 0) {
        const s = el('span', { class: cls });
        s.style.flex = `${v} 1 0`;
        bar.appendChild(s);
      }
    }
    return bar;
  }

  badgesFor(group, node, isDetail) {
    const wrap = el('span', { class: 'as-badges' });
    if (isNestedNode(node)) {
      wrap.appendChild(badge('included in the meeting', 'neutral', { title: NESTED_HINT }));
      return wrap;
    }
    const b = nodeBadge(node);
    const kind = b.kind === 'unassigned' ? 'warn' : b.kind === 'assigned' ? 'ok' : b.kind === 'pushed' ? 'info' : b.kind === 'mixed' ? 'warn' : 'neutral';
    wrap.appendChild(badge(b.text, kind, { title: b.kind === 'mixed' ? 'This item resolves to more than one outcome. Expand it to see the parts.' : undefined }));
    if (!isDetail && group.app === 'meeting') {
      if (node.weak) wrap.appendChild(badge('check', 'warn', { title: 'Weak meeting: only the microphone and speaker suggested it. Make sure it was a real meeting.' }));
      if (isGenericCallNode(group, node)) wrap.appendChild(badge('generic "Call"', 'warn', { title: 'The title "Call" is generic. A rule on it would match every such call, so "Remember for the future" starts off.' }));
    }
    return wrap;
  }

  branchLinkButton(node) {
    const link = node && node.branch_link;
    if (!this.onBranchLink || !link || !link.branch) return null;
    return el('button', { type: 'button', class: 'btn btn-small btn-quiet', 'aria-label': `Link branch ${link.branch} to a work package`, title: 'A rule for this branch in any app, until it is merged or deleted', onclick: () => this.onBranchLink(link, node) }, 'Link branch…');
  }

  domId(key) {
    return `${this.idPrefix}-${key}`.replace(/[^A-Za-z0-9_-]/g, '_');
  }

  renderRow(list, group, row) {
    const { node, key, children } = row;
    const open = children.length > 0 && (row.forceOpen || this.opened.has(key));
    const id = this.domId(key);
    const box = el('input', { type: 'checkbox', id, 'aria-label': `Select ${node.label}`, onchange: (e) => { this.toggle(key, e.target.checked); } });
    this.checks.set(key, { box });
    const twist = children.length
      ? el('button', {
          type: 'button',
          class: 'icon-btn as-twist',
          'data-focus-key': `row:${key}`,
          'aria-expanded': open ? 'true' : 'false',
          'aria-label': `${open ? 'Collapse' : 'Expand'} ${node.label}`,
          onclick: () => {
            if (this.opened.has(key)) this.opened.delete(key);
            else this.opened.add(key);
            this.render();
          },
        }, icon('chevron'))
      : el('span', { class: 'as-spacer' });
    list.appendChild(
      el(
        'li',
        null,
        el('div', { class: 'as-row' }, twist, box, el('span', { class: 'as-label' }, el('label', { for: id, title: node.label }, node.label), this.titlesFor(node)), this.badgesFor(group, node, false), this.barNode(node), el('span', { class: 'as-dur' }, fmtDuration(node.seconds))),
        open
          ? el(
              'ul',
              { class: 'as-list' },
              children.map((c) => {
                if (isNestedNode(c.node)) return this.nestedRow(c);
                const cid = this.domId(c.key);
                const cbox = el('input', { type: 'checkbox', id: cid, 'aria-label': `Select ${c.node.label}`, onchange: (e) => this.toggle(c.key, e.target.checked) });
                this.checks.set(c.key, { box: cbox });
                return el(
                  'li',
                  null,
                  el('div', { class: 'as-row is-detail' }, cbox, el('span', { class: 'as-label' }, el('label', { for: cid, title: c.node.residual ? RESIDUAL_HINT : c.node.label }, c.node.label), this.titlesFor(c.node)), this.badgesFor(group, c.node, true), this.branchLinkButton(c.node), el('span', { class: 'as-dur' }, fmtDuration(c.node.seconds))),
                );
              }),
            )
          : null,
      ),
    );
  }

  /**
   * What the pages of a row were called (the tab titles), after its address: the address alone often says nothing, e.g. a
   * document in a file service. The most used title is shown, the others and their times are in the tooltip.
   */
  titlesFor(node) {
    const titles = Array.isArray(node && node.titles) ? node.titles.filter((t) => t && typeof t.title === 'string' && t.title) : [];
    if (!titles.length) return null;
    const more = titles.length > 1 ? ` +${titles.length - 1}` : '';
    const all = titles.map((t) => `${t.title} (${fmtDuration(num(t.seconds))})`).join('\n');
    return el('span', { class: 'as-titles muted', title: `Page titles:\n${all}` }, ` · ${titles[0].title}${more}`);
  }

  /** A row for what was in front during a meeting: no checkbox (it is assigned with the meeting), and it says why. */
  nestedRow(c) {
    const sw = el('span', { class: 'as-sw', 'aria-hidden': 'true' });
    sw.style.background = appColor(c.node.app || 'other');
    return el(
      'li',
      null,
      el('div', { class: 'as-row is-detail is-nested', title: NESTED_HINT }, sw, el('span', { class: 'as-label' }, el('span', { title: c.node.label }, c.node.label)), this.badgesFor(null, c.node, true), el('span', { class: 'as-dur' }, fmtDuration(c.node.seconds))),
    );
  }

  toggle(key, on) {
    if (on) this.selected.add(key);
    else this.selected.delete(key);
    this.syncChecks();
  }

  /** Reflect the selection in every checkbox without rebuilding the tree (keeps keyboard focus). */
  syncChecks() {
    for (const [key, entry] of this.checks) {
      if (key.startsWith('group:')) {
        const n = entry.keys.filter((k) => this.selected.has(k)).length;
        entry.box.checked = n > 0 && n === entry.keys.length;
        entry.box.indeterminate = n > 0 && n < entry.keys.length;
      } else {
        entry.box.checked = this.selected.has(key);
      }
    }
    this.onChange();
  }

  clearSelection() {
    this.selected = new Set();
    this.syncChecks();
  }

  selectVisible() {
    for (const k of visibleContextKeys(this.filtered())) this.selected.add(k);
    this.syncChecks();
  }

  expandAll(open) {
    const f = this.filtered();
    this.opened = new Set();
    this.closedGroups = new Set();
    if (open) for (const g of f.groups) for (const row of g.rows) if (row.children.length) this.opened.add(row.key);
    this.render();
  }
}
