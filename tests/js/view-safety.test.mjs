// Static safety checks on the dataviz layer and the three views: DOM is built with el()/svgEl() only, there is
// no dynamic code evaluation, no inline event handler attributes, and nothing talks to the network on its own.
// Run: node --test tests/js/view-safety.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'kiply', 'web');
const FILES = ['charts.js', 'activity_tree.js', 'range_activities.js', 'tree_nodes.js', 'proposals.js', 'screenshots.js', 'views/timeline.js', 'views/open_windows.js', 'views/assign.js'];

/** Source with comments and string/template contents blanked, so the checks look at code, not at prose. */
function stripped(src) {
  let out = '';
  let i = 0;
  const n = src.length;
  while (i < n) {
    const c = src[i];
    const d = src[i + 1];
    if (c === '/' && d === '/') {
      while (i < n && src[i] !== '\n') i += 1;
    } else if (c === '/' && d === '*') {
      i += 2;
      while (i < n && !(src[i] === '*' && src[i + 1] === '/')) i += 1;
      i += 2;
    } else if (c === '"' || c === "'" || c === '`') {
      const q = c;
      out += q;
      i += 1;
      while (i < n && src[i] !== q) {
        if (src[i] === '\\') i += 1;
        else if (q === '`' && src[i] === '$' && src[i + 1] === '{') {
          // keep template expressions as code
          let depth = 0;
          i += 1;
          out += ' ';
          while (i < n) {
            if (src[i] === '{') depth += 1;
            if (src[i] === '}') {
              depth -= 1;
              if (depth === 0) break;
            }
            out += src[i];
            i += 1;
          }
        }
        i += 1;
      }
      out += q;
      i += 1;
    } else {
      out += c;
      i += 1;
    }
  }
  return out;
}

const read = (f) => readFileSync(join(root, f), 'utf8');

for (const file of FILES) {
  const src = read(file);
  const code = stripped(src);

  test(`${file}: no HTML-string DOM APIs`, () => {
    for (const bad of ['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'createContextualFragment', 'DOMParser', 'srcdoc']) {
      assert.equal(code.includes(bad), false, `${file} must not use ${bad}`);
    }
  });

  test(`${file}: no dynamic code evaluation`, () => {
    assert.doesNotMatch(code, /\beval\s*\(/);
    assert.doesNotMatch(code, /\bnew\s+Function\b/);
    assert.doesNotMatch(code, /\bFunction\s*\(/);
    assert.doesNotMatch(code, /\bset(Timeout|Interval)\s*\(\s*['"`]/);
    assert.doesNotMatch(code, /\bimport\s*\(\s*[^'"`)\s]/, 'only static dynamic-import specifiers');
  });

  test(`${file}: no inline event-handler attributes written as strings`, () => {
    // onclick: (e) => ... as an el() property is fine (applyAttrs turns it into addEventListener);
    // an attribute STRING such as setAttribute('onclick', ...) or "<a onclick=" is not.
    assert.doesNotMatch(src, /setAttribute\(\s*['"`]on[a-z]+['"`]/i);
    assert.doesNotMatch(src, /<[a-z][^>]*\son[a-z]+\s*=/i, 'no inline handler inside markup text');
    assert.doesNotMatch(src, /javascript:/i);
  });

  test(`${file}: no remote resources, no direct network API`, () => {
    assert.doesNotMatch(src, /https?:\/\/(?!www\.w3\.org\/2000\/svg)/, 'no hard-coded http(s) URLs (the SVG namespace is the only one allowed)');
    assert.doesNotMatch(code, /\bfetch\s*\(/, 'views go through api.js');
    assert.doesNotMatch(code, /\bXMLHttpRequest\b|\bWebSocket\b|\bsendBeacon\b|\bEventSource\b/);
    assert.doesNotMatch(src, /@import|url\(\s*['"]?https?:/i, 'no CSS imports or remote url()');
  });

  test(`${file}: nothing is written to storage or the console with user data`, () => {
    assert.doesNotMatch(code, /\blocalStorage\b|\bsessionStorage\b|\bdocument\.cookie\b|\bindexedDB\b/);
    assert.doesNotMatch(code, /\bconsole\.(log|info|debug|warn|error|trace|dir)\b/);
    assert.doesNotMatch(code, /\bdebugger\b/);
  });

  test(`${file}: no user-facing text outside English (no accented letters in UI source)`, () => {
    // Typographic marks (· – … → ≥ ⚠ ◆) are fine; accented Latin letters would hint at Spanish strings.
    assert.doesNotMatch(src, /[áéíóúñÁÉÍÓÚÑ¿¡]/);
  });
}

test('the CSS written by the dataviz layer has no remote loads and selects dark mode three ways', () => {
  const src = read('charts.js');
  assert.match(src, /prefers-color-scheme:\s*dark/);
  assert.match(src, /:root\[data-theme="dark"\]/);
  assert.match(src, /\.dark/);
  assert.doesNotMatch(src, /@font-face|@import/);
});

test('the three views import only from the shell modules they are allowed to use', () => {
  const allowed = new Set(['../api.js', '../ui.js', '../charts.js', '../clauses.js', '../range_activities.js', '../proposals.js', '../activity_tree.js', '../tree_nodes.js', '../screenshots.js', './tree_nodes.js', './activity_tree.js', './ui.js', './charts.js', './open_windows.js', './api.js', './clauses.js']);
  for (const file of FILES) {
    const src = read(file);
    for (const m of src.matchAll(/^\s*import\s[^;]*?from\s+['"]([^'"]+)['"]/gm)) {
      assert.ok(allowed.has(m[1]), `${file} imports ${m[1]}`);
    }
  }
});
