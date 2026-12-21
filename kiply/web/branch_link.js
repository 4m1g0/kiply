// "Link this branch to a work package": a rule limited to one branch of one repository, in any app, that the daemon closes by itself
// when the branch is merged into the repository's default branch or deleted (SPEC 7.6, `until_branch`). Offered on a branch detail row
// of the activities tree and on a suggestion that is one branch of one repository: both carry `branch_link` {repo_path, branch, wp_hint}.
//
// The repository is only read by the daemon (git for-each-ref / merge-base): nothing is written to it or to its git config.

import { get, post, del, ApiError } from './api.js';
import { createWpPicker, normalizeWp, wpTitle } from './wp_picker.js';
import { el, clear, icon, field, uid, openDialog, toast, announceChange, fmtDuration, todayStr, addDays, mondayOf, shortText, isolate } from './ui.js';

/** A `branch_link` the dialog can use, or null. */
export function validLink(link) {
  if (!link || typeof link !== 'object') return null;
  const { repo_path: repo, branch } = link;
  if (typeof repo !== 'string' || !repo.startsWith('/') || typeof branch !== 'string' || !branch) return null;
  const hint = link.wp_hint && typeof link.wp_hint === 'object' && /^[A-Za-z0-9-]{1,40}$/.test(String(link.wp_hint.value || '')) ? { kind: link.wp_hint.kind, value: String(link.wp_hint.value) } : null;
  return { repo_path: repo, branch, wp_hint: hint };
}

/** The last path segment of the repository ("atlas" for /home/u/projects/atlas). */
export function repoName(repoPath) {
  const parts = String(repoPath || '').split('/').filter(Boolean);
  return parts.length ? parts[parts.length - 1] : String(repoPath || '');
}

/** Body of POST /api/rules for a branch link. `from` is 'all' (every unpushed day) or 'monday' (the Monday of this week). */
export function branchLinkBody(link, wp, from = 'all', today = todayStr()) {
  return {
    name: `Branch ${link.branch}`.slice(0, 120),
    action: 'assign',
    wp: { id: wp.id },
    until_branch: { repo_path: link.repo_path, branch: link.branch },
    applies_from: from === 'monday' ? mondayOf(today) : null,
    applies_until: null,
  };
}

/**
 * @param {{repo_path: string, branch: string, wp_hint?: {kind: string, value: string}|null}} rawLink
 * @param {{candidates?: object[], label?: string, seconds?: number}} options candidates (suggestion candidates) fill the
 *   "Suggestions" tab of the picker and preselect the first; otherwise the work package the branch name hints at is looked up.
 * @returns {Promise<{changed: boolean, rule?: object}>}
 */
export function openBranchLinkDialog(rawLink, { candidates = null, seconds = 0 } = {}) {
  return new Promise((resolve) => {
    const link = validLink(rawLink);
    if (!link) {
      resolve({ changed: false });
      return;
    }
    const m = { wp: null, from: 'all', busy: false, changed: false, rule: null };
    const fromCandidates = Array.isArray(candidates) ? candidates.map(normalizeWp).filter(Boolean) : [];
    let hinted = null;
    const suggestions = fromCandidates.length || link.wp_hint ? async () => (fromCandidates.length ? fromCandidates : hinted ? [hinted] : []) : undefined;
    const picker = createWpPicker({ suggestions, selected: fromCandidates[0] || null, onSelect: (wp) => { m.wp = wp; clear(errorBox); scheduleImpact(); } });
    m.wp = fromCandidates[0] || null;
    const errorBox = el('div', { role: 'alert' });
    const impactBox = el('p', { class: 'muted small', 'aria-live': 'polite' });
    const fromName = uid('bl');
    const fromBox = el('fieldset', null, el('legend', null, 'Apply from'),
      el('div', { class: 'stack-tight' },
        el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, checked: true, onchange: () => { m.from = 'all'; scheduleImpact(); } }), 'All unpushed time on this branch (recommended)'),
        el('label', { class: 'check' }, el('input', { type: 'radio', name: fromName, onchange: () => { m.from = 'monday'; scheduleImpact(); } }), 'From Monday of this week')));
    const submitBtn = el('button', { type: 'submit', class: 'btn btn-primary' }, 'Link branch');
    const root = el('form', { class: 'stack', novalidate: true, onsubmit: (e) => { e.preventDefault(); submit(); } },
      el('p', null, 'Time on branch ', el('strong', { class: 'break' }, link.branch), ' of ', el('strong', { class: 'break', title: link.repo_path }, repoName(link.repo_path)),
        seconds ? ` (${fmtDuration(seconds)} in this view)` : '', ', in any app, goes to the work package you choose.'),
      el('p', { class: 'muted small break' }, `The rule stops by itself when the branch is merged into the default branch of ${link.repo_path} or deleted; the time before keeps its work package. Kiply only reads the repository.`),
      field('Work package', picker.node, { wide: true }),
      fromBox,
      impactBox,
      errorBox,
      el('div', { class: 'dlg-actions' }, el('button', { type: 'button', class: 'btn', onclick: () => handle.close() }, 'Cancel'), submitBtn));

    let impactTimer = null;
    let impactSeq = 0;
    function scheduleImpact() {
      clearTimeout(impactTimer);
      impactTimer = setTimeout(runImpact, 300);
    }

    async function runImpact() {
      const seq = ++impactSeq;
      clear(impactBox);
      if (!m.wp) return;
      const body = branchLinkBody(link, m.wp, m.from);
      try {
        const r = await post('/api/rules/preview', { clauses: [{ repo_path: link.repo_path, branch: link.branch }], action: 'assign', wp: body.wp, applies_from: body.applies_from, from: body.applies_from || addDays(todayStr(), -180), to: todayStr() });
        if (seq !== impactSeq) return;
        const total = Number(r.seconds || 0);
        const n = Number(r.unpushed_days || Object.keys(r.days || {}).length || 0);
        impactBox.append(icon('info'), total ? ` This assigns ${fmtDuration(total)} over ${n} unpushed day${n === 1 ? '' : 's'} now.` : ' It does not match recorded unpushed time yet; it applies to new time on the branch.');
      } catch {
        /* no impact line: linking still works */
      }
    }

    async function loadHint() {
      if (fromCandidates.length || !link.wp_hint) return;
      try {
        const r = await get(`/api/op/work-packages/${encodeURIComponent(link.wp_hint.value)}`);
        hinted = normalizeWp(r && r.work_package);
        if (hinted && !m.wp && !m.busy) picker.setSelected(hinted);
      } catch {
        /* the hint is a convenience: the picker works without it */
      }
    }

    function fail(message) {
      clear(errorBox);
      errorBox.append(el('div', { class: 'notice notice-error' }, icon('x'), el('p', null, shortText(message))));
    }

    async function submit() {
      if (m.busy) return;
      clear(errorBox);
      if (!m.wp) return fail('Choose the work package for this branch.');
      m.busy = true;
      submitBtn.disabled = true;
      try {
        const r = await post('/api/rules', branchLinkBody(link, m.wp, m.from));
        m.changed = true;
        m.rule = r && r.rule;
        announceChange();
        const id = m.rule && m.rule.id;
        toast(`Branch ${isolate(link.branch)} linked to ${isolate(wpTitle(m.wp))}. The rule ends when the branch is merged or deleted.`, {
          kind: 'success',
          actionLabel: id ? 'Undo' : undefined,
          onAction: id ? () => undoLink(id) : undefined,
        });
        handle.close();
      } catch (exc) {
        m.busy = false;
        submitBtn.disabled = false;
        fail(exc instanceof ApiError ? exc.message : 'Unexpected error');
      }
    }

    const handle = openDialog(root, { title: 'Link this branch to a work package', wide: true, onClose: () => { clearTimeout(impactTimer); resolve({ changed: m.changed, rule: m.rule || undefined }); } });
    loadHint();
    scheduleImpact();
  });
}

async function undoLink(id) {
  try {
    await del(`/api/rules/${encodeURIComponent(id)}`);
    announceChange();
    toast('Undone. The branch is no longer linked.', { kind: 'success' });
  } catch (exc) {
    toast(`Could not undo: ${exc.message}`, { kind: 'error' });
  }
}
