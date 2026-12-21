// "Activities in this range": what the selection on the Day timeline contains, as the same tree the Assign view shows
// (app -> context -> detail, for example Chrome -> github.com -> the repositories) with the same checkboxes, so the user ticks
// what to assign BEFORE pressing "Assign to work package…", exactly as on the Assign screen but for the selected time.
//
// The tree comes from GET /api/activities with `start` and `end`, so the nodes, their grouping and their assignment badges are those
// of the Assign view, cut to the selected time. Rendering and ticking are the shared ActivityTree; this module adds the panel around it.

import { el } from './ui.js';
import { ActivityTree } from './activity_tree.js';

/** At most this many rows (contexts and their details) are opened for the user at first; a longer tree opens only its apps. */
export const AUTO_OPEN_LINES = 30;

/** How many rows `tree` shows when everything is open: contexts plus their details. */
export function treeLines(tree) {
  let lines = 0;
  for (const g of (tree && tree.groups) || []) {
    for (const n of (g && g.nodes) || []) lines += 1 + ((n && n.children) || []).length;
  }
  return lines;
}

/** True when the daemon's answer holds at least one context to show. */
export function hasActivities(tree) {
  return ((tree && tree.groups) || []).some((g) => g && Array.isArray(g.nodes) && g.nodes.some((n) => n && n.label));
}

/**
 * The panel: a title, the tree tools and the tree itself. `onChange` runs whenever the ticks change.
 * Returns {node, tree, setTree(answer), reset(), hasRows, scrollTop}.
 */
export function createRangePanel({ onChange = () => {} } = {}) {
  const filters = { unassignedOnly: false };
  const body = el('div', { class: 'tl-act-body' });
  const tree = new ActivityTree(body, {
    idPrefix: 'ra',
    filter: () => ({ unassignedOnly: filters.unassignedOnly }),
    onChange,
    emptyNone: ['No activity in this selection', 'Idle, locked and untracked time is not listed.'],
    emptyFiltered: ['Nothing is unassigned here', 'Untick "Unassigned only" to see everything in the selection.'],
  });
  const unassigned = el('input', { type: 'checkbox', id: 'ra-unassigned', onchange: (e) => { filters.unassignedOnly = e.target.checked; tree.render(); } });
  const tools = el(
    'div',
    { class: 'tl-act-tools' },
    el('label', { class: 'check', for: 'ra-unassigned' }, unassigned, el('span', null, 'Unassigned only')),
    el('span', { class: 'row gap' },
      el('button', { type: 'button', class: 'btn btn-small', onclick: () => tree.selectVisible() }, 'Select visible'),
      el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => tree.expandAll(true) }, 'Expand all'),
      el('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => tree.expandAll(false) }, 'Collapse all'),
    ),
  );
  const HINT_RANGE = 'Tick what you want to assign, then use the buttons below. Nothing ticked means the whole selection.';
  const HINT_DAY = 'Tick what you want to assign, then use the buttons below. Nothing is assigned until something is ticked.';
  const hint = el('p', { class: 'muted small tl-act-hint' }, HINT_RANGE);
  const node = el(
    'div',
    { class: 'tl-act', 'aria-label': 'Activities in this range' },
    el('h4', { class: 'tl-act-title' }, 'Activities in this range'),
    hint,
    tools,
    body,
  );
  return {
    node,
    tree,
    hasRows: false,
    /** How far the list is scrolled. A node that leaves the page forgets it, so whoever rebuilds around the panel carries it over. */
    get scrollTop() {
      return body.scrollTop || 0;
    },
    set scrollTop(value) {
      body.scrollTop = value;
    },
    /** The whole day is listed because nothing is selected: nothing ticked then assigns nothing, not "the whole selection". */
    setWholeDay(on) {
      hint.textContent = on ? HINT_DAY : HINT_RANGE;
    },
    /** Show the daemon's answer. `open` says whether to expand the contexts (the caller decides once per range). */
    setTree(answer, { open = false } = {}) {
      this.hasRows = hasActivities(answer);
      tree.setTree(answer);
      if (open && treeLines(answer) <= AUTO_OPEN_LINES) tree.expandAll(true);
    },
    /** A new range: forget the old tree, its ticks and what was open. */
    reset() {
      this.hasRows = false;
      filters.unassignedOnly = false;
      unassigned.checked = false;
      tree.reset();
    },
  };
}
