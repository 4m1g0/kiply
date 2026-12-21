// The global shortcuts must work from a ticked checkbox (Assign: tick rows, press a) but never while typing text.
// Run: node --test tests/js/shell-keys.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { isTypingTarget } from '../../kiply/web/shell_logic.js';

const input = (type) => ({ tagName: 'INPUT', type });

test('text-entry fields swallow the shortcuts', () => {
  for (const type of ['text', 'search', 'number', 'date', 'datetime-local', 'email', 'password', 'url', 'range', undefined]) {
    assert.equal(isTypingTarget(input(type)), true, String(type));
  }
  assert.equal(isTypingTarget({ tagName: 'TEXTAREA' }), true);
  assert.equal(isTypingTarget({ tagName: 'select' }), true);
  assert.equal(isTypingTarget({ tagName: 'DIV', isContentEditable: true }), true);
});

test('checkboxes, radios and buttons do not: "a" after ticking a row must open the assign dialog', () => {
  for (const type of ['checkbox', 'radio', 'button', 'submit', 'reset', 'file', 'color', 'CHECKBOX']) {
    assert.equal(isTypingTarget(input(type)), false, type);
  }
  assert.equal(isTypingTarget({ tagName: 'BUTTON' }), false);
  assert.equal(isTypingTarget({ tagName: 'DIV' }), false);
  assert.equal(isTypingTarget(null), false);
  assert.equal(isTypingTarget({}), false);
});
