// Pure functions that turn Chrome window/tab objects into the ingest payload and apply the
// privacy rules of docs/CONTRACT-ingest.md ("Privacy at the source"). No chrome.* access here,
// so everything in this file can be unit-tested with plain Node.

import { MAX_TITLE_CHARS, MAX_URL_CHARS, MAX_TABS_PER_WINDOW, MAX_WINDOWS } from './config.js';
import { callFor } from './call.js';
import { mailFor } from './mail.js';

const TAB_KIND = Object.freeze({ WEB: 'web', FILE: 'file', INTERNAL: 'internal', NONE: 'none' });

function clip(text, max) {
  return text.length > max ? text.slice(0, max) : text;
}

/**
 * Classify and sanitise one URL.
 *
 *  - http(s): `origin + pathname` (query string, fragment and credentials removed) unless
 *    `sendQueryStrings` is true, in which case query + fragment are kept (credentials never are).
 *  - file:    `file:///` + basename only; the directory part and the query are dropped.
 *  - every other scheme (chrome://, chrome-extension://, devtools://, about:, view-source:,
 *    data:, blob:, javascript:, ...) is treated as internal: url null (and title null).
 *  - empty / unparsable: nothing known.
 *
 * Returns { kind, url, directoryListing }.
 */
export function sanitizeUrl(raw, { sendQueryStrings = false } = {}) {
  if (typeof raw !== 'string' || raw === '') {
    return { kind: TAB_KIND.NONE, url: null, directoryListing: false };
  }
  let u;
  try {
    u = new URL(raw);
  } catch {
    return { kind: TAB_KIND.NONE, url: null, directoryListing: false };
  }

  if (u.protocol === 'http:' || u.protocol === 'https:') {
    let out;
    if (sendQueryStrings) {
      u.username = '';
      u.password = '';
      out = u.href;
    } else {
      out = u.origin + u.pathname;
    }
    return { kind: TAB_KIND.WEB, url: clip(out, MAX_URL_CHARS), directoryListing: false };
  }

  if (u.protocol === 'file:') {
    const segments = u.pathname.split('/');
    const base = segments[segments.length - 1] || '';
    return {
      kind: TAB_KIND.FILE,
      url: clip(`file:///${base}`, MAX_URL_CHARS),
      // Chrome titles directory listings "Index of /full/path", which would leak the path.
      directoryListing: base === '',
    };
  }

  return { kind: TAB_KIND.INTERNAL, url: null, directoryListing: false };
}

/**
 * Build the contract's tab object from a chrome.tabs.Tab.
 * `windowIncognito` is the incognito flag of the owning window. `mailEntry` is what the tab's mail content script (Outlook, Gmail)
 * last reported (lib/mail.js): it becomes `mail: {subject, to}` on the active tab of a mail page, nowhere else. `callEntry` is what its
 * Teams content script last reported (lib/call.js): it becomes `call: {name}` on a tab of a Teams page that is in a call, nowhere else.
 */
export function sanitizeTab(tab, windowIncognito, settings, mailEntry = null, callEntry = null) {
  const incognito = Boolean(windowIncognito || tab.incognito);
  const out = {
    id: tab.id ?? null,
    index: Number.isInteger(tab.index) ? tab.index : 0,
    active: Boolean(tab.active),
    pinned: Boolean(tab.pinned),
    audible: Boolean(tab.audible),
    url: null,
    title: null,
  };
  if (incognito && !settings.trackIncognito) return out;

  // `url` is empty while a brand-new tab has not committed yet; `pendingUrl` is then the target.
  const rawUrl = tab.url || tab.pendingUrl || '';
  const { kind, url, directoryListing } = sanitizeUrl(rawUrl, settings);
  if (kind === TAB_KIND.INTERNAL || kind === TAB_KIND.NONE) return out;

  out.url = url;
  if (typeof tab.title === 'string' && !directoryListing) {
    out.title = clip(tab.title, MAX_TITLE_CHARS);
  }
  const mail = mailFor(tab, out.url, mailEntry);
  if (mail) out.mail = mail;
  const call = callFor(tab, out.url, callEntry);
  if (call) out.call = call;
  return out;
}

/**
 * Keep at most `max` tabs of one window (the daemon refuses a window with more, and with it the whole
 * sample). `tabs` are sanitised tabs sorted by `index`; the result is a subset in the same order with the
 * browser's own `index` values (nothing is renumbered). A window within the bound is returned as is.
 *
 * Slots go, in this order, to: the active tab (the daemon expects exactly one per window), audible tabs (a
 * call in a background tab is a meeting signal), pinned tabs, then the tabs nearest the active one by index.
 * Every class is capped by the slots still free, so the bound holds even with more than `max` pinned tabs.
 */
export function clampTabs(tabs, max = MAX_TABS_PER_WINDOW) {
  if (tabs.length <= max) return tabs;
  const activeTab = tabs.find((t) => t.active);
  const anchor = activeTab ? activeTab.index : 0;
  const nearest = (a, b) => Math.abs(a.index - anchor) - Math.abs(b.index - anchor) || a.index - b.index;
  const keep = new Set();
  const take = (candidates) => {
    for (const t of [...candidates].sort(nearest)) {
      if (keep.size >= max) return;
      keep.add(t);
    }
  };
  take(tabs.filter((t) => t.active));
  take(tabs.filter((t) => t.audible));
  take(tabs.filter((t) => t.pinned));
  take(tabs);
  return tabs.filter((t) => keep.has(t));
}

/**
 * Keep at most `max` windows (the daemon refuses a sample with more). `windows` are sanitised windows
 * sorted by `id`, with `focused` already normalised; the result is a subset in the same order. The focused
 * window is kept first, then windows that have tabs, then the empty ones. A list within the bound is
 * returned as is.
 */
export function clampWindows(windows, max = MAX_WINDOWS) {
  if (windows.length <= max) return windows;
  const rank = (w) => (w.focused ? 0 : w.tabs.length ? 1 : 2);
  const keep = new Set([...windows].sort((a, b) => rank(a) - rank(b) || a.id - b.id).slice(0, max));
  return windows.filter((w) => keep.has(w));
}

/** Build the contract's window object from a chrome.windows.Window (populated with tabs). `mailByTab`, `callByTab`: see sanitizeTab. */
export function sanitizeWindow(win, settings, mailByTab = null, callByTab = null) {
  const incognito = Boolean(win.incognito);
  const tabs = clampTabs(
    (win.tabs || [])
      .map((tab) => sanitizeTab(tab, incognito, settings, mailByTab ? mailByTab[tab.id] : null, callByTab ? callByTab[tab.id] : null))
      .sort((a, b) => a.index - b.index),
  );
  return {
    id: win.id,
    type: typeof win.type === 'string' ? win.type : 'normal',
    focused: Boolean(win.focused),
    incognito,
    state: typeof win.state === 'string' ? win.state : 'normal',
    tabs,
  };
}

/**
 * Build the full POST /api/ingest/browser body.
 *
 * `lastFocusedId` (optional) is the id of chrome.windows.getLastFocused(). Real Chrome reports at
 * most one window with focused === true, but some environments (headless Chrome reports every
 * window as focused) do not; the payload must always be consistent, so exactly one window, or
 * none, is marked focused and `focused_window_id` points at it.
 *
 * The result always stays inside the daemon's bounds (at most 100 tabs per window, 300 windows; see
 * clampTabs and clampWindows), so a big window degrades to its most relevant tabs instead of making
 * the daemon refuse the whole sample. The focused window is never the one that is dropped.
 *
 * `mail` (optional) maps a tab id to the mail message its page reported; pass it only while the daemon wants the details.
 * `calls` (optional) maps a tab id to the Teams call its page reported; pass it only while the daemon wants it.
 */
export function buildPayload({ windows, settings, instance, ts, reason, lastFocusedId = null, mail = null, calls = null }) {
  const outWindows = (windows || [])
    .filter((w) => Number.isInteger(w.id))
    .map((w) => sanitizeWindow(w, settings, mail, calls))
    .sort((a, b) => a.id - b.id);
  const candidates = outWindows.filter((w) => w.focused);
  let focusedId = null;
  if (candidates.length === 1) focusedId = candidates[0].id;
  else if (candidates.length > 1) {
    focusedId = candidates.some((w) => w.id === lastFocusedId) ? lastFocusedId : candidates[0].id;
  }
  for (const w of outWindows) w.focused = w.id === focusedId;
  return {
    v: 1,
    ts,
    reason,
    browser: 'chrome',
    instance,
    label: settings.label ? settings.label : null,
    focused_window_id: focusedId,
    windows: clampWindows(outWindows),
  };
}

/**
 * Shrink a payload that would exceed the daemon's 1 MiB body limit (many windows full of tabs).
 * Step 1 drops titles of background tabs; step 2 drops their URLs too. The active tab of each
 * window is always kept intact. Returns the (possibly new) payload.
 */
export function fitPayload(payload, maxBytes, sizeOf = (p) => new TextEncoder().encode(JSON.stringify(p)).length) {
  if (sizeOf(payload) <= maxBytes) return payload;
  const strip = (dropUrl) => ({
    ...payload,
    windows: payload.windows.map((w) => ({
      ...w,
      tabs: w.tabs.map((t) =>
        t.active ? t : { ...t, title: null, url: dropUrl ? null : t.url },
      ),
    })),
  });
  const noTitles = strip(false);
  if (sizeOf(noTitles) <= maxBytes) return noTitles;
  return strip(true);
}
