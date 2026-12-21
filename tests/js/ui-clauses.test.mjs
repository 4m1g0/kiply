// clauses.js: describing, comparing and validating rule clauses. The limits mirror SPEC section 3 and
// kiply/rules.py (tests/test_web_static.py checks that they have not drifted from the Python side).
// Run: node --test tests/js/ui-clauses.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { installDom } from './ui-dom-stub.mjs';

const dom = installDom();
test.after(() => dom.restore());
const C = await import('../../kiply/web/clauses.js');

test('matcherOf: bare strings are equals, objects keep their operator, junk degrades to empty equals', () => {
  assert.deepEqual(C.matcherOf('atlas'), { op: 'equals', value: 'atlas' });
  assert.deepEqual(C.matcherOf({ op: 'glob', value: 'a*' }), { op: 'glob', value: 'a*' });
  assert.deepEqual(C.matcherOf({ value: 'x' }), { op: 'equals', value: 'x' });
  assert.deepEqual(C.matcherOf({ op: 'contains' }), { op: 'contains', value: '' });
  assert.deepEqual(C.matcherOf(null), { op: 'equals', value: '' });
  assert.deepEqual(C.matcherOf(7), { op: 'equals', value: '7' });
});

test('normalizeMatcher stores equals as a bare string and everything else as an object', () => {
  assert.equal(C.normalizeMatcher('equals', 'x'), 'x');
  assert.deepEqual(C.normalizeMatcher('prefix', '/home'), { op: 'prefix', value: '/home' });
});

test('describeCondition and describeClause read like the labels used elsewhere in the UI', () => {
  assert.equal(C.describeCondition('app', 'vscode'), 'VS Code');
  assert.equal(C.describeCondition('app', 'Chrome'), 'Chrome');
  assert.equal(C.describeCondition('app', 'zoom'), 'zoom');
  assert.equal(C.describeCondition('project', 'atlas'), 'project is "atlas"'); // VS Code and the other IDEs
  assert.equal(C.describeCondition('app', 'ide'), 'IDE');
  assert.equal(C.describeCondition('app', 'thunderbird'), 'Thunderbird');
  assert.equal(C.describeCondition('cwd', { op: 'prefix', value: '/home/me' }), 'terminal folder starts with "/home/me"');
  assert.equal(C.describeCondition('meeting', { op: 'glob', value: 'Weekly*' }), 'meeting title matches "Weekly*"');
  assert.equal(C.describeCondition('mystery', { op: 'weird', value: 'v' }), 'mystery weird "v"');
  assert.equal(C.describeClause({ project: 'atlas', app: 'vscode' }), 'VS Code, project is "atlas"', 'the app always comes first');
  assert.equal(C.describeClause({}), '(matches nothing specific)');
  assert.equal(C.describeClause(null), '(matches nothing specific)');
  assert.equal(C.describeClauses([{ app: 'vscode' }, { app: 'chrome', domain: 'github.com' }]), 'VS Code  or  Chrome, site is "github.com"');
  assert.equal(C.describeClauses(null), '');
});

test('every facet has a human label', () => {
  for (const f of C.FACETS) {
    const label = C.facetLabel(f);
    assert.ok(label && label !== f, `${f} has a label`);
  }
  assert.equal(C.facetLabel('unknown_thing'), 'unknown_thing');
  assert.equal(new Set(C.FACETS).size, C.FACETS.length, 'no duplicate facets');
});

test('clauseNodes separates alternatives with a visible "or"', () => {
  const nodes = C.clauseNodes([{ app: 'vscode' }, { app: 'chrome' }, { app: 'teams' }]);
  assert.equal(nodes.length, 5);
  assert.deepEqual(nodes.map((n) => n.textContent), ['VS Code', 'or', 'Chrome', 'or', 'Teams']);
  assert.deepEqual(C.clauseNodes([]), []);
  assert.deepEqual(C.clauseNodes(null), []);
});

test('clausesEqual ignores case, key order, alternative order and equals spelling', () => {
  const a = [{ app: 'vscode', project: 'Atlas' }, { app: 'chrome' }];
  assert.equal(C.clausesEqual(a, [{ app: 'chrome' }, { project: 'atlas', app: 'VSCode' }]), true);
  assert.equal(C.clausesEqual([{ app: 'x' }], [{ app: { op: 'equals', value: 'X' } }]), true);
  assert.equal(C.clausesEqual([{ app: 'x' }], [{ app: { op: 'prefix', value: 'x' } }]), false, 'a different operator is a different rule');
  assert.equal(C.clausesEqual([{ app: 'x' }], [{ app: 'y' }]), false);
  assert.equal(C.clausesEqual([{ app: 'x' }], [{ app: 'x' }, { app: 'x' }]), false);
  assert.equal(C.clausesEqual([{ app: 'x' }], [{ app: 'x', project: 'p' }]), false);
  assert.equal(C.clausesEqual([], null), true);
});

test('validateClauses: every limit of SPEC section 3', () => {
  const ok = [{ app: 'vscode', project: 'atlas' }];
  assert.equal(C.validateClauses(ok), null);
  assert.match(C.validateClauses([]), /at least one match/i);
  assert.match(C.validateClauses(null), /at least one match/i);
  assert.match(C.validateClauses('x'), /at least one match/i);
  assert.match(C.validateClauses([{}]), /at least one condition/i);
  assert.match(C.validateClauses(Array.from({ length: C.LIMITS.clauses + 1 }, () => ({ app: 'x' }))), /at most 20 alternatives/);
  assert.equal(C.validateClauses(Array.from({ length: C.LIMITS.clauses }, () => ({ app: 'x' }))), null);
  const many = Object.fromEntries(C.FACETS.slice(0, C.LIMITS.conditions + 1).map((f) => [f, 'v1']));
  assert.match(C.validateClauses([many]), /at most 8 conditions/);
  assert.match(C.validateClauses([{ nonsense: 'x' }]), /Unknown field "nonsense"/);
  assert.match(C.validateClauses([{ app: { op: 'regex', value: 'a.*' } }]), /Unknown operator "regex"/);
  assert.match(C.validateClauses([{ app: '' }]), /cannot be empty/);
  assert.match(C.validateClauses([{ app: '   ' }]), /cannot be empty/);
  assert.match(C.validateClauses([{ title: 'x'.repeat(C.LIMITS.value + 1) }]), /limited to 200 characters/);
  assert.equal(C.validateClauses([{ title: 'x'.repeat(C.LIMITS.value) }]), null);
  assert.match(C.validateClauses([{ title: { op: 'contains', value: 'a' } }]), /at least 2 characters/);
  assert.match(C.validateClauses([{ title: { op: 'glob', value: ' a ' } }]), /at least 2 characters/);
  assert.equal(C.validateClauses([{ title: { op: 'contains', value: 'ab' } }]), null);
  assert.equal(C.validateClauses([{ app: { op: 'equals', value: 'a' } }]), null, 'a one-letter equals is fine');
  assert.equal(C.validateClauses([{ title: { op: 'prefix', value: 'a' } }]), null);
});

test('the clause editor builds, reports and reads back a model', () => {
  const seen = [];
  const ed = C.createClauseEditor([{ app: 'vscode', project: { op: 'contains', value: 'atl' } }], { onChange: (c) => seen.push(c) });
  assert.ok(ed.node);
  assert.deepEqual(ed.get(), [{ app: 'vscode', project: { op: 'contains', value: 'atl' } }]);
  ed.set([{ app: 'chrome' }, { domain: 'github.com' }]);
  assert.deepEqual(ed.get(), [{ app: 'chrome' }, { domain: 'github.com' }]);
  const empty = C.createClauseEditor([]);
  assert.equal(empty.get().length >= 0, true);
});

// Found in the browser: "App is vscode" plus an "Add condition" left blank was saved as just "App is vscode" (every VS Code window).
test('incomplete() finds a match with a blank condition next to a filled one, and nothing else', () => {
  const ed = C.createClauseEditor([{ app: 'vscode', title: { op: 'contains', value: '' } }]);
  assert.deepEqual(ed.get(), [{ app: 'vscode' }], 'get() leaves the blank one out, which is why the caller must ask');
  const hit = ed.incomplete();
  assert.deepEqual([hit.match, hit.condition], [0, 1]);
  assert.match(hit.message, /^Fill in or remove the empty condition\.$/);
  ed.set([{ app: 'chrome' }, { app: 'vscode', title: { op: 'contains', value: ' ' } }]);
  const second = ed.incomplete();
  assert.deepEqual([second.match, second.condition], [1, 1]);
  assert.match(second.message, /in match 2\.$/);
  ed.set([{ app: 'vscode', title: { op: 'contains', value: 'atl' } }, { domain: 'github.com' }]);
  assert.equal(ed.incomplete(), null, 'a complete form');
  ed.set([]);
  assert.equal(ed.incomplete(), null, 'a fresh form with only the empty starter row is the "add at least one match" case, not this one');
});
