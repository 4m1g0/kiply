// Screenshots next to the activity (kiply/web/screenshots.js). Run: node --test tests/js/view-screenshots.test.mjs
process.env.TZ = 'Europe/Madrid';

import test from 'node:test';
import assert from 'node:assert/strict';
import { findAll, installFakeDom } from './view-fakedom.mjs';

installFakeDom();
const S = await import('../../kiply/web/screenshots.js');

const id = (n) => n.toString(16).padStart(24, '0');
const shot = (n, ts) => ({ id: id(n), ts, app: 'vscode', label: 'VS Code · atlas', width: 1280, height: 720 });
const flush = () => new Promise((r) => setTimeout(r, 0));

function fakeImages() {
  const asked = [];
  let next = 0;
  const revoked = [];
  const images = new S.ShotImages({
    limit: 3,
    getBlobImpl: async (path, query) => {
      asked.push(`${path}?size=${query.size}`);
      return { blob: path };
    },
    urlApi: { createObjectURL: () => `blob:kiply/${++next}`, revokeObjectURL: (u) => revoked.push(u) },
  });
  return { images, asked, revoked };
}

test('shotsIn keeps the screenshots of a range in time order; spread keeps the first and the last', () => {
  const list = [shot(3, 300), shot(1, 100), shot(2, 200), shot(4, 400)];
  assert.deepEqual(S.shotsIn(list, 100, 400).map((s) => s.ts), [100, 200, 300], 'start included, end excluded');
  assert.deepEqual(S.shotsIn(null, 0, 1), []);
  const ten = Array.from({ length: 10 }, (_, i) => i);
  assert.deepEqual(S.spread(ten, 4), [0, 3, 6, 9]);
  assert.deepEqual(S.spread(ten, 20), ten);
  assert.deepEqual(S.spread(ten, 1), [0]);
});

test('ShotImages asks once per image, reuses the object URL and revokes the oldest beyond its limit', async () => {
  const { images, asked, revoked } = fakeImages();
  const [a, b] = await Promise.all([images.url(id(1)), images.url(id(1))]);
  assert.equal(a, b);
  assert.deepEqual(asked, [`/api/screenshots/${id(1)}?size=thumb`], 'one request for two callers');
  await images.url(id(1), 'full');
  await images.url(id(2));
  await images.url(id(3));
  assert.deepEqual(revoked, ['blob:kiply/1'], 'the least recently used went first');
  await assert.rejects(images.url('../etc/passwd'), /bad screenshot id/);
  await assert.rejects(images.url(id(1), 'huge'), /bad screenshot id/);
  images.clear();
  assert.equal(revoked.length, 4, 'everything revoked when the view goes away');
});

test('thumbStrip shows at most max thumbnails, counts them all, and opens the viewer on the one clicked', async () => {
  const { images } = fakeImages();
  assert.equal(S.thumbStrip([], images), null, 'nothing to show');
  const list = Array.from({ length: 9 }, (_, i) => shot(i + 1, 1000 + i * 60));
  const strip = S.thumbStrip(list, images, { max: 3 });
  const buttons = findAll(strip, (n) => n.tagName === 'BUTTON');
  assert.equal(buttons.length, 3);
  assert.match(strip.textContent, /9 screenshots \(3 shown\)/);
  await flush();
  const imgs = findAll(strip, (n) => n.tagName === 'IMG');
  assert.ok(imgs.every((img) => String(img.src || img.getAttribute('src')).startsWith('blob:kiply/')), 'thumbnails from object URLs');
  assert.ok(imgs.every((img) => /^Screenshot at \d\d:\d\d: VS Code · atlas$/.test(img.getAttribute('alt'))));
  buttons[2].click();
  await flush();
  const dlg = findAll(globalThis.document.body, (n) => n.tagName === 'DIALOG')[0];
  assert.ok(dlg, 'the viewer opened');
  assert.match(dlg.textContent, /9 of 9/, 'on the last one (the spread keeps the last)');
  const prev = findAll(dlg, (n) => n.tagName === 'BUTTON' && n.getAttribute('aria-label') === 'Previous screenshot')[0];
  prev.click();
  assert.match(dlg.textContent, /8 of 9/);
});
