// Shared constants, settings helpers and the pairing-file logic (used by the service worker and
// the options page). This module must stay free of side effects: it is imported at the top
// level of the service worker and must not touch chrome.* when merely imported (so Node can
// load it too); everything that needs chrome.* does so inside a function body.

export const DEFAULT_SETTINGS = Object.freeze({
  url: 'http://127.0.0.1:8731',
  token: '',
  label: '',
  sendQueryStrings: false,
  trackIncognito: false,
});

export const SETTINGS_KEY = 'settings'; // chrome.storage.local (the manual override)
export const INSTANCE_KEY = 'instance'; // chrome.storage.local (random UUID, created once)
// chrome.storage.session (retry queue). Memory only, never on disk: it survives a suspension of the service worker but not a browser
// restart, and only trusted contexts (this worker, the options page) can read it or hear about its changes: Chrome keeps the session
// area's default access level, TRUSTED_CONTEXTS, so a content script in an Outlook, Gmail or Teams page never receives a copy of the
// queued titles, URLs, subjects and meeting names. Nothing may call chrome.storage.session.setAccessLevel.
export const QUEUE_KEY = 'queue';
export const STATUS_KEY = 'status'; // chrome.storage.session (volatile diagnostics)
export const RUNTIME_KEY = 'runtime'; // chrome.storage.session (dirty flag, last signature, backoff)
export const MAIL_KEY = 'mailByTab'; // chrome.storage.session ({tabId: {subject, to, href}}: the mail message each tab reported)
// The two switches below are the only keys the content scripts read. They live in chrome.storage.local, where nothing else changes but
// the settings, the instance id and Outlook's text-free outline, and the content scripts listen to chrome.storage.local.onChanged
// only (never to chrome.storage.onChanged, which would also carry the changes of every other area).
export const MAIL_DETAILS_KEY = 'mailDetails'; // chrome.storage.local: true only while the daemon's last answer said it wants them
export const CALL_KEY = 'callByTab'; // chrome.storage.session ({tabId: {name, origin, ts}}: the Teams call each tab reported)
export const TEAMS_CALL_KEY = 'teamsCall'; // chrome.storage.local: true only while the daemon's last answer said it wants the call state

export const HEARTBEAT_ALARM = 'kiply-heartbeat';
// chrome.alarms: the minimum period is 30 seconds in Chrome >= 120 (packed extensions;
// unpacked ones may go lower but we never rely on that).
export const HEARTBEAT_PERIOD_MINUTES = 0.5;
export const DEBOUNCE_MS = 1000; // at most one event-driven sample per second
export const FETCH_TIMEOUT_MS = 8000;
export const RETRY_BACKOFF_MS = [2000, 4000, 8000, 15000]; // then 15 s until the daemon is back

export const QUEUE_MAX_ITEMS = 300;
export const QUEUE_MAX_BYTES = 3 * 1024 * 1024; // the chrome.storage.session quota is 10 MB (Chrome >= 112)
export const MAX_BODY_BYTES = 900 * 1024; // the contract limit is 1 MiB
// The daemon answers 400 bad_payload for the WHOLE sample when one browser window has more than 100 tabs or
// the sample has more than 300 windows (docs/CONTRACT-ingest.md; kiply/api.py MAX_TABS / MAX_WINDOWS), and
// a 400 is never retried, so the collector itself has to stay inside both bounds.
export const MAX_TABS_PER_WINDOW = 100;
export const MAX_WINDOWS = 300;
// The daemon rejects `ts < server_now - 600` with 400 bad_ts, so a queued sample older than
// that can never be accepted: drop it locally instead of spending a request on it. 570 leaves
// a 30 s margin for the request itself and for a few seconds of clock difference.
export const MAX_SAMPLE_AGE_S = 570;

export const MAX_TITLE_CHARS = 300;
export const MAX_URL_CHARS = 2048;
export const MAX_LABEL_CHARS = 64;

export const WINDOW_TYPES = ['normal', 'popup', 'app', 'devtools'];

// The daemon writes {url, token} next to manifest.json (docs/CONTRACT-ingest.md).
export const PAIRING_FILE = 'pairing.json';
const PAIRING_MAX_CHARS = 4096; // the real file is ~100 bytes; anything bigger is not ours
const TOKEN_RE = /^[0-9a-f]{64}$/i;

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost']);

/**
 * Loopback pinning (docs/CONTRACT-ingest.md): the only URLs the collector will ever talk to are
 * exactly `http://127.0.0.1[:port]` and `http://localhost[:port]`. A pasted or phished remote URL
 * would otherwise receive the title of every tab. Anything else (https, other hosts including
 * 127.0.0.2, credentials, a path, a query, a fragment) is refused, not "cleaned up".
 *
 * Returns the origin without trailing slash, or null.
 */
export function normalizeBaseUrl(raw) {
  if (typeof raw !== 'string') return null;
  const text = raw.trim();
  if (!text) return null;
  let u;
  try {
    u = new URL(text);
  } catch {
    return null;
  }
  if (u.protocol !== 'http:') return null;
  if (!LOOPBACK_HOSTS.has(u.hostname)) return null;
  if (u.username || u.password) return null;
  if (u.pathname !== '/' || u.search !== '' || u.hash !== '') return null;
  return u.origin;
}

export function sanitizeSettings(raw) {
  const s = { ...DEFAULT_SETTINGS, ...(raw && typeof raw === 'object' ? raw : {}) };
  return {
    url: typeof s.url === 'string' ? s.url : DEFAULT_SETTINGS.url,
    token: typeof s.token === 'string' ? s.token.trim() : '',
    label: typeof s.label === 'string' ? s.label.trim().slice(0, MAX_LABEL_CHARS) : '',
    sendQueryStrings: s.sendQueryStrings === true,
    trackIncognito: s.trackIncognito === true,
  };
}

export async function loadSettings() {
  const got = await chrome.storage.local.get(SETTINGS_KEY);
  return sanitizeSettings(got[SETTINGS_KEY]);
}

export async function saveSettings(settings) {
  await chrome.storage.local.set({ [SETTINGS_KEY]: sanitizeSettings(settings) });
}

// ---------------------------------------------------------------------------------------------
// Pairing file
// ---------------------------------------------------------------------------------------------

/**
 * Parse and validate the content of pairing.json. Returns {state: 'ok', url, token} or
 * {state: 'invalid', error}. The file is machine-written, so the check is strict: the URL must
 * pass the same loopback pinning as a manual URL and the token must be exactly 64 hex characters.
 * Error texts never contain the token.
 */
export function parsePairing(text) {
  if (typeof text !== 'string' || text.length === 0 || text.length > PAIRING_MAX_CHARS) {
    return { state: 'invalid', error: 'the file is empty or too large' };
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    return { state: 'invalid', error: 'the file is not valid JSON' };
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    return { state: 'invalid', error: 'the file is not a JSON object' };
  }
  const url = normalizeBaseUrl(data.url);
  if (!url) return { state: 'invalid', error: 'url is not exactly http://127.0.0.1[:port] or http://localhost[:port]' };
  const token = typeof data.token === 'string' ? data.token.trim() : '';
  if (!TOKEN_RE.test(token)) return { state: 'invalid', error: 'token is not 64 hex characters' };
  return { state: 'ok', url, token };
}

/**
 * Read pairing.json from the extension's own directory, bypassing every cache so a rewritten file
 * (daemon restart, token rotation) is seen at once. Returns {state: 'absent'} when there is no
 * file (Chrome rejects the fetch of a missing extension resource), else the parsePairing result.
 * `fetchImpl` and `getUrl` are injectable for tests.
 */
export async function readPairingFile(
  fetchImpl = (...args) => fetch(...args),
  getUrl = (path) => chrome.runtime.getURL(path),
) {
  let text;
  try {
    const res = await fetchImpl(getUrl(PAIRING_FILE), { cache: 'no-store' });
    if (!res.ok) return { state: 'absent' };
    text = await res.text();
  } catch {
    return { state: 'absent' };
  }
  return parsePairing(text);
}

/**
 * Decide which configuration is active.
 *
 *   manual   the user saved a token in the options page: that is an explicit override and wins
 *   pairing  otherwise the pairing file written by the daemon, when valid
 *   none     neither (nothing is sent)
 *
 * The manual URL is only meaningful together with a manual token, so a custom URL without a token
 * does not hide the pairing file. Returns {source, ok, url, token, reason?, error?} where reason is
 * 'bad-url' (manual URL fails loopback pinning), 'pairing-invalid' or 'unconfigured'.
 */
export function resolveConfig(settings, pairing) {
  if (settings.token) {
    const url = normalizeBaseUrl(settings.url);
    if (!url) return { source: 'manual', ok: false, url: null, token: settings.token, reason: 'bad-url' };
    return { source: 'manual', ok: true, url, token: settings.token };
  }
  if (pairing && pairing.state === 'ok') return { source: 'pairing', ok: true, url: pairing.url, token: pairing.token };
  if (pairing && pairing.state === 'invalid') {
    return { source: 'none', ok: false, url: null, token: '', reason: 'pairing-invalid', error: pairing.error };
  }
  return { source: 'none', ok: false, url: null, token: '', reason: 'unconfigured' };
}

/** Load the settings and, unless a manual token overrides it, the pairing file. */
export async function loadActiveConfig(deps = {}) {
  const settings = deps.settings || (await loadSettings());
  const pairing = settings.token ? { state: 'skipped' } : await readPairingFile(deps.fetchImpl, deps.getUrl);
  return { settings, pairing, config: resolveConfig(settings, pairing) };
}
