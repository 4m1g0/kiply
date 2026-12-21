// How a node of the activities tree (GET /api/activities) is told to the user. Shared by the Assign view and the Day view's
// "Activities in this range" panel, so a node reads the same in both.

const num = (v) => (Number.isFinite(v) ? v : 0);

/** The row that holds what no other row of a context names: its rule is the whole context's, so the rows above keep their own. */
export const RESIDUAL_HINT = 'Everything here that no row above names. A rule on it is the whole context\'s rule: rows that have a rule of their own keep it.';

/** What was in front during a meeting (a `nested` child of a meeting node): part of the meeting's time, never assigned alone. */
export const isNestedNode = (node) => !!(node && (node.nested === true || node.level === 'nested'));

export const NESTED_HINT = 'This was in front during the meeting. Its time is part of the meeting: it is counted, assigned and pushed with the meeting, never on its own. To assign it, assign the meeting. (To count work done during meetings separately, turn off "A detected meeting overrides the window in front" in Settings.)';

/**
 * The assignment badge of a node. Counters (assigned/unassigned/ignored/pushed seconds) are authoritative; a node
 * without counters (some detail nodes) falls back to its `assignment` object.
 * kind: unassigned | assigned | pushed | ignored | mixed
 */
export function nodeBadge(node) {
  const a = node.assignment || null;
  if (a && a.mixed) return { kind: 'mixed', text: 'Mixed' };
  const hasCounters = ['assigned_s', 'unassigned_s', 'ignored_s'].some((k) => Number.isFinite(node[k]));
  const label = (a && (a.wp_label || (a.wp_key ? a.wp_key : a.wp_id ? `#${a.wp_id}` : ''))) || '';
  if (!hasCounters) {
    if (!a) return { kind: 'unassigned', text: 'Unassigned' };
    if (a.action === 'ignore') return { kind: 'ignored', text: 'Ignored' };
    return { kind: 'assigned', text: label ? `→ ${label}` : 'Assigned' };
  }
  const assigned = num(node.assigned_s);
  const unassigned = num(node.unassigned_s);
  const ignored = num(node.ignored_s);
  const eps = 1;
  const buckets = [assigned > eps, unassigned > eps, ignored > eps].filter(Boolean).length;
  if (buckets > 1) return { kind: 'mixed', text: 'Mixed' };
  if (unassigned > eps) return { kind: 'unassigned', text: 'Unassigned' };
  if (ignored > eps) return { kind: 'ignored', text: 'Ignored' };
  if (assigned > eps && num(node.pushed_s) >= assigned - eps) return { kind: 'pushed', text: label ? `Pushed → ${label}` : 'Pushed' };
  if (assigned > eps) return { kind: 'assigned', text: label ? `→ ${label}` : 'Assigned' };
  return { kind: 'unassigned', text: 'Unassigned' };
}
