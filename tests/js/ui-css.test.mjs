// styles.css design tokens: WCAG contrast of the text/background pairs the UI really uses, in the light theme, the
// automatic dark theme (prefers-color-scheme) and the manual dark theme (data-theme="dark"), and a drift check
// between the two dark blocks. Run: node --test tests/js/ui-css.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const css = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'kiply', 'web', 'styles.css'), 'utf8');

/** Text of the first block that starts with `opener` (braces are balanced inside token blocks). */
function block(opener) {
  const start = css.indexOf(opener);
  assert.ok(start >= 0, `styles.css has "${opener}"`);
  let depth = 0;
  for (let i = css.indexOf('{', start); i < css.length; i += 1) {
    if (css[i] === '{') depth += 1;
    else if (css[i] === '}') {
      depth -= 1;
      if (depth === 0) return css.slice(css.indexOf('{', start) + 1, i);
    }
  }
  throw new Error(`unterminated block ${opener}`);
}

function vars(text) {
  const out = {};
  for (const m of text.matchAll(/--([\w-]+):\s*([^;]+);/g)) out[m[1]] = m[2].trim();
  return out;
}

const light = vars(block(':root {'));
const autoDark = { ...light, ...vars(block(':root:where(:not([data-theme="light"]))')) };
const forcedDark = { ...light, ...vars(block(':root[data-theme="dark"]')) };
const themes = { light, 'dark (automatic)': autoDark, 'dark (manual)': forcedDark };

function rgb(hex) {
  const m = /^#([0-9a-f]{6})$/i.exec(hex);
  assert.ok(m, `${hex} is a 6 digit hex colour`);
  return [0, 2, 4].map((i) => parseInt(m[1].slice(i, i + 2), 16) / 255);
}
function luminance(hex) {
  const [r, g, b] = rgb(hex).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

test('the contrast helper is right (black on white is 21:1)', () => {
  assert.ok(Math.abs(contrast('#000000', '#ffffff') - 21) < 0.01);
  assert.ok(Math.abs(contrast('#777777', '#ffffff') - 4.48) < 0.05);
});

test('the two dark blocks define the same tokens', () => {
  const a = vars(block(':root:where(:not([data-theme="light"]))'));
  const b = vars(block(':root[data-theme="dark"]'));
  assert.deepEqual(a, b, 'edit both dark blocks together');
});

// [foreground token, background token, minimum ratio, what it is]
const TEXT = [
  ['ink', 'page', 7, 'body text on the page'],
  ['ink', 'surface', 7, 'body text on cards'],
  ['ink', 'surface-2', 7, 'text on tinted rows and code'],
  ['ink', 'surface-3', 4.5, 'text on pressed controls'],
  ['ink-2', 'page', 4.5, 'secondary text on the page'],
  ['ink-2', 'surface', 4.5, 'secondary text on cards'],
  ['ink-2', 'surface-2', 4.5, 'secondary text on tinted rows'],
  ['link', 'surface', 4.5, 'links on cards'],
  ['link', 'page', 4.5, 'links on the page'],
  ['link', 'info-bg', 4.5, 'links inside the info notice'],
  ['primary-fg', 'primary', 4.5, 'primary button label'],
  ['primary-fg', 'primary-hover', 4.5, 'primary button label on hover'],
  ['ok-ink', 'surface', 4.5, 'success text on cards'],
  ['ok-ink', 'ok-bg', 4.5, 'success text on its tint'],
  ['warn-ink', 'surface', 4.5, 'warning text on cards'],
  ['warn-ink', 'warn-bg', 4.5, 'warning text on its tint'],
  ['crit-ink', 'surface', 4.5, 'error text on cards'],
  ['crit-ink', 'crit-bg', 4.5, 'error text on its tint'],
  ['ink', 'info-bg', 7, 'text in the info notice'],
  ['ink', 'ok-bg', 7, 'text in the success panel'],
  ['ink', 'warn-bg', 7, 'text in the warning panel'],
  ['ink', 'crit-bg', 7, 'text in the error panel'],
  ['ink', 'neutral-bg', 7, 'text in neutral badges'],
  ['amber-fg', 'warn', 4.5, 'the amber "Unassigned" button'],
];

for (const [name, theme] of Object.entries(themes)) {
  test(`text contrast in the ${name} theme`, () => {
    const failures = [];
    for (const [fg, bg, min, what] of TEXT) {
      if (!(fg in theme) || !(bg in theme)) {
        failures.push(`${what}: token --${!(fg in theme) ? fg : bg} is missing`);
        continue;
      }
      const ratio = contrast(theme[fg], theme[bg]);
      if (ratio < min) failures.push(`${what}: --${fg} on --${bg} is ${ratio.toFixed(2)}:1, needs ${min}:1`);
    }
    assert.deepEqual(failures, []);
  });

  test(`the heat ramp prints readable numbers in the ${name} theme`, () => {
    const failures = [];
    for (let i = 0; i <= 6; i += 1) {
      const ratio = contrast(theme[`heat-ink-${i}`], theme[`heat-${i}`]);
      if (ratio < 4.5) failures.push(`heat ${i}: ${ratio.toFixed(2)}:1`);
    }
    assert.deepEqual(failures, []);
    const lum = Array.from({ length: 7 }, (_, i) => luminance(theme[`heat-${i}`]));
    const sorted = [...lum].sort((a, b) => a - b);
    assert.ok(JSON.stringify(lum) === JSON.stringify(sorted) || JSON.stringify(lum) === JSON.stringify([...sorted].reverse()), 'the ramp is monotonic in lightness (sequential, not categorical)');
  });

  test(`controls and marks stand out from their surface in the ${name} theme (3:1)`, () => {
    const failures = [];
    for (const [fg, bg, what] of [['field-border', 'surface', 'form field border'], ['focus', 'surface', 'focus ring on cards'], ['focus', 'page', 'focus ring on the page'], ['bar', 'surface', 'chart bars'], ['primary', 'surface', 'primary button'], ['ok', 'surface', 'success mark']]) {
      const ratio = contrast(theme[fg], theme[bg]);
      if (ratio < 3) failures.push(`${what}: --${fg} on --${bg} is ${ratio.toFixed(2)}:1`);
    }
    assert.deepEqual(failures, []);
  });
}

test('the stylesheet has the print, forced-colors and reduced-motion branches', () => {
  assert.match(css, /@media \(forced-colors: active\)/);
  assert.match(css, /@media print/);
  assert.match(css, /@media \(prefers-reduced-motion: reduce\)/);
  assert.match(css, /:focus-visible/);
});

test('phone layout: the five nav links fit one line at 390 px (measured in headless Chrome: 378 px needed before, 366 px available)', () => {
  const phone = block('@media (max-width: 480px)');
  assert.match(phone, /\.nav\s*\{[^}]*gap:\s*0/, 'no gap between the links');
  const m = /\.nav a\s*\{[^}]*padding:\s*6px\s+(\d+)px/.exec(phone);
  assert.ok(m && Number(m[1]) <= 7, 'link padding of at most 7px on each side');
  const tablet = block('@media (max-width: 760px)');
  assert.match(tablet, /\.nav\s*\{[^}]*overflow-x:\s*auto/, 'a narrower phone still scrolls the nav rather than the page');
});

// --- found by driving the real UI -------------------------------------------------------------------------------

test('text containers that show external text are isolated for bidi and form fields start at the top of their cell', () => {
  const rule = (selector) => {
    const m = new RegExp(`(?:^|\\n)${selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\{([^}]*)\\}`).exec(css);
    assert.ok(m, `styles.css has a rule for ${selector}`);
    return m[1];
  };
  assert.match(rule('.break'), /unicode-bidi:\s*isolate/, 'an unterminated bidi override in a subject or title must not reorder the numbers next to it');
  assert.match(rule('.field'), /align-content:\s*start/, 'spare height of a taller neighbour must not open a gap between a label and its control');
});

test('the action of an empty state is centred under its text', () => {
  const m = /(?:^|\n)\.empty \.row\s*\{([^}]*)\}/.exec(css);
  assert.ok(m, 'styles.css has a rule for .empty .row');
  assert.match(m[1], /justify-content:\s*center/);
});

test('radio options in a group line up at the top even when one of them carries a small note', () => {
  const m = /(?:^|\n)\.row\[role="radiogroup"\]\s*\{([^}]*)\}/.exec(css);
  assert.ok(m, 'styles.css has a rule for .row[role="radiogroup"]');
  assert.match(m[1], /align-items:\s*flex-start/);
});

// Found in the browser: the bottom-centre toast covered the sticky action bar of Assign and Push, so "Undo" could not be clicked
// while rows were still selected.
test('toasts sit above the sticky action bar while one is shown', () => {
  assert.match(css, /body:has\(\.sticky-bar:not\(\[hidden\]\)\)\s+\.toasts\s*\{[^}]*bottom:\s*\d+px/, 'wide screens');
  assert.match(css, /@media \(max-width: 640px\)\s*\{\s*body:has\(\.sticky-bar:not\(\[hidden\]\)\)\s+\.toasts\s*\{[^}]*bottom:\s*\d+px/, 'phones, where the bar is taller');
});
