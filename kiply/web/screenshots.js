// Screenshots of the activity in front (SPEC 5.5): the thumbnails next to the activity they belong to, and a viewer.
// The images need the session token, which a plain <img src> cannot send: each one is fetched with it and shown from
// an object URL this page creates (the CSP allows `blob:` images for that). Object URLs are kept in a small cache and
// revoked when they fall out of it or when the view goes away.

import { getBlob } from './api.js';
import { el, clear, fmtClock, openDialog } from './ui.js';

/** Screenshots taken in [start, end), in time order. */
export function shotsIn(list, start, end) {
  return (Array.isArray(list) ? list : []).filter((s) => s && s.ts >= start && s.ts < end).sort((a, b) => a.ts - b.ts);
}

/** At most `max` items spread evenly over `list` (the first and the last always among them). */
export function spread(list, max) {
  const items = Array.isArray(list) ? list : [];
  if (items.length <= max) return items.slice();
  if (max <= 1) return items.slice(0, Math.max(0, max));
  const out = [];
  for (let i = 0; i < max; i++) out.push(items[Math.round((i * (items.length - 1)) / (max - 1))]);
  return out;
}

const ID = /^[0-9a-f]{24}$/;

/** Fetches screenshot images with the session token and keeps their object URLs (at most `limit`, oldest revoked first). */
export class ShotImages {
  constructor({ limit = 200, getBlobImpl, urlApi } = {}) {
    this.limit = limit;
    this.getBlob = getBlobImpl || getBlob;
    this.urlApi = urlApi || globalThis.URL;
    this.urls = new Map(); // key -> object URL (insertion order = age)
    this.pending = new Map(); // key -> promise
  }

  /** @returns {Promise<string>} an object URL for the image (`size`: thumb | full) */
  url(id, size = 'thumb') {
    if (!ID.test(String(id)) || (size !== 'thumb' && size !== 'full')) return Promise.reject(new Error('bad screenshot id'));
    const key = `${id}:${size}`;
    const hit = this.urls.get(key);
    if (hit) {
      this.urls.delete(key);
      this.urls.set(key, hit);
      return Promise.resolve(hit);
    }
    if (this.pending.has(key)) return this.pending.get(key);
    const job = (async () => {
      const blob = await this.getBlob(`/api/screenshots/${id}`, { size });
      const url = this.urlApi.createObjectURL(blob);
      this.urls.set(key, url);
      while (this.urls.size > this.limit) {
        const [oldKey, oldUrl] = this.urls.entries().next().value;
        this.urls.delete(oldKey);
        this.urlApi.revokeObjectURL(oldUrl);
      }
      return url;
    })();
    this.pending.set(key, job);
    job.finally(() => this.pending.delete(key)).catch(() => {});
    return job;
  }

  clear() {
    for (const url of this.urls.values()) this.urlApi.revokeObjectURL(url);
    this.urls.clear();
  }
}

function shotImage(images, shot, size, attrs = {}) {
  const img = el('img', { alt: `Screenshot at ${fmtClock(shot.ts)}: ${shot.label || shot.app || ''}`, decoding: 'async', ...attrs });
  images.url(shot.id, size).then((u) => {
    img.src = u;
  }).catch(() => {
    img.alt = 'This screenshot is no longer available';
    img.classList.add('shot-missing');
  });
  return img;
}

/**
 * A row of thumbnails (at most `max`, spread over the list); a click opens the viewer on that screenshot.
 * Returns null when there is nothing to show.
 */
export function thumbStrip(shots, images, { max = 6, label = 'Screenshots' } = {}) {
  const list = Array.isArray(shots) ? shots : [];
  if (!list.length) return null;
  const shown = spread(list, max);
  const strip = el('div', { class: 'shot-strip', role: 'list', 'aria-label': label });
  for (const s of shown) {
    strip.append(el('button', {
      type: 'button',
      class: 'shot-thumb',
      role: 'listitem',
      title: `${fmtClock(s.ts)} · ${s.label || s.app || ''}`,
      onclick: () => openShotViewer(list, list.indexOf(s), images),
    }, shotImage(images, s, 'thumb', { width: 160, height: 90 })));
  }
  const more = list.length - shown.length;
  return el('div', { class: 'shot-wrap' }, el('div', { class: 'muted small' }, list.length === 1 ? '1 screenshot' : `${list.length} screenshots${more > 0 ? ` (${shown.length} shown)` : ''}`), strip);
}

/** The screenshot `index` of `shots`, full size, with previous / next (buttons and the arrow keys). */
export function openShotViewer(shots, index, images) {
  const list = Array.isArray(shots) ? shots : [];
  if (!list.length) return null;
  let i = Math.min(Math.max(0, index), list.length - 1);
  const frame = el('div', { class: 'shot-view' });
  const caption = el('p', { class: 'shot-caption', 'aria-live': 'polite' });
  const prev = el('button', { type: 'button', class: 'btn', 'aria-label': 'Previous screenshot', onclick: () => go(-1) }, '‹ Previous');
  const next = el('button', { type: 'button', class: 'btn', 'aria-label': 'Next screenshot', onclick: () => go(1) }, 'Next ›');
  const count = el('span', { class: 'muted small' });
  function show() {
    const s = list[i];
    clear(frame);
    frame.append(shotImage(images, s, 'full'));
    caption.textContent = `${fmtClock(s.ts)} · ${s.label || s.app || ''}`;
    count.textContent = `${i + 1} of ${list.length}`;
    prev.disabled = i === 0;
    next.disabled = i === list.length - 1;
  }
  function go(step) {
    const j = i + step;
    if (j < 0 || j >= list.length) return;
    i = j;
    show();
  }
  const body = el('div', { class: 'stack' }, frame, caption, el('div', { class: 'row gap shot-nav' }, prev, count, next));
  const handle = openDialog(body, { title: 'Screenshot', wide: true });
  handle.element.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowLeft') { e.preventDefault(); go(-1); }
    if (e.key === 'ArrowRight') { e.preventDefault(); go(1); }
  });
  show();
  return handle;
}
