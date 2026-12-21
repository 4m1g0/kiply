// The safe DOM builder of ui.js: everything a window title or an OpenProject message could try to smuggle into
// the page (markup, script, javascript: links, inline handlers) must end up inert.
// Run: node --test tests/js/ui-el.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { installDom, StubText, SVG_NS } from './ui-dom-stub.mjs';

const dom = installDom();
test.after(() => dom.restore());
const UI = await import('../../kiply/web/ui.js');
const { el, svgEl, clear, link, icon, statusMark, badge, errorPanel, field, safeHttpUrl, emptyState, loading } = UI;

const payloads = ['<img src=x onerror=alert(1)>', '<script>alert(1)</script>', '"><svg onload=alert(1)>', '&lt;b&gt;', '`${1+1}`'];

test('text children become text nodes, never markup', () => {
  for (const p of payloads) {
    const node = el('div', { class: 'x' }, p);
    assert.equal(node.childNodes.length, 1);
    assert.ok(node.childNodes[0] instanceof StubText, 'a text node');
    assert.equal(node.childNodes[0].data, p, 'the text is kept verbatim');
    assert.equal(node.all().length, 0, 'no element was created from the text');
  }
});

test('children: null, undefined and booleans are skipped, numbers become text, arrays are flattened', () => {
  const inner = el('span', null, 'in');
  const node = el('p', null, null, undefined, false, true, 0, 7, ['a', [inner, null]], 'z');
  assert.equal(node.textContent, '07ainz');
  assert.equal(node.childNodes.length, 5);
  assert.equal(node.childNodes[3], inner);
});

test('inline handlers: strings are refused, functions are registered as listeners', () => {
  assert.throws(() => el('button', { onclick: 'alert(1)' }), TypeError);
  assert.throws(() => el('img', { onerror: 'alert(1)' }), TypeError);
  assert.throws(() => el('div', { OnMouseOver: 'x()' }), TypeError);
  let hits = 0;
  const b = el('button', { onclick: () => { hits += 1; } }, 'go');
  b.click();
  b.click();
  assert.equal(hits, 2);
  assert.equal(b.getAttribute('onclick'), null, 'no on* attribute is ever written');
});

test('attribute names are validated', () => {
  for (const bad of ['x y', '"><script', 'a=b', '', '1abc', 'a\nb']) {
    assert.throws(() => el('div', { [bad]: 'v' }), TypeError, JSON.stringify(bad));
  }
  const ok = el('div', { 'data-x': '1', 'aria-label': 'l', 'xlink:href': '#a' });
  assert.equal(ok.getAttribute('data-x'), '1');
});

test('URL attributes keep http(s) and #fragment only', () => {
  const bad = ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', ' javascript:alert(1)', 'data:text/html,<script>alert(1)</script>', 'vbscript:x', 'file:///etc/passwd', 'blob:http://x/1', '//evil.example/x', '/relative', 'ftp://x/y', ''];
  for (const url of bad) {
    for (const attr of ['href', 'src', 'action', 'formaction', 'poster', 'srcset']) {
      const node = el('a', { [attr]: url });
      assert.equal(node.getAttribute(attr), null, `${attr}=${JSON.stringify(url)} must be dropped`);
    }
  }
  assert.equal(el('a', { href: 'https://example.org/a?b=1' }).getAttribute('href'), 'https://example.org/a?b=1');
  assert.equal(el('a', { href: 'http://127.0.0.1:8731/x' }).getAttribute('href'), 'http://127.0.0.1:8731/x');
  assert.equal(el('a', { href: '#/rules?x=1' }).getAttribute('href'), '#/rules?x=1');
});

test('safeHttpUrl', () => {
  assert.equal(safeHttpUrl('https://a.example'), 'https://a.example/');
  assert.equal(safeHttpUrl('#x'), '#x');
  for (const v of [null, undefined, 5, '', 'javascript:1', 'mailto:a@b.c', 'not a url', {}]) assert.equal(safeHttpUrl(v), null);
});

test('openProjectUrl: every OpenProject link keeps the base path and drops its query and fragment', () => {
  const { openProjectUrl, wpHref } = UI;
  const base = 'https://openproject.acme.example/op/';
  assert.equal(openProjectUrl(base, 'my/access_tokens'), 'https://openproject.acme.example/op/my/access_tokens');
  assert.equal(openProjectUrl('https://openproject.acme.example/op?x=1#y', '/time_entries/9'), 'https://openproject.acme.example/op/time_entries/9');
  assert.equal(openProjectUrl('https://openproject.acme.example', 'time_entries/9'), 'https://openproject.acme.example/time_entries/9');
  assert.equal(wpHref(base, 4217), 'https://openproject.acme.example/op/work_packages/4217');
  assert.equal(wpHref(base, '42/../x'), 'https://openproject.acme.example/op/work_packages/42%2F..%2Fx');
  for (const bad of [null, undefined, '', 5, 'javascript:alert(1)', 'mailto:a@acme.example', 'openproject.acme.example', '#/x']) {
    assert.equal(openProjectUrl(bad, 'x'), null, String(bad));
  }
  for (const id of [null, undefined, '', 0]) assert.equal(wpHref(base, id), null, String(id));
  // and no other module glues an OpenProject path onto a base or an origin by hand (the Timeline once dropped the base path)
  const web = new URL('../../kiply/web/', import.meta.url);
  const files = [...readdirSync(web).map((f) => new URL(f, web)), ...readdirSync(new URL('views/', web)).map((f) => new URL(`views/${f}`, web))];
  for (const f of files.filter((u) => u.pathname.endsWith('.js') && !u.pathname.endsWith('/ui.js'))) {
    assert.doesNotMatch(readFileSync(f, 'utf8'), /[}`'"]\/(?:work_packages|time_entries|my\/access_tokens|projects)\//, f.pathname);
  }
});

test('target=_blank links always get rel=noopener noreferrer', () => {
  const a = el('a', { href: 'https://a.example', target: '_blank', rel: 'opener' }, 'x');
  assert.equal(a.getAttribute('rel'), 'noopener noreferrer');
  const l = link('https://a.example/p', 'label');
  assert.equal(l.tagName, 'A');
  assert.equal(l.getAttribute('target'), '_blank');
  assert.equal(l.getAttribute('rel'), 'noopener noreferrer');
  assert.equal(link('javascript:alert(1)', 'label').tagName, 'SPAN', 'an unsafe URL is not a link at all');
  assert.equal(link('#frag', 'label').tagName, 'SPAN', 'fragment links go through the router, not link()');
});

test('style: objects only set CSSOM properties, camelCase is converted, null is skipped', () => {
  const n = el('div', { style: { marginTop: '8px', '--x': '3', backgroundColor: null, 'padding-left': '2px' } });
  assert.equal(n.styleProps.get('margin-top'), '8px');
  assert.equal(n.styleProps.get('--x'), '3');
  assert.equal(n.styleProps.get('padding-left'), '2px');
  assert.equal(n.styleProps.has('background-color'), false);
  assert.equal(n.styleProps.has('marginTop'), false);
});

test('class accepts strings and arrays and drops falsy entries', () => {
  assert.equal(el('div', { class: ['a', false, null, 'b', undefined] }).getAttribute('class'), 'a b');
  assert.equal(el('div', { class: 'solo' }).getAttribute('class'), 'solo');
  assert.equal(el('div', { class: [false, null] }).getAttribute('class'), null);
});

test('boolean attributes: false is skipped, true is written empty', () => {
  const on = el('button', { disabled: true, hidden: true });
  assert.equal(on.getAttribute('disabled'), '');
  assert.equal(on.getAttribute('hidden'), '');
  const off = el('button', { disabled: false, hidden: false, title: null, 'aria-x': undefined });
  assert.equal(off.attributes.size, 0);
});

test('input value is set as a property, not an attribute', () => {
  const i = el('input', { type: 'text', value: '<b>x</b>' });
  assert.equal(i.value, '<b>x</b>');
  assert.equal(i.getAttribute('value'), null);
  const s = el('select', { value: '2' }, el('option', { value: '1' }, 'a'), el('option', { value: '2' }, 'b'));
  assert.equal(s.value, '2');
});

test('svgEl and icon use the SVG namespace and are decorative', () => {
  const s = svgEl('circle', { cx: 1, cy: 2 });
  assert.equal(s.namespaceURI, SVG_NS);
  assert.throws(() => svgEl('circle', { onload: 'x()' }), TypeError);
  const i = icon('check');
  assert.equal(i.namespaceURI, SVG_NS);
  assert.equal(i.getAttribute('aria-hidden'), 'true');
  assert.equal(i.getAttribute('focusable'), 'false');
  assert.ok(i.all().every((n) => n.namespaceURI === SVG_NS));
  assert.equal(icon('no-such-icon').all().length, 1, 'an unknown name falls back to the plain circle');
});

test('clear removes every child and returns the node', () => {
  const n = el('div', null, 'a', el('b', null, 'c'), 'd');
  assert.equal(clear(n), n);
  assert.equal(n.childNodes.length, 0);
});

test('statusMark pairs the colour class with an icon and a label', () => {
  for (const kind of ['ok', 'error', 'warn', 'info', 'todo', 'optional']) {
    const m = statusMark(kind, 'Label');
    assert.match(m.getAttribute('class'), new RegExp(`status-${kind}`));
    assert.ok(m.all().some((n) => n.localName === 'svg'), `${kind} has an icon`);
    assert.equal(m.textContent, 'Label');
  }
});

test('badge, loading and emptyState render their text as text', () => {
  assert.equal(badge('<i>x</i>', 'info').textContent, '<i>x</i>');
  assert.equal(loading('Wait <b>').textContent, 'Wait <b>');
  const e = emptyState('Title <u>', 'Body <u>', el('button', null, 'Act'));
  assert.equal(e.all().filter((n) => n.tagName === 'U').length, 0);
  assert.equal(e.textContent, 'Title <u>Body <u>Act');
});

test('errorPanel cuts a long message to 300 characters and offers a retry', () => {
  let retried = 0;
  const long = `${'x'.repeat(400)}<img src=x onerror=alert(1)>`;
  const p = errorPanel(new Error(long), () => { retried += 1; });
  const text = p.textContent;
  assert.ok(!text.includes('onerror'), 'the tail is cut off');
  assert.ok(text.includes('x'.repeat(250)));
  assert.equal(p.getAttribute('role'), 'alert');
  p.all().find((n) => n.localName === 'button').click();
  assert.equal(retried, 1);
  assert.equal(errorPanel('plain string').textContent.includes('plain string'), true);
  assert.equal(errorPanel(null).all().some((n) => n.localName === 'button'), false, 'no retry button without a handler');
});

test('field links the label to the control and the hint to the control', () => {
  const input = el('input', { type: 'text' });
  const f = field('Name', input, { hint: 'A hint' });
  const label = f.all().find((n) => n.localName === 'label');
  assert.equal(label.getAttribute('for'), input.getAttribute('id'));
  assert.ok(input.getAttribute('id'));
  const hint = f.all().find((n) => n.getAttribute('class') === 'hint');
  assert.equal(input.getAttribute('aria-describedby'), hint.getAttribute('id'));
  const given = el('select', { id: 'mine' });
  assert.equal(field('X', given).all().find((n) => n.localName === 'label').getAttribute('for'), 'mine');
  const two = field('Pair', [el('input', {}), el('button', null, 'go')], { wide: true });
  assert.match(two.getAttribute('class'), /field-wide/);
});

test('uid never repeats', () => {
  const seen = new Set(Array.from({ length: 50 }, () => UI.uid('t')));
  assert.equal(seen.size, 50);
});

test('uid without a prefix says kiply', () => {
  assert.match(UI.uid(), /^kiply-\d+$/);
  assert.match(UI.uid('f'), /^f-\d+$/);
});
