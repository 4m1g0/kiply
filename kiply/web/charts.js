// Chart kit for Kiply: the ONE place that defines how apps are coloured, plus the SVG/HTML pieces
// the Timeline and Assign views are built from (timeline lanes, ranked bars, segmented bar, stat tiles,
// legend, tooltip, table twin).
//
// Why everything lives here: colour identity must be stable across views ("VS Code is always blue"), the
// dataviz rules (fixed categorical order, 2px surface gaps, legend + tooltip + table view, selected
// dark mode) are easier to keep when there is a single implementation, and the layout maths is pure so it
// can be unit tested without a browser (tests/js/view-charts.test.mjs).
//
// Rendering safety: every dynamic string (titles, labels, work-package subjects) reaches the DOM through
// text nodes / setAttribute only; nothing in this file builds markup from strings.

import { clear, el, fmtClock, fmtClockSeconds, fmtDuration, svgEl } from './ui.js';

// ---------------------------------------------------------------------------------------------------
// Palette
// ---------------------------------------------------------------------------------------------------

/**
 * The documented categorical palette (dataviz guide, palette.md), fixed order, never cycled. Validated with
 * `node validate_palette.js` for both modes (adjacent worst CVD dE 11.8 light / 10.1 dark, normal-vision
 * 20.5 / 21.1, lightness bands and chroma floor pass). Four light slots sit below 3:1 on white, which the
 * guide permits only with a relief channel: every chart here has direct labels, a legend and a table view.
 */
export const CATEGORICAL = Object.freeze(
  [
    ['blue', '#257de0', '#338ced'],
    ['orange', '#f47230', '#e76624'],
    ['aqua', '#00b894', '#00a888'],
    ['yellow', '#f2a600', '#d28e05'],
    ['magenta', '#ee7fac', '#e24d8b'],
    ['green', '#008a17', '#0aac23'],
    ['violet', '#6a4ce2', '#9887ef'],
    ['red', '#ec4647', '#eb6263'],
  ].map(([hue, light, dark], i) => Object.freeze({ slot: i + 1, hue, light, dark })),
);

/**
 * App -> categorical slot. Colour follows the entity, never its rank in today's data, so filtering or a
 * quiet day never repaints an app. The three busiest apps take the first three slots (the only ones that
 * validate for every-pair adjacency); everything else is folded into the neutral "Other".
 */
export const APP_SLOTS = Object.freeze({
  vscode: 1,
  ide: 1, // every development tool reads as one colour
  chrome: 2,
  terminal: 3,
  teams: 4,
  outlook: 5,
  gmail: 5, // the mail clients share Outlook's colour
  thunderbird: 5,
  evolution: 5,
  geary: 5,
  firefox: 6,
  meeting: 7,
  manual: 7,
  files: 8,
});

/** Apps that share a slot on purpose: one family, one colour. */
export const SLOT_FAMILIES = Object.freeze([
  Object.freeze(['vscode', 'ide']),
  Object.freeze(['outlook', 'gmail', 'thunderbird', 'evolution', 'geary']),
  Object.freeze(['meeting', 'manual']),
]);

export const APP_NAMES = Object.freeze({
  vscode: 'VS Code',
  ide: 'IDEs',
  chrome: 'Chrome',
  firefox: 'Firefox',
  terminal: 'Terminal',
  teams: 'Teams',
  outlook: 'Outlook',
  gmail: 'Gmail',
  thunderbird: 'Thunderbird',
  evolution: 'Evolution',
  geary: 'Geary',
  files: 'Files',
  meeting: 'Meetings',
  manual: 'Manual blocks',
  private: 'Private',
  idle: 'Idle',
  locked: 'Locked',
  other: 'Other',
});

/** Neutral roles (chart chrome / de-emphasis), each as CSS variable names defined in CSS below. */
const NEUTRAL_VARS = Object.freeze({
  other: '--ch-other',
  private: '--ch-private',
  idle: '--ch-idle',
  locked: '--ch-locked',
});

/** Hex values of the neutral roles per mode (documented chrome greys; used by the CSS and by tests). */
export const NEUTRALS = Object.freeze({
  light: { other: '#9c9c9c', private: '#666666', idle: '#e7e7e7', locked: '#c2c2c2' },
  dark: { other: '#666666', private: '#9c9c9c', idle: '#303030', locked: '#474747' },
});

/** CSS colour (a custom-property reference, so a theme switch needs no re-render) for an app id. */
export function appColor(app) {
  const slot = APP_SLOTS[app];
  if (slot) return `var(--ch-cat-${slot})`;
  const neutral = NEUTRAL_VARS[app];
  return `var(${neutral || '--ch-other'})`;
}

/** Concrete hex for an app in a mode ('light' | 'dark'); for tests, exports and non-CSS consumers. */
export function appColorHex(app, mode = 'light') {
  const m = mode === 'dark' ? 'dark' : 'light';
  const slot = APP_SLOTS[app];
  if (slot) return CATEGORICAL[slot - 1][m];
  return NEUTRALS[m][NEUTRAL_VARS[app] ? app : 'other'];
}

/** Text colour for a label drawn INSIDE the app's fill: white or near-black by the fill's luminance. */
export function appInk(app) {
  if (APP_SLOTS[app] === 4) return '#0b0b0b'; // yellow
  if (APP_SLOTS[app]) return '#ffffff';
  return `var(--ch-on-${NEUTRAL_VARS[app] ? app : 'other'})`;
}

export function appName(app) {
  if (APP_NAMES[app]) return APP_NAMES[app];
  const s = String(app || 'other');
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/**
 * Assignment-state colours: status tokens only where the colour MEANS something (done / needs attention); the
 * settled states are a grey ramp (assigned darkest .. idle lightest) so the two status colours stand out.
 * `ink` is the label colour inside the fill.
 */
export const ASSIGN_STATES = Object.freeze({
  pushed: { label: 'Pushed to OpenProject', color: 'var(--ch-good)', ink: '#0b0b0b' },
  assigned: { label: 'Assigned', color: 'var(--ch-assigned)', ink: 'var(--ch-on-private)' },
  unassigned: { label: 'Unassigned', color: 'var(--ch-warn)', ink: '#0b0b0b' },
  ignored: { label: 'Ignored (not work)', color: 'var(--ch-ignored)', ink: 'var(--ch-on-other)' },
  locked: { label: 'Locked', color: 'var(--ch-locked)', ink: 'var(--ch-on-locked)' },
  idle: { label: 'Idle', color: 'var(--ch-idle)', ink: 'var(--ch-on-idle)' },
});

// ---------------------------------------------------------------------------------------------------
// Styles
// ---------------------------------------------------------------------------------------------------

const catVars = (mode) => CATEGORICAL.map((c) => `--ch-cat-${c.slot}:${c[mode]};`).join('');

/*
 * Tokens owned here: the categorical slots, the neutral roles and the few chart-only greys. Page chrome
 * (surface, ink, hairlines, status colours, focus) is aliased to the app's own variables so charts follow
 * the same theme switch; the fallbacks are the documented light values for pages that do not define them.
 */
const THEME_LIGHT = `
${catVars('light')}
--ch-axis:#c2c2c2;
--ch-other:${NEUTRALS.light.other};--ch-private:${NEUTRALS.light.private};--ch-idle:${NEUTRALS.light.idle};--ch-locked:${NEUTRALS.light.locked};
--ch-on-other:#0b0b0b;--ch-on-private:#ffffff;--ch-on-idle:#191919;--ch-on-locked:#191919;
--ch-assigned:#666666;--ch-ignored:#9c9c9c;--ch-sel:rgba(37,125,224,0.16);--ch-warn-text:#7a5200;
`;
const THEME_DARK = `
${catVars('dark')}
--ch-axis:#474747;
--ch-other:${NEUTRALS.dark.other};--ch-private:${NEUTRALS.dark.private};--ch-idle:${NEUTRALS.dark.idle};--ch-locked:${NEUTRALS.dark.locked};
--ch-on-other:#ffffff;--ch-on-private:#0b0b0b;--ch-on-idle:#efefef;--ch-on-locked:#efefef;
--ch-assigned:#9c9c9c;--ch-ignored:#666666;--ch-sel:rgba(51,140,237,0.24);--ch-warn-text:#fbb315;
`;

/**
 * Base CSS of the chart kit. Dark mode is SELECTED (own stepped values, not inverted): the media query
 * covers the OS setting, the data-theme / class scopes cover the app's theme switch and win both ways.
 */
export const CHART_CSS = `
:root{${THEME_LIGHT}
--ch-surface:var(--surface,#ffffff);--ch-ink:var(--ink,#191919);--ch-ink2:var(--ink-2,#666666);--ch-grid:var(--grid,#e7e7e7);
--ch-hover:var(--surface-2,#f3f3f3);--ch-focus:var(--focus,#1b64be);--ch-good:var(--ok,#0aac23);--ch-warn:var(--warn,#fbb315);
--ch-crit:var(--crit,#dc3c3d);--ch-bar:var(--primary,#1b64be);--ch-accent:var(--primary,#1b64be)}
@media (prefers-color-scheme: dark){:root:where(:not([data-theme="light"],.light)){${THEME_DARK}}}
:root[data-theme="dark"],:root.dark{${THEME_DARK}}

.ch-scroll{overflow:auto;max-height:420px}
.ch-empty{color:var(--ch-ink2);padding:18px 4px}

.ch-tl{position:relative;border-radius:6px;touch-action:pan-y;user-select:none;-webkit-user-select:none;transition:opacity .15s}
.ch-tl svg{display:block;width:100%;overflow:visible}
.ch-tl text{font-family:inherit;fill:var(--ch-ink2);font-size:11px}
.ch-tl .ch-run-label{font-size:11px;pointer-events:none}
.ch-tl .ch-axis-line{stroke:var(--ch-axis);stroke-width:1}
.ch-tl .ch-grid-line{stroke:var(--ch-grid);stroke-width:1}
.ch-tl .ch-tick-label{font-variant-numeric:tabular-nums}
.ch-tl .ch-hatch-line{stroke:var(--ch-ink2);stroke-width:1.2;opacity:.55}
.ch-tl .ch-cross{stroke:var(--ch-ink2);stroke-width:1;pointer-events:none}
.ch-tl .ch-now{stroke:var(--ch-ink);stroke-width:1.5;pointer-events:none}
.ch-tl .ch-now-label{fill:var(--ch-ink);font-size:10px;font-weight:600}
.ch-tl .ch-sel-fill{fill:var(--ch-sel);pointer-events:none}
.ch-tl .ch-sel-edge{stroke:var(--ch-accent);stroke-width:2;pointer-events:none}
.ch-tl .ch-sel-label{fill:var(--ch-ink);font-weight:600}
.ch-tl .ch-cursor-ring{fill:none;stroke:var(--ch-focus);stroke-width:2;pointer-events:none}
.ch-tl .ch-diamond{stroke:var(--ch-surface);stroke-width:2;paint-order:stroke}
.ch-tl .ch-surface{fill:var(--ch-surface)}
.ch-tl .ch-meeting-weak{fill:none;stroke-width:2}
.ch-tl .ch-in-meeting{pointer-events:none}
.ch-tl .ch-agent{fill:var(--ch-hover);stroke:var(--ch-ink2);stroke-width:1.5}
.ch-tl .ch-agent-label{fill:var(--ch-ink)}
.ch-tl .ch-overlay{fill:transparent;cursor:crosshair}
.ch-tl.ch-busy{opacity:0.55}

.ch-tip{position:absolute;z-index:20;pointer-events:none;background:var(--ch-surface);color:var(--ch-ink);border:1px solid var(--ch-axis);border-radius:8px;padding:7px 9px;font-size:12.5px;box-shadow:0 4px 14px rgba(0,0,0,0.18);max-width:340px;min-width:120px}
.ch-tip[hidden]{display:none}
.ch-tip-title{font-size:12px;color:var(--ch-ink2);margin-bottom:4px;font-variant-numeric:tabular-nums}
.ch-tip-row{display:flex;gap:7px;align-items:baseline;margin-top:3px}
.ch-tip-key{flex:0 0 12px;height:3px;border-radius:2px;align-self:center;background:var(--ch-other)}
.ch-tip-val{font-weight:600;white-space:nowrap}
.ch-tip-label{color:var(--ch-ink2);overflow-wrap:anywhere}

.ch-legend{display:flex;flex-wrap:wrap;gap:4px 14px;list-style:none;margin:10px 0 0;padding:0;font-size:12.5px;color:var(--ch-ink2)}
.ch-legend li{display:inline-flex;align-items:center;gap:6px;min-width:0}
.ch-sw{display:inline-block;width:12px;height:12px;border-radius:3px;flex:0 0 auto;background:var(--ch-other)}
.ch-sw-hatch{background:repeating-linear-gradient(45deg,var(--ch-ink2) 0 1.2px,transparent 1.2px 5px)}
.ch-sw-diamond{width:9px;height:9px;border-radius:1px;transform:rotate(45deg);margin:0 1px}
.ch-sw-weak{background:transparent;border:2px solid var(--ch-cat-7)}
.ch-sw-agent{background:var(--ch-hover);border:1.5px solid var(--ch-ink2)}

button.tile{display:block;width:100%;text-align:left;font:inherit;color:inherit;cursor:pointer}
button.tile:hover{background:var(--ch-hover)}
.tile-warn .tile-label::before{content:"\\25B2\\00a0";color:var(--ch-warn-text)}

.ch-bars{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.ch-bar-row{display:grid;grid-template-columns:minmax(90px,34%) 1fr;gap:4px 12px;align-items:center;padding:2px 4px;border-radius:6px}
.ch-bar-row:hover,.ch-bar-row.ch-active{background:var(--ch-hover)}
.ch-bar-label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.ch-bar-track{display:flex;align-items:center;gap:8px;min-width:0}
.ch-bar-fill{flex:0 0 calc((100% - 64px) * var(--r,0));min-width:2px;height:14px;border-radius:0 4px 4px 0;background:var(--bar,var(--ch-bar));overflow:hidden;display:block}
.ch-bar-fill-in{display:block;height:100%;background:var(--ch-good);opacity:.9}
.ch-bar-val{font-variant-numeric:tabular-nums;white-space:nowrap}
@media (max-width:520px){.ch-bar-row{grid-template-columns:1fr}}

.ch-seg{display:flex;gap:2px;height:28px}
.ch-seg-part{display:flex;align-items:center;min-width:0;padding:0 6px;font-size:12px;font-weight:600;border-radius:4px;white-space:nowrap}
.ch-seg-thin{height:8px}
.ch-seg-thin .ch-seg-part{padding:0;border-radius:4px}
.ch-seg-part:focus-visible,.ch-bar-row:focus-visible,.ch-tl:focus-visible{outline:2px solid var(--ch-focus);outline-offset:2px}
`;

const installed = new Set();

/** Inject a stylesheet once (id-keyed). CSP allows inline <style>; the text goes in as a text node. */
export function installStyles(id, css) {
  if (typeof document === 'undefined' || installed.has(id)) return;
  installed.add(id);
  const style = document.createElement('style');
  style.setAttribute('data-kiply-style', id);
  style.appendChild(document.createTextNode(css));
  (document.head || document.documentElement).appendChild(style);
}

export function installChartStyles() {
  installStyles('charts', CHART_CSS);
}

installChartStyles();

// ---------------------------------------------------------------------------------------------------
// DOM helpers
// ---------------------------------------------------------------------------------------------------

/** Local alias: the shared SVG builder (same safety rules as el(): text nodes and setAttribute only). */
const svg = svgEl;

let measureCtx;

/** Rendered text width in px (canvas measurement; a char-width estimate where no canvas exists, e.g. tests). */
export function textWidth(text, size = 11, weight = 400) {
  const s = String(text ?? '');
  try {
    if (typeof document !== 'undefined' && document.createElement) {
      if (measureCtx === undefined) {
        const c = document.createElement('canvas');
        measureCtx = c && typeof c.getContext === 'function' ? c.getContext('2d') : null;
      }
      if (measureCtx) {
        measureCtx.font = `${weight} ${size}px system-ui, -apple-system, "Segoe UI", sans-serif`;
        const w = measureCtx.measureText(s).width;
        if (Number.isFinite(w) && w > 0) return w;
      }
    }
  } catch {
    /* fall through to the estimate */
  }
  return s.length * size * 0.56;
}

/** Shorten `text` with an ellipsis so it fits `maxPx`; null when even a short stub does not fit. */
export function fitText(text, maxPx, size = 11, measure = textWidth) {
  const s = String(text ?? '');
  if (!s || maxPx <= 0) return null;
  if (measure(s, size) <= maxPx) return s;
  if (maxPx < 56) return null; // a stub of a few letters says nothing; the tooltip and table carry it
  let lo = 1;
  let hi = s.length - 1;
  let best = null;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const cand = `${s.slice(0, mid).trimEnd()}…`;
    if (measure(cand, size) <= maxPx) {
      best = cand;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return best && best.length > 3 ? best : null;
}

// ---------------------------------------------------------------------------------------------------
// Time maths (pure)
// ---------------------------------------------------------------------------------------------------

const pad2 = (n) => String(n).padStart(2, '0');

/** Linear time<->pixel scale; x() is clamped to the plot so out-of-range data never paints outside it. */
export function makeScale(t0, t1, x0, x1) {
  const span = Math.max(1, t1 - t0);
  const pxPerSec = (x1 - x0) / span;
  return {
    t0,
    t1,
    x0,
    x1,
    pxPerSec,
    x: (ts) => x0 + (Math.min(t1, Math.max(t0, ts)) - t0) * pxPerSec,
    t: (x) => t0 + (Math.min(x1, Math.max(x0, x)) - x0) / pxPerSec,
  };
}

/**
 * The visible time axis of a day. `fit` crops to the data (padded by 15 minutes, snapped out to whole local
 * hours, at least `minSpanH` wide, always including `now` when it is inside the day); otherwise the whole day.
 */
export function computeAxis({ dayStart, dayEnd, firstTs, lastTs, now, fit = true, minSpanH = 6 }) {
  if (!fit || !Number.isFinite(firstTs) || !Number.isFinite(lastTs)) return { start: dayStart, end: dayEnd };
  const off = (ts) => -new Date(ts * 1000).getTimezoneOffset() * 60;
  const floorHour = (ts) => Math.floor((ts + off(ts)) / 3600) * 3600 - off(ts);
  const ceilHour = (ts) => Math.ceil((ts + off(ts)) / 3600) * 3600 - off(ts);
  let lo = firstTs - 900;
  let hi = lastTs + 900;
  if (Number.isFinite(now) && now >= dayStart && now <= dayEnd) hi = Math.max(hi, now + 900);
  lo = Math.max(dayStart, floorHour(lo));
  hi = Math.min(dayEnd, ceilHour(hi));
  const minSpan = minSpanH * 3600;
  if (hi - lo < minSpan) {
    const mid = (lo + hi) / 2;
    lo = floorHour(Math.max(dayStart, mid - minSpan / 2));
    hi = Math.min(dayEnd, lo + minSpan);
    lo = Math.max(dayStart, hi - minSpan);
  }
  return { start: lo, end: hi };
}

/** Local-time tick marks for [start, end] with at least `minPx` between labels. */
export function niceTicks(start, end, widthPx, minPx = 54) {
  const steps = [1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720];
  const pxPerMin = widthPx / Math.max(1, (end - start) / 60);
  const step = steps.find((s) => s * pxPerMin >= minPx) || 720;
  const d0 = new Date(start * 1000);
  const y = d0.getFullYear();
  const mo = d0.getMonth();
  const da = d0.getDate();
  const ticks = [];
  for (let m = 0; m <= 48 * 60; m += step) {
    const d = new Date(y, mo, da, 0, m);
    const ts = d.getTime() / 1000;
    if (ts > end) break;
    if (ts < start || (ticks.length && ts <= ticks[ticks.length - 1].ts)) continue; // a skipped DST hour maps two steps to one instant
    ticks.push({ ts, label: `${pad2(d.getHours())}:${pad2(d.getMinutes())}`, major: d.getMinutes() === 0 });
  }
  return ticks;
}

/** The narrowest window the timeline zooms into (seconds): enough to read a few minutes of blocks. */
export const MIN_ZOOM_SPAN_S = 5 * 60;

/**
 * The visible window after zooming `view` (inside `base`, both {start, end}) by `factor` (below 1 zooms in, above 1 out) around
 * `anchorTs`, which keeps its place on screen. The result stays inside `base` and is never narrower than MIN_ZOOM_SPAN_S; once it
 * is as wide as `base` it IS `base`.
 */
export function zoomWindow(base, view, factor, anchorTs) {
  const baseSpan = Math.max(1, base.end - base.start);
  const cur = view || base;
  const span = Math.max(1, cur.end - cur.start);
  const next = Math.min(baseSpan, Math.max(Math.min(MIN_ZOOM_SPAN_S, baseSpan), span * factor));
  if (next >= baseSpan - 1e-6) return { start: base.start, end: base.end };
  const anchor = Number.isFinite(anchorTs) ? Math.min(cur.end, Math.max(cur.start, anchorTs)) : (cur.start + cur.end) / 2;
  const frac = (anchor - cur.start) / span;
  const start = Math.min(base.end - next, Math.max(base.start, anchor - frac * next));
  return { start, end: start + next };
}

/** `view` moved by `seconds`, held inside `base`. */
export function panWindow(base, view, seconds) {
  const span = view.end - view.start;
  const start = Math.min(base.end - span, Math.max(base.start, view.start + seconds));
  return { start, end: start + span };
}

/** `range` ({start, end}) with a margin on each side, as a window inside `base` no narrower than MIN_ZOOM_SPAN_S. */
export function windowAround(base, range, margin = 0.1) {
  const pad = Math.max(0, (range.end - range.start) * margin);
  const mid = (range.start + range.end) / 2;
  const span = Math.max(range.end - range.start + 2 * pad, MIN_ZOOM_SPAN_S);
  if (span >= base.end - base.start - 1e-6) return { start: base.start, end: base.end };
  const lo = Math.min(base.end - span, Math.max(base.start, mid - span / 2)); // at an edge the window slides in, it does not shrink
  return { start: lo, end: lo + span };
}

/** True when `view` shows less than all of `base`. */
export const isZoomed = (base, view) => !!view && (view.end - view.start) < (base.end - base.start) - 1e-6;

/** Index of the slice containing `ts` (slices sorted, non-overlapping) or -1 (binary search). */
export function sliceIndexAt(slices, ts) {
  let lo = 0;
  let hi = slices.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const s = slices[mid];
    if (ts < s.start) hi = mid - 1;
    else if (ts >= s.end) lo = mid + 1;
    else return mid;
  }
  return -1;
}

export const sliceAt = (slices, ts) => {
  const i = sliceIndexAt(slices, ts);
  return i < 0 ? null : slices[i];
};

/** Snap `ts` to the nearest boundary when it is within `tolPx` pixels; boundaries must be sorted. */
export function snapTime(ts, boundaries, pxPerSec, tolPx = 5) {
  if (!boundaries.length || !(pxPerSec > 0)) return ts;
  let lo = 0;
  let hi = boundaries.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (boundaries[mid] < ts) lo = mid + 1;
    else hi = mid;
  }
  let best = ts;
  let bestD = Infinity;
  for (const i of [lo - 1, lo]) {
    if (i < 0 || i >= boundaries.length) continue;
    const d = Math.abs(boundaries[i] - ts);
    if (d < bestD) {
      bestD = d;
      best = boundaries[i];
    }
  }
  return bestD * pxPerSec <= tolPx ? best : ts;
}

// ---------------------------------------------------------------------------------------------------
// Slice semantics shared by the lane renderer and the views
// ---------------------------------------------------------------------------------------------------

/** kiply's own UI is never counted (SPEC section 3). */
export const isOwnUi = (s) => s.ctx_key === 'kiply';

/**
 * Assignment state of a slice for the thin "Assigned" lane and the partition: pushed | assigned | ignored |
 * unassigned | idle | locked | none (not countable).
 */
export function assignState(s) {
  if (!s) return 'none';
  if (s.kind === 'idle') return 'idle';
  if (s.kind === 'locked') return 'locked';
  if (isOwnUi(s)) return 'none';
  const a = s.assignment;
  if (s.pushed || (a && a.source === 'push')) return 'pushed';
  if (a && a.mixed) return 'unassigned';
  if (a && a.action === 'ignore') return 'ignored';
  if (a && (a.action === 'assign' || a.wp_id)) return 'assigned';
  return 'unassigned';
}

/**
 * What a run or slice of the screen lane reads as. A slice the meeting owns that had something else in front (nested in the
 * meeting: SPEC 5.4) reads as that activity "in" the meeting; its time is the meeting's.
 */
export function runText(r) {
  if (!r) return '';
  const own = r.label || appName(r.app);
  return r.nested ? `${r.nested.label || appName(r.nested.app)} (in ${own})` : own;
}

/** Which colour key a foreground slice wears. */
export function sliceAppKey(s) {
  if (s.kind === 'idle') return 'idle';
  if (s.kind === 'locked') return 'locked';
  return s.track === 'meeting' ? 'meeting' : s.app || 'other';
}

function sameAssignment(a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.source === b.source &&
    a.rule_id === b.rule_id &&
    a.manual_id === b.manual_id &&
    a.push_id === b.push_id &&
    a.action === b.action &&
    a.wp_id === b.wp_id &&
    !!a.mixed === !!b.mixed
  );
}

/**
 * Merge contiguous slices (gap <= `tolS`) that look identical on the lane (same context, track, kind and
 * assignment outcome) into runs. The Day API only merges slices whose window title is identical, so without
 * this a title that changes every minute would stripe the lane.
 */
export function buildRuns(slices, tolS = 1.5) {
  const runs = [];
  for (let i = 0; i < slices.length; i += 1) {
    const s = slices[i];
    const last = runs[runs.length - 1];
    if (
      last &&
      s.start - last.end <= tolS &&
      last.ctx_key === s.ctx_key &&
      last.track === s.track &&
      last.kind === s.kind &&
      last.state === assignState(s) &&
      sameAssignment(last.assignment, s.assignment) &&
      (last.nested ? last.nested.ctx_key : null) === (s.nested ? s.nested.ctx_key : null)
    ) {
      last.end = Math.max(last.end, s.end);
      last.seconds += s.seconds ?? s.end - s.start;
      last.last = i;
    } else {
      runs.push({
        start: s.start,
        end: s.end,
        seconds: s.seconds ?? s.end - s.start,
        ctx_key: s.ctx_key,
        track: s.track,
        kind: s.kind,
        app: s.app,
        label: s.label,
        assignment: s.assignment || null,
        nested: s.nested || null,
        state: assignState(s),
        first: i,
        last: i,
      });
    }
  }
  return runs;
}

// ---------------------------------------------------------------------------------------------------
// Timeline layout (pure: data + width -> marks), then drawn by createTimelineChart
// ---------------------------------------------------------------------------------------------------

const ASSIGN_LANE_STATES = new Set(['pushed', 'assigned', 'unassigned', 'ignored']);

const LANES = [
  { id: 'screen', label: 'Screen', h: 38 },
  { id: 'assign', label: 'Assignment', h: 9 },
  { id: 'meetings', label: 'Meetings', h: 26 },
  { id: 'agents', label: 'Claude Code', h: 20 },
  { id: 'nodata', label: 'No data', h: 16 },
  { id: 'evidence', label: 'Commits', h: 22 },
];

/** `atlas · task/apex-17-export`: where a Claude Code span worked (project, else the folder name, then the branch). */
export function agentPlace(span) {
  if (!span) return '';
  const folder = String(span.cwd || '').replace(/\/+$/, '').split('/').pop();
  const name = span.project || folder || 'a folder';
  return span.branch ? `${name} · ${span.branch}` : name;
}

/**
 * The informative Claude Code lane: the working spans of every session laid end to end without overlap. Sessions that run at
 * the same time share a run (its `spans` lists them); neighbouring pieces that show the same places and are at most `tolS`
 * apart become one run. Pure: spans [{start, end, project, branch, ...}] -> [{start, end, spans, places}].
 */
export function agentRuns(spans, tolS = 60) {
  const list = (spans || []).filter((s) => s && Number.isFinite(s.start) && Number.isFinite(s.end) && s.end > s.start);
  const pts = [...new Set(list.flatMap((s) => [s.start, s.end]))].sort((a, b) => a - b);
  const runs = [];
  for (let i = 0; i + 1 < pts.length; i += 1) {
    const a = pts[i];
    const b = pts[i + 1];
    const on = list.filter((s) => s.start < b && s.end > a);
    if (!on.length) continue;
    const places = [...new Set(on.map(agentPlace))].sort();
    const key = places.join('\n');
    const last = runs[runs.length - 1];
    if (last && last.key === key && a - last.end <= tolS) {
      last.end = b;
      for (const s of on) if (!last.spans.includes(s)) last.spans.push(s);
    } else {
      runs.push({ start: a, end: b, key, places, spans: [...on] });
    }
  }
  return runs.map(({ key, ...r }) => r);
}

/** Rect with the 2px surface gap between touching runs (skipped when the run is too narrow to afford it). */
export function insetRect(x, w) {
  const g = w > 5 ? 1 : 0;
  return { x: x + g, w: Math.max(1.5, w - 2 * g) };
}

/**
 * Compute everything the SVG needs. `data` = {axisStart, axisEnd, slices, meetings, agents, gaps, evidence, now}.
 * Lanes without content (meetings, Claude Code, no data, commits) are omitted so a quiet day stays compact. The Claude Code
 * lane is informative: it is drawn from `agents` only and never takes part in the runs, the assignment lane or a total.
 */
export function layoutTimeline(data, { width, measure = textWidth } = {}) {
  const W = Math.max(280, Math.floor(width || 800));
  const compact = W < 560;
  const gutter = compact ? 8 : 92;
  const padR = 12;
  const scale = makeScale(data.axisStart, data.axisEnd, gutter, W - padR);
  const slices = data.slices || [];
  const runs = buildRuns(slices).filter((r) => r.end > data.axisStart && r.start < data.axisEnd); // zoomed in: the others are off screen
  const meetings = (data.meetings || []).filter((m) => m.end > data.axisStart && m.start < data.axisEnd);
  const gaps = (data.gaps || []).filter((g) => g.end > g.start && g.end > data.axisStart && g.start < data.axisEnd);
  const evidence = (data.evidence || []).filter((e) => e.ts >= data.axisStart && e.ts <= data.axisEnd);
  const agents = agentRuns((data.agents || []).filter((a) => a.end > data.axisStart && a.start < data.axisEnd));

  const present = { screen: true, assign: true, meetings: meetings.length > 0, agents: agents.length > 0, nodata: gaps.length > 0, evidence: evidence.length > 0 };
  const axisH = 28;
  let y = axisH;
  const lanes = [];
  for (const def of LANES) {
    if (!present[def.id]) continue;
    const labelH = compact ? 14 : 0;
    lanes.push({ ...def, y: y + labelH, labelY: compact ? y + 10 : y + def.h / 2 + 4, top: y });
    y += labelH + def.h + (def.id === 'screen' ? 3 : 9);
  }
  const height = y + 4;
  const laneY = (id) => lanes.find((l) => l.id === id);

  const marks = { runs: [], assign: [], meetings: [], agents: [], gaps: [], evidence: [] };
  const screen = laneY('screen');
  for (const r of runs) {
    const xa = scale.x(r.start);
    const xb = scale.x(r.end);
    const { x, w } = insetRect(xa, xb - xa);
    // a run nested in a meeting wears the colour of what was in front, with a band of the meeting's colour along its top
    const key = r.nested && r.kind === 'active' ? r.nested.app || 'other' : sliceAppKey(r);
    const m = { run: r, x, w, y: screen.y, h: screen.h, fill: appColor(key), key };
    const inkVar = appInk(key);
    m.ink = inkVar;
    m.text = fitText(r.nested ? r.nested.label || appName(r.nested.app) : r.label || appName(r.app), w - 12, 11, measure);
    if (r.nested) m.band = { fill: appColor('meeting'), h: Math.min(6, Math.max(3, Math.round(screen.h / 7))) };
    marks.runs.push(m);
  }
  const asg = laneY('assign');
  for (const r of runs) {
    if (!ASSIGN_LANE_STATES.has(r.state)) continue; // idle/locked/own UI are not assignable: nothing to show
    const xa = scale.x(r.start);
    const xb = scale.x(r.end);
    const { x, w } = insetRect(xa, xb - xa);
    marks.assign.push({ run: r, x, w, y: asg.y, h: asg.h, fill: ASSIGN_STATES[r.state]?.color || 'var(--ch-other)', state: r.state });
  }
  const mt = laneY('meetings');
  if (mt) {
    for (const m of meetings) {
      const xa = scale.x(m.start);
      const xb = scale.x(m.end);
      const { x, w } = insetRect(xa, xb - xa);
      const title = m.title || 'Meeting';
      const prefix = m.weak ? 'check: ' : '';
      marks.meetings.push({
        meeting: m,
        x,
        w,
        y: mt.y,
        h: mt.h,
        weak: !!m.weak,
        fill: appColor(m.app === 'manual' ? 'manual' : 'meeting'),
        ink: appInk('meeting'),
        text: fitText(prefix + title, w - 12, 11, measure),
      });
    }
  }
  const ag = laneY('agents');
  if (ag) {
    for (const r of agents) {
      const xa = scale.x(Math.max(r.start, data.axisStart));
      const xb = scale.x(Math.min(r.end, data.axisEnd));
      const { x, w } = insetRect(xa, xb - xa);
      const label = r.places.length === 1 ? r.places[0] : `${r.places.length} sessions`;
      marks.agents.push({ agent: r, x, w, y: ag.y, h: ag.h, text: fitText(label, w - 12, 11, measure) });
    }
  }
  const nd = laneY('nodata');
  if (nd) {
    for (const g of gaps) {
      const xa = scale.x(g.start);
      const xb = scale.x(g.end);
      marks.gaps.push({ gap: g, x: xa, w: Math.max(1.5, xb - xa), y: nd.y, h: nd.h, text: fitText('No data', xb - xa - 12, 11, measure) });
    }
  }
  const ev = laneY('evidence');
  if (ev) {
    for (const e of evidence) marks.evidence.push({ evidence: e, cx: scale.x(e.ts), cy: ev.y + ev.h / 2 });
  }
  const bounds = [];
  for (const s of slices) bounds.push(s.start, s.end);
  for (const m of meetings) bounds.push(m.start, m.end);
  bounds.sort((a, b) => a - b);
  return {
    width: W,
    height,
    compact,
    gutter,
    scale,
    lanes,
    ticks: niceTicks(data.axisStart, data.axisEnd, scale.x1 - scale.x0),
    marks,
    runs,
    boundaries: bounds,
    plot: { x0: scale.x0, x1: scale.x1, y0: axisH - 4, y1: height - 4 },
  };
}

/**
 * Everything under timestamp `ts` (for tooltips, the details panel and keyboard focus): the slice and run
 * on the screen lane, any meeting row, any gap, and commit markers within `evPx` pixels.
 */
export function describeAt(data, ts, { pxPerSec = 0.02, evPx = 12 } = {}) {
  const slices = data.slices || [];
  const sliceIdx = sliceIndexAt(slices, ts);
  const slice = sliceIdx >= 0 ? slices[sliceIdx] : null;
  const meeting = (data.meetings || []).find((m) => ts >= m.start && ts < m.end) || null;
  const agents = (data.agents || []).filter((a) => ts >= a.start && ts < a.end);
  const gap = (data.gaps || []).find((g) => ts >= g.start && ts < g.end) || null;
  const tol = pxPerSec > 0 ? evPx / pxPerSec : 0;
  const evidence = (data.evidence || []).filter((e) => Math.abs(e.ts - ts) <= tol);
  return { ts, slice, sliceIdx, meeting, agents, gap, evidence };
}

/** Pre-computed lane marks -> SVG group. Kept separate from layout so layout stays testable. */
function drawLayout(layout, uid) {
  const { scale, lanes, ticks, marks, compact } = layout;
  const root = svg('svg', {
    width: layout.width,
    height: layout.height,
    viewBox: `0 0 ${layout.width} ${layout.height}`,
    role: 'img',
    'aria-label': 'Day timeline',
    focusable: 'false',
  });
  const hatch = `ch-hatch-${uid}`;
  root.appendChild(
    svg(
      'defs',
      null,
      svg(
        'pattern',
        { id: hatch, patternUnits: 'userSpaceOnUse', width: 7, height: 7, patternTransform: 'rotate(45)' },
        svg('line', { x1: 0, y1: 0, x2: 0, y2: 7, class: 'ch-hatch-line' }),
      ),
    ),
  );
  // grid + axis
  for (const t of ticks) {
    const x = Math.round(scale.x(t.ts)) + 0.5;
    root.appendChild(svg('line', { x1: x, x2: x, y1: 20, y2: layout.height - 4, class: 'ch-grid-line' }));
    root.appendChild(svg('text', { x, y: 13, 'text-anchor': 'middle', class: 'ch-tick-label' }, t.label));
  }
  root.appendChild(svg('line', { x1: scale.x0, x2: scale.x1, y1: 21.5, y2: 21.5, class: 'ch-axis-line' }));
  for (const lane of lanes) {
    if (compact) root.appendChild(svg('text', { x: scale.x0, y: lane.labelY, class: 'ch-lane-label' }, lane.label));
    else root.appendChild(svg('text', { x: 0, y: lane.labelY, class: 'ch-lane-label' }, lane.label));
  }
  const rectAttrs = (m, extra) => ({ x: m.x, y: m.y, width: m.w, height: m.h, rx: m.w > 8 ? 3 : 1, ...extra });
  for (const m of marks.runs) {
    root.appendChild(svg('rect', rectAttrs(m, { fill: m.fill })));
    if (m.band) root.appendChild(svg('rect', { x: m.x, y: m.y, width: m.w, height: m.band.h, fill: m.band.fill, class: 'ch-in-meeting' }));
    if (m.text) {
      root.appendChild(svg('text', { x: m.x + 6, y: m.y + m.h / 2 + 4, class: 'ch-run-label', style: `fill:${m.ink}` }, m.text));
    }
  }
  for (const m of marks.assign) root.appendChild(svg('rect', rectAttrs(m, { fill: m.fill, rx: 2 })));
  for (const m of marks.gaps) {
    root.appendChild(svg('rect', rectAttrs(m, { fill: `url(#${hatch})`, rx: 2 })));
    if (m.text) root.appendChild(svg('text', { x: m.x + 6, y: m.y + m.h / 2 + 4, class: 'ch-run-label' }, m.text));
  }
  for (const m of marks.meetings) {
    if (m.weak) {
      root.appendChild(svg('rect', rectAttrs(m, { class: 'ch-meeting-weak', stroke: m.fill, x: m.x + 1, y: m.y + 1, width: Math.max(1, m.w - 2), height: m.h - 2 })));
      if (m.text) root.appendChild(svg('text', { x: m.x + 7, y: m.y + m.h / 2 + 4, class: 'ch-run-label', style: 'fill:var(--ch-ink)' }, m.text));
    } else {
      root.appendChild(svg('rect', rectAttrs(m, { fill: m.fill })));
      if (m.text) root.appendChild(svg('text', { x: m.x + 6, y: m.y + m.h / 2 + 4, class: 'ch-run-label', style: `fill:${m.ink}` }, m.text));
    }
  }
  for (const m of marks.agents) {
    root.appendChild(svg('rect', rectAttrs(m, { class: 'ch-agent', x: m.x + 0.75, y: m.y + 0.75, width: Math.max(1, m.w - 1.5), height: m.h - 1.5 })));
    if (m.text) root.appendChild(svg('text', { x: m.x + 6, y: m.y + m.h / 2 + 4, class: 'ch-run-label ch-agent-label' }, m.text));
  }
  for (const m of marks.evidence) {
    const r = 5;
    root.appendChild(
      svg('rect', {
        x: m.cx - r,
        y: m.cy - r,
        width: r * 2,
        height: r * 2,
        rx: 1,
        class: 'ch-diamond',
        transform: `rotate(45 ${m.cx} ${m.cy})`,
        fill: 'var(--ch-ink)',
      }),
    );
  }
  return root;
}

let chartUid = 0;

/**
 * Interactive timeline lanes. Returns a controller; `node` is a focusable element (role=application) whose
 * keyboard model mirrors the pointer one: Left/Right move through runs (and select them), Shift extends,
 * Enter/a activates, Escape clears. Callbacks:
 *   onHover(info|null)   info = describeAt(...) (null when the pointer leaves)
 *   onSelect(range|null) {start,end} after a drag, a click on a run, or keyboard movement
 *   onActivate()         Enter / double-click: the host opens its assign flow
 *   onEvidence(evidence) click on a commit marker
 *   onZoom({factor, anchorTs} | {reset:true})  Ctrl/Cmd + wheel (around the pointer), the + and - keys (around the selection or the
 *                        middle of the view) and 0; the host decides the window and calls setData again
 *   onPan({seconds})     Shift + wheel, or a sideways wheel / trackpad swipe
 */
export function createTimelineChart({ onHover, onSelect, onActivate, onEvidence, onZoom, onPan, tooltipRows } = {}) {
  chartUid += 1;
  const uid = chartUid;
  const live = el('div', { class: 'sr-only', 'aria-live': 'polite', role: 'status' });
  const stage = el('div', { class: 'ch-tl-stage' });
  const tip = createTooltip();
  const node = el(
    'div',
    {
      class: 'ch-tl',
      tabindex: '0',
      role: 'application',
      'aria-roledescription': 'timeline',
      'aria-label': 'Day timeline. Left and Right arrows move between activity blocks, Shift extends the selection, Enter assigns, Escape clears. Plus and minus zoom, 0 shows everything.',
    },
    stage,
    tip.node,
    live,
  );
  let data = null;
  let layout = null;
  let width = 0;
  let selection = null;
  let cursorRun = -1;
  let anchorRun = -1;
  let drag = null;
  let overlay = null;
  let crossLine = null;
  let selGroup = null;
  let ro = null;
  let raf = 0;

  function xOf(ts) {
    return layout.scale.x(ts);
  }

  function drawOverlay() {
    if (!layout) return;
    const root = stage.firstChild;
    if (!root) return;
    if (selGroup && selGroup.parentNode) selGroup.parentNode.removeChild(selGroup);
    selGroup = svg('g', { class: 'ch-sel-group' });
    let sel = drag && drag.moved ? { start: Math.min(drag.t0, drag.t1), end: Math.max(drag.t0, drag.t1) } : selection;
    if (sel && data && (sel.end <= data.axisStart || sel.start >= data.axisEnd)) sel = null; // zoomed somewhere else
    const { plot } = layout;
    if (data && Number.isFinite(data.now) && data.now >= data.axisStart && data.now <= data.axisEnd) {
      const x = xOf(data.now);
      selGroup.appendChild(svg('line', { x1: x, x2: x, y1: 18, y2: plot.y1, class: 'ch-now' }));
      selGroup.appendChild(svg('text', { x: Math.min(x + 4, layout.width - 24), y: 27, class: 'ch-now-label' }, 'now'));
    }
    // The range pill sits on the axis row: axis labels under it are hidden so no half-covered label is left behind.
    let pill = null;
    if (sel && sel.end > sel.start) {
      const xa = xOf(sel.start);
      const xb = xOf(sel.end);
      selGroup.appendChild(svg('rect', { x: xa, y: 22, width: Math.max(2, xb - xa), height: plot.y1 - 22, class: 'ch-sel-fill' }));
      selGroup.appendChild(svg('line', { x1: xa, x2: xa, y1: 22, y2: plot.y1, class: 'ch-sel-edge' }));
      selGroup.appendChild(svg('line', { x1: xb, x2: xb, y1: 22, y2: plot.y1, class: 'ch-sel-edge' }));
      const label = `${fmtClock(sel.start)}–${fmtClock(sel.end)} · ${fmtDuration(sel.end - sel.start)}`;
      const lw = textWidth(label, 11, 600) + 10;
      const lx = Math.min(Math.max(plot.x0, (xa + xb) / 2 - lw / 2), layout.width - lw - 2);
      selGroup.appendChild(svg('rect', { x: lx, y: 2, width: lw, height: 16, rx: 4, class: 'ch-surface' }));
      selGroup.appendChild(svg('text', { x: lx + 5, y: 14, class: 'ch-sel-label' }, label));
      pill = { x0: lx - 4, x1: lx + lw + 4 };
    }
    if (root.querySelectorAll) {
      for (const t of root.querySelectorAll('.ch-tick-label')) {
        const x = Number(t.getAttribute('x'));
        const half = textWidth(t.textContent || '', 11, 400) / 2;
        const hide = pill && x + half > pill.x0 && x - half < pill.x1;
        if (hide) t.setAttribute('visibility', 'hidden');
        else t.removeAttribute('visibility');
      }
    }
    if (cursorRun >= 0 && layout.runs[cursorRun] && !drag) {
      const r = layout.runs[cursorRun];
      const xa = xOf(r.start);
      const xb = xOf(r.end);
      const screen = layout.lanes.find((l) => l.id === 'screen');
      selGroup.appendChild(svg('rect', { x: xa, y: screen.y - 1, width: Math.max(2, xb - xa), height: screen.h + 2, rx: 3, class: 'ch-cursor-ring' }));
    }
    root.appendChild(selGroup);
    if (overlay) root.appendChild(overlay); // keep the hit layer on top
  }

  function buildOverlay(root) {
    const { plot } = layout;
    overlay = svg('rect', { x: plot.x0, y: 0, width: plot.x1 - plot.x0, height: layout.height, class: 'ch-overlay' });
    crossLine = svg('line', { x1: 0, x2: 0, y1: 20, y2: plot.y1, class: 'ch-cross', visibility: 'hidden' });
    root.appendChild(crossLine);
    overlay.addEventListener('pointermove', onPointerMove);
    overlay.addEventListener('pointerdown', onPointerDown);
    overlay.addEventListener('pointerup', onPointerUp);
    overlay.addEventListener('pointercancel', onPointerCancel);
    overlay.addEventListener('pointerleave', onPointerLeave);
    overlay.addEventListener('dblclick', () => onActivate && onActivate());
    root.appendChild(overlay);
  }

  function localX(ev) {
    const box = overlay.getBoundingClientRect();
    const k = box.width ? layout.plot.x1 - layout.plot.x0 : 1;
    const ratio = box.width ? k / box.width : 1;
    return layout.plot.x0 + (ev.clientX - box.left) * ratio;
  }

  function describe(ts) {
    return describeAt(data, ts, { pxPerSec: layout.scale.pxPerSec });
  }

  function showTip(ev, ts, info) {
    const rows = tooltipRows ? tooltipRows(info) : null;
    if (!rows || !rows.length) {
      tip.hide();
      return;
    }
    const box = node.getBoundingClientRect();
    tip.show(ev.clientX - box.left, ev.clientY - box.top, { title: `${fmtClock(ts)}`, rows }, node);
  }

  function onPointerMove(ev) {
    if (!data || !layout) return;
    const x = localX(ev);
    const ts = layout.scale.t(x);
    if (drag) {
      drag.t1 = snapTime(ts, layout.boundaries, layout.scale.pxPerSec);
      if (Math.abs(x - drag.x0) > 4) drag.moved = true;
      if (drag.moved) {
        tip.hide();
        drawOverlay();
        return;
      }
    }
    crossLine.setAttribute('x1', String(x));
    crossLine.setAttribute('x2', String(x));
    crossLine.setAttribute('visibility', 'visible');
    const info = describe(ts);
    if (onHover) onHover(info);
    showTip(ev, ts, info);
  }

  function onPointerDown(ev) {
    if (ev.button !== undefined && ev.button !== 0) return;
    if (!data || !layout) return;
    const x = localX(ev);
    const ts = snapTime(layout.scale.t(x), layout.boundaries, layout.scale.pxPerSec);
    drag = { x0: x, t0: ts, t1: ts, moved: false };
    try {
      overlay.setPointerCapture(ev.pointerId);
    } catch {
      /* capture is best effort (synthetic events in tests) */
    }
    node.focus({ preventScroll: true });
  }

  function onPointerUp(ev) {
    if (!drag) return;
    const d = drag;
    drag = null;
    try {
      overlay.releasePointerCapture(ev.pointerId);
    } catch {
      /* not captured */
    }
    if (d.moved) {
      const start = Math.floor(Math.min(d.t0, d.t1));
      const end = Math.ceil(Math.max(d.t0, d.t1));
      if (end - start >= 1) {
        selection = { start, end };
        cursorRun = -1;
        anchorRun = -1;
        drawOverlay();
        if (onSelect) onSelect(selection);
        return;
      }
    }
    // a click: a commit marker, else the run under the pointer
    const px = localX(ev);
    const ts = layout.scale.t(px);
    const marker = isEvidenceLane(ev) ? layout.marks.evidence.find((m) => Math.abs(px - m.cx) <= 12) : null;
    if (marker && onEvidence) {
      onEvidence(marker.evidence);
      return;
    }
    const idx = layout.runs.findIndex((r) => ts >= r.start && ts < r.end);
    if (idx >= 0) selectRun(idx, false);
    else {
      selection = null;
      cursorRun = -1;
      drawOverlay();
      if (onSelect) onSelect(null);
    }
  }

  function isEvidenceLane(ev) {
    const lane = layout.lanes.find((l) => l.id === 'evidence');
    if (!lane) return false;
    const box = overlay.getBoundingClientRect();
    const y = ev.clientY - box.top;
    return y >= lane.y - 8 && y <= lane.y + lane.h + 8;
  }

  function onPointerCancel() {
    drag = null;
    drawOverlay();
  }

  function onPointerLeave() {
    if (drag) return;
    crossLine.setAttribute('visibility', 'hidden');
    tip.hide();
    if (onHover) onHover(null);
  }

  function selectRun(idx, extend) {
    const r = layout.runs[idx];
    if (!r) return;
    if (extend && anchorRun >= 0 && layout.runs[anchorRun]) {
      const a = layout.runs[Math.min(anchorRun, idx)];
      const b = layout.runs[Math.max(anchorRun, idx)];
      selection = { start: a.start, end: b.end };
    } else {
      anchorRun = idx;
      selection = { start: r.start, end: r.end };
    }
    cursorRun = idx;
    drawOverlay();
    const label = `${fmtClock(selection.start)} to ${fmtClock(selection.end)}, ${fmtDuration(selection.end - selection.start)}, ${runText(r)}`;
    live.textContent = `Selected ${label}`;
    if (onHover) onHover(describe(r.start + (r.end - r.start) / 2));
    if (onSelect) onSelect(selection);
  }

  function zoomAnchor() {
    if (selection) return (selection.start + selection.end) / 2;
    return layout ? (layout.scale.t0 + layout.scale.t1) / 2 : NaN;
  }

  node.addEventListener('wheel', (ev) => {
    if (!layout || !data) return;
    if (ev.ctrlKey || ev.metaKey) {
      if (!onZoom) return;
      ev.preventDefault(); // the browser would zoom the whole page
      onZoom({ factor: Math.exp(Math.max(-200, Math.min(200, ev.deltaY)) * 0.0025), anchorTs: layout.scale.t(localX(ev)) });
      return;
    }
    const sideways = ev.shiftKey ? (ev.deltaX || ev.deltaY) : (Math.abs(ev.deltaX) > Math.abs(ev.deltaY) ? ev.deltaX : 0);
    if (!sideways || !onPan) return; // a plain wheel scrolls the page
    ev.preventDefault();
    onPan({ seconds: sideways / layout.scale.pxPerSec });
  }, { passive: false });

  node.addEventListener('keydown', (ev) => {
    if (onZoom && layout && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
      if (ev.key === '+' || ev.key === '=' || ev.key === '-' || ev.key === '_') {
        onZoom({ factor: ev.key === '+' || ev.key === '=' ? 0.5 : 2, anchorTs: zoomAnchor() });
        ev.preventDefault();
        ev.stopPropagation();
        return;
      }
      if (ev.key === '0') {
        onZoom({ reset: true });
        ev.preventDefault();
        ev.stopPropagation();
        return;
      }
    }
    if (!layout || !layout.runs.length) return;
    if (ev.key === 'ArrowRight' || ev.key === 'ArrowLeft') {
      const dir = ev.key === 'ArrowRight' ? 1 : -1;
      let idx = cursorRun;
      if (idx < 0) idx = dir > 0 ? 0 : layout.runs.length - 1;
      else idx = Math.min(layout.runs.length - 1, Math.max(0, idx + dir));
      selectRun(idx, ev.shiftKey);
      ev.preventDefault();
      ev.stopPropagation(); // the global day navigation uses the same keys
    } else if (ev.key === 'Home' || ev.key === 'End') {
      selectRun(ev.key === 'Home' ? 0 : layout.runs.length - 1, ev.shiftKey);
      ev.preventDefault();
    } else if (ev.key === 'Enter') {
      if (onActivate) onActivate();
      ev.preventDefault();
    } else if (ev.key === 'Escape') {
      if (selection) {
        selection = null;
        cursorRun = -1;
        anchorRun = -1;
        drawOverlay();
        if (onSelect) onSelect(null);
        ev.preventDefault();
        ev.stopPropagation();
      }
    }
  });

  function render() {
    if (!data) return;
    const w = Math.floor(node.clientWidth || width || 800);
    width = w;
    layout = layoutTimeline(data, { width: w });
    const root = drawLayout(layout, uid);
    clear(stage).appendChild(root);
    buildOverlay(root);
    drawOverlay();
  }

  function schedule() {
    if (typeof requestAnimationFrame !== 'function') return render();
    if (raf) return undefined;
    raf = requestAnimationFrame(() => {
      raf = 0;
      render();
    });
    return undefined;
  }

  if (typeof ResizeObserver === 'function') {
    ro = new ResizeObserver(() => {
      const w = Math.floor(node.clientWidth || 0);
      if (w && Math.abs(w - width) > 1) schedule();
    });
    ro.observe(node);
  }

  return {
    node,
    /** data = {axisStart, axisEnd, slices, meetings, gaps, evidence, now}; repaints, keeping the selection. */
    setData(next) {
      if (data && next && (next.axisStart !== data.axisStart || next.axisEnd !== data.axisEnd)) {
        cursorRun = -1; // the runs on screen changed with the window: an index into the old list would point at another block
        anchorRun = -1;
      }
      data = next;
      render();
    },
    getLayout: () => layout,
    getSelection: () => selection,
    setSelection(sel) {
      selection = sel && sel.end > sel.start ? { start: sel.start, end: sel.end } : null;
      if (!selection) {
        cursorRun = -1;
        anchorRun = -1;
      }
      drawOverlay();
    },
    setBusy(on) {
      if (on) node.classList.add('ch-busy');
      else node.classList.remove('ch-busy');
    },
    destroy() {
      if (ro) ro.disconnect();
      if (raf && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(raf);
      raf = 0;
    },
  };
}

// ---------------------------------------------------------------------------------------------------
// Tooltip
// ---------------------------------------------------------------------------------------------------

/**
 * One tooltip element per chart. Rows are {key?: cssColor, value, label}: the value leads (strong) and the
 * label follows, a short stroke keys the series. Text only; never markup.
 */
export function createTooltip() {
  const node = el('div', { class: 'ch-tip', role: 'tooltip', hidden: true });
  return {
    node,
    show(x, y, { title, rows }, host) {
      clear(node);
      if (title) node.appendChild(el('div', { class: 'ch-tip-title' }, title));
      for (const r of rows) {
        const row = el('div', { class: 'ch-tip-row' });
        if (r.key) {
          const k = el('span', { class: 'ch-tip-key' });
          k.style.background = r.key;
          row.appendChild(k);
        }
        if (r.value !== undefined && r.value !== null && r.value !== '') row.appendChild(el('span', { class: 'ch-tip-val' }, String(r.value)));
        if (r.label) row.appendChild(el('span', { class: 'ch-tip-label' }, String(r.label)));
        node.appendChild(row);
      }
      node.removeAttribute('hidden');
      const hostW = (host && host.clientWidth) || 0;
      const tw = node.offsetWidth || 220;
      let left = x + 14;
      if (hostW && left + tw > hostW - 4) left = Math.max(2, x - tw - 14);
      node.style.left = `${Math.max(2, left)}px`;
      node.style.top = `${Math.max(2, y + 16)}px`;
    },
    hide() {
      node.setAttribute('hidden', '');
    },
  };
}

/** Attach hover + focus tooltips to a mark (bars, segments): same details on pointer and keyboard. */
export function attachTip(target, tip, host, getContent) {
  const place = (ev) => {
    const box = host.getBoundingClientRect();
    const t = target.getBoundingClientRect();
    const x = ev && ev.clientX !== undefined ? ev.clientX - box.left : t.left - box.left + t.width / 2;
    const y = ev && ev.clientY !== undefined ? ev.clientY - box.top : t.top - box.top + t.height;
    tip.show(x, y, getContent(), host);
  };
  target.addEventListener('pointermove', place);
  target.addEventListener('focus', () => place(null));
  target.addEventListener('pointerleave', () => tip.hide());
  target.addEventListener('blur', () => tip.hide());
}

// ---------------------------------------------------------------------------------------------------
// Legend, bars, segmented bar, tiles, table, card
// ---------------------------------------------------------------------------------------------------

/** items: [{label, color?, kind?: 'rect'|'hatch'|'diamond'|'weak', detail?}] */
export function legend(items, { label = 'Legend' } = {}) {
  const ul = el('ul', { class: 'ch-legend', 'aria-label': label });
  for (const it of items) {
    const sw = el('span', { class: `ch-sw${it.kind === 'hatch' ? ' ch-sw-hatch' : ''}${it.kind === 'diamond' ? ' ch-sw-diamond' : ''}${it.kind === 'weak' ? ' ch-sw-weak' : ''}${it.kind === 'agent' ? ' ch-sw-agent' : ''}`, 'aria-hidden': 'true' });
    if (it.color && it.kind !== 'hatch' && it.kind !== 'weak' && it.kind !== 'agent') sw.style.background = it.color;
    if (it.kind === 'diamond') sw.style.background = 'var(--ch-ink)';
    ul.appendChild(el('li', null, sw, el('span', null, it.label), it.detail ? el('span', { class: 'muted' }, it.detail) : null));
  }
  return ul;
}

/** Share of `part` in `total` as a rounded percentage string ("46%"; "<1%" for tiny non-zero parts). */
export function pct(part, total) {
  if (!(total > 0) || !(part > 0)) return '0%';
  const p = (part / total) * 100;
  return p < 1 ? '<1%' : `${Math.round(p)}%`;
}

/**
 * Ranked horizontal bars (largest first, one baseline). rows: [{key, label, value, color?, extra?: [{label,value}],
 * onClick?}]. The value sits at the bar tip; the tooltip adds share and extras; the table twin carries
 * everything without hover.
 */
export function barList(rows, { total, format = fmtDuration, ariaLabel = 'Bar chart', color } = {}) {
  const sum = total ?? rows.reduce((a, r) => a + r.value, 0);
  const max = rows.reduce((a, r) => Math.max(a, r.value), 0) || 1;
  const tip = createTooltip();
  const ul = el('ul', { class: 'ch-bars', 'aria-label': ariaLabel });
  const wrap = el('div', { style: 'position:relative' }, ul, tip.node);
  for (const r of rows) {
    const fill = el('span', { class: 'ch-bar-fill' });
    fill.style.setProperty('--r', String(Math.max(0, r.value / max)));
    fill.style.setProperty('--bar', r.color || color || 'var(--ch-bar)');
    if (r.inner > 0 && r.value > 0) {
      const inner = el('span', { class: 'ch-bar-fill-in' });
      inner.style.width = `${Math.min(100, (r.inner / r.value) * 100)}%`;
      fill.appendChild(inner);
    }
    const li = el(
      'li',
      { class: 'ch-bar-row', tabindex: '0', 'aria-label': `${r.label}: ${format(r.value)}, ${pct(r.value, sum)}` },
      el('span', { class: 'ch-bar-label', title: r.label }, r.label),
      el('span', { class: 'ch-bar-track' }, fill, el('span', { class: 'ch-bar-val' }, format(r.value))),
    );
    if (r.onClick) {
      li.addEventListener('click', r.onClick);
      li.style.cursor = 'pointer';
    }
    attachTip(li, tip, wrap, () => ({
      rows: [
        { key: r.color || color || 'var(--ch-bar)', value: format(r.value), label: `${r.label} · ${pct(r.value, sum)}` },
        ...(r.extra || []).map((e) => ({ value: e.value, label: e.label })),
      ],
    }));
    ul.appendChild(li);
  }
  return wrap;
}

/**
 * One whole split into parts. `tall` (28px) prints each part's share inside the block when it is wide
 * enough; thin (8px) prints nothing. Parts at zero draw nothing. Names live in the legend; amounts in tooltip.
 */
export function segmentedBar(parts, { tall = true, format = fmtDuration, ariaLabel = 'Breakdown' } = {}) {
  const live = parts.filter((p) => p.value > 0);
  const total = live.reduce((a, p) => a + p.value, 0);
  const tip = createTooltip();
  const bar = el('div', { class: `ch-seg${tall ? '' : ' ch-seg-thin'}`, role: 'group', 'aria-label': ariaLabel });
  const wrap = el('div', { style: 'position:relative' }, bar, tip.node);
  for (const p of live) {
    const share = (p.value / total) * 100;
    const part = el('span', {
      class: 'ch-seg-part',
      tabindex: '0',
      role: 'img',
      'aria-label': `${p.label}: ${format(p.value)}, ${pct(p.value, total)}`,
    });
    part.style.flex = `${p.value} 1 0`;
    part.style.background = p.color;
    if (p.ink) part.style.color = p.ink;
    if (tall && share >= 11) part.appendChild(document.createTextNode(pct(p.value, total)));
    attachTip(part, tip, wrap, () => ({ rows: [{ key: p.color, value: format(p.value), label: `${p.label} · ${pct(p.value, total)}` }] }));
    bar.appendChild(part);
  }
  if (!live.length) bar.appendChild(el('span', { class: 'muted small', style: { padding: '0 8px' } }, 'Nothing tracked'));
  return wrap;
}

/** Stat tile: label (sentence case) + value (proportional figures) + optional sub line. tone 'warn' adds a marker glyph. */
export function statTile({ label, value, sub, tone, onClick, title }) {
  return el(
    onClick ? 'button' : 'div',
    { class: ['tile', tone && `tile-${tone}`], type: onClick ? 'button' : null, title, onclick: onClick || null },
    el('div', { class: 'tile-label' }, label),
    el('div', { class: 'tile-value' }, value),
    sub ? el('div', { class: 'tile-sub' }, sub) : null,
  );
}

/**
 * Accessible table twin of a chart. columns: [{key, label, num?, render?(row)}] where render may return a string
 * or a Node. Rows beyond `limit` are cut with a note (the chart never needs more than a few hundred).
 */
export function dataTable({ columns, rows, caption, limit = 400 }) {
  const shown = rows.slice(0, limit);
  const head = el('tr', null, ...columns.map((c) => el('th', { scope: 'col', class: c.num ? 'num' : null }, c.label)));
  const body = shown.map((row) =>
    el(
      'tr',
      null,
      ...columns.map((c) => {
        const v = c.render ? c.render(row) : row[c.key];
        return el('td', { class: c.num ? 'num' : null }, v === undefined || v === null ? '' : typeof v === 'object' ? v : String(v));
      }),
    ),
  );
  const table = el('table', { class: 'table' }, caption ? el('caption', { class: 'sr-only' }, caption) : null, el('thead', null, head), el('tbody', null, ...body));
  const note = rows.length > limit ? el('p', { class: 'muted small' }, `Showing the first ${limit} of ${rows.length} rows.`) : null;
  return el('div', null, el('div', { class: 'table-wrap ch-scroll' }, table), note);
}

/**
 * Chart container: title, actions, and the table-view toggle (the accessible twin of every chart).
 * `chart` and `table` are Nodes; the toggle swaps them without losing either.
 */
export function chartCard({ title, subtitle, chart, table, actions = [], legendNode, id }) {
  const chartPane = el('div', { class: 'ch-pane-chart' }, chart);
  const tablePane = el('div', { class: 'ch-pane-table', hidden: true }, table || null);
  const toggle = el('button', { class: 'btn btn-small', type: 'button', 'aria-pressed': 'false' }, 'Table view');
  toggle.addEventListener('click', () => {
    const on = toggle.getAttribute('aria-pressed') !== 'true';
    toggle.setAttribute('aria-pressed', on ? 'true' : 'false');
    toggle.textContent = on ? 'Chart view' : 'Table view';
    if (on) {
      chartPane.setAttribute('hidden', '');
      tablePane.removeAttribute('hidden');
    } else {
      tablePane.setAttribute('hidden', '');
      chartPane.removeAttribute('hidden');
    }
  });
  const head = el('div', { class: 'card-head' }, el('h3', null, title), el('div', { class: 'row gap' }, ...actions, table ? toggle : null));
  const card = el('section', { class: 'card', id: id || null, 'aria-label': title }, head, subtitle ? el('p', { class: 'muted small' }, subtitle) : null, chartPane, tablePane, legendNode || null);
  return { node: card, chartPane, tablePane, toggle };
}

const FOCUSABLE = 'a[href], button, input, select, textarea, summary, [tabindex]';

function focusKey(node) {
  return [node.tagName, node.id || '', node.getAttribute('aria-label') || '', String(node.textContent || '').slice(0, 40)].join('|');
}

/**
 * Run `rebuild`, which replaces the children of `roots`, and keep the keyboard where it was: when the focused element lives in
 * one of the roots it is found again afterwards (same id/label/text first, else the same position). A view that refreshes on a
 * timer would otherwise drop the focus to the page body every few seconds.
 */
export function keepFocus(roots, rebuild) {
  const doc = globalThis.document;
  const active = doc && doc.activeElement;
  const list = (root) => [...root.querySelectorAll(FOCUSABLE)];
  let at = -1;
  let idx = -1;
  if (active && active !== doc.body) {
    at = roots.findIndex((r) => r && r !== active && r.contains(active));
    if (at >= 0) idx = list(roots[at]).indexOf(active);
  }
  const key = idx >= 0 ? focusKey(active) : '';
  rebuild();
  if (idx < 0) return;
  const after = list(roots[at]);
  if (!after.length) return;
  if (after.includes(active)) {
    // the node came back (a rebuild that takes a subtree out and puts it back): taking a focused node out of the page blurs it
    if (doc.activeElement !== active) active.focus({ preventScroll: true });
    return;
  }
  const target = after.find((n) => focusKey(n) === key) || after[Math.min(idx, after.length - 1)];
  target.focus({ preventScroll: true });
}


// ---------------------------------------------------------------------------------------------------
// Helpers shared by the views (pure)
// ---------------------------------------------------------------------------------------------------

/** Stable identity of a clause ({facet: matcher}) so duplicates collapse regardless of key order or matcher style. */
export function clauseKey(clause) {
  const norm = (m) => (m && typeof m === 'object' ? `${m.op || 'equals'}:${String(m.value ?? '').toLowerCase()}` : `equals:${String(m ?? '').toLowerCase()}`);
  return Object.keys(clause || {})
    .sort()
    .map((k) => `${k}=${norm(clause[k])}`)
    .join('|');
}

/** Drop empty and duplicate clauses, keep first-seen order. */
export function uniqueClauses(list) {
  const seen = new Set();
  const out = [];
  for (const c of list || []) {
    if (!c || typeof c !== 'object' || !Object.keys(c).length) continue;
    const k = clauseKey(c);
    if (seen.has(k)) continue;
    seen.add(k);
    out.push(c);
  }
  return out;
}

// http(s) link to a work package in the configured OpenProject, or null: ui.js builds every OpenProject link
export { wpHref } from './ui.js';

/**
 * Human description of an assignment object (SPEC 7.2) for details panels and badges.
 * kind: unassigned | mixed | rule | manual | push | ignored
 */
export function describeAssignment(a) {
  if (!a) return { kind: 'unassigned', title: 'Unassigned', detail: '', ruleId: null, wpId: null, wpLabel: '' };
  const wpLabel = a.wp_label || (a.wp_key ? `${a.wp_key}` : a.wp_id ? `#${a.wp_id}` : '');
  const base = { ruleId: a.rule_id ?? null, wpId: a.wp_id ?? null, wpLabel, manualId: a.manual_id ?? null, pushId: a.push_id ?? null };
  if (a.mixed) return { ...base, kind: 'mixed', title: 'Mixed outcomes', detail: 'This block resolves to more than one work package or state.' };
  if (a.source === 'push') {
    return { ...base, kind: 'push', title: 'Pushed to OpenProject', detail: a.push_id ? `Time entry batch #${a.push_id}. It can no longer be changed here.` : 'It can no longer be changed here.' };
  }
  const by = a.source === 'rule' ? `rule #${a.rule_id}${a.rule_name ? ` ${a.rule_name}` : ''}` : a.source === 'manual' ? 'a manual assignment' : 'a rule';
  if (a.action === 'ignore') return { ...base, kind: 'ignored', title: `Ignored as not work by ${by}`, detail: '' };
  if (a.source === 'rule') return { ...base, kind: 'rule', title: `Assigned by rule #${a.rule_id}${a.rule_name ? ` ${a.rule_name}` : ''}`, detail: '' };
  if (a.source === 'manual') return { ...base, kind: 'manual', title: 'Assigned manually', detail: '' };
  return { ...base, kind: 'rule', title: 'Assigned', detail: '' };
}
