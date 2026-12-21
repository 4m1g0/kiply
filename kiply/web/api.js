// API client for the Kiply daemon (same origin only).
//
// Why a single funnel: every request carries the UI token, every failure becomes an ApiError with a
// stable `code`, and a 401 anywhere drops the stored token and sends the user back to the pairing
// screen, so no view has to remember to handle an expired session.


export const TOKEN_KEY = 'kiply.ui_token';
const MAX_MESSAGE = 300; // text that may originate in OpenProject is never shown longer than this

function store() {
  try {
    const s = globalThis.localStorage ?? null;
    return s;
  } catch {
    return null; // storage disabled: the app then always asks for pairing
  }
}

export function getToken() {
  try {
    return store()?.getItem(TOKEN_KEY) || null;
  } catch {
    return null;
  }
}

export function setToken(token) {
  try {
    store()?.setItem(TOKEN_KEY, token);
  } catch {
    /* ignored: the next request will fail with 401 and show the pairing screen */
  }
}

export function clearToken() {
  try {
    store()?.removeItem(TOKEN_KEY);
  } catch {
    /* ignored */
  }
}

export function truncate(text, max = MAX_MESSAGE) {
  const s = String(text ?? '');
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

export class ApiError extends Error {
  /** @param {string} message  @param {{status?: number, code?: string, details?: any}} [info] */
  constructor(message, { status = 0, code = 'error', details = null } = {}) {
    super(truncate(message));
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/** Only same-origin API paths are accepted: a path built from data must never reach another host. */
export function buildUrl(path, query) {
  if (typeof path !== 'string' || !/^\/api\/[A-Za-z0-9_\-./]*$/.test(path) || path.includes('..')) {
    throw new TypeError('api path must be a same-origin /api/ path');
  }
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null) continue;
    if (Array.isArray(value)) value.forEach((v) => params.append(key, String(v)));
    else params.append(key, String(value));
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

function signalUnauthorized() {
  clearToken();
  const w = globalThis.window ?? globalThis;
  try {
    if (globalThis.location) globalThis.location.hash = '#/pair';
    if (typeof w.dispatchEvent === 'function' && typeof globalThis.CustomEvent === 'function') {
      w.dispatchEvent(new globalThis.CustomEvent('kiply:unauthorized'));
    }
  } catch {
    /* navigation is best effort */
  }
}

function errorFrom(res, data) {
  const err = data && typeof data === 'object' ? data.error : null;
  if (err && typeof err === 'object') {
    return new ApiError(err.message || `Request failed (${res.status})`, {
      status: res.status,
      code: typeof err.code === 'string' ? err.code : `http_${res.status}`,
      details: err.details ?? null,
    });
  }
  return new ApiError(`Request failed (${res.status})`, { status: res.status, code: `http_${res.status}` });
}

/**
 * @param {string} method
 * @param {string} path   same-origin path starting with /api/
 * @param {{query?: object, body?: any, signal?: AbortSignal, auth?: boolean}} [opts]
 */
export async function api(method, path, { query, body, signal, auth = true } = {}) {
  const url = buildUrl(path, query);
  const verb = String(method || 'GET').toUpperCase();
  const headers = { Accept: 'application/json' };
  if (auth) {
    const token = getToken();
    if (!token) {
      signalUnauthorized();
      throw new ApiError('This browser is not paired with the daemon. Run: kiply open', {
        status: 401,
        code: 'no_token',
      });
    }
    headers.Authorization = `Bearer ${token}`;
  }
  const init = { method: verb, headers, cache: 'no-store', referrerPolicy: 'no-referrer', signal };
  if (verb !== 'GET' && verb !== 'HEAD') {
    headers['Content-Type'] = 'application/json'; // the daemon requires it on every non-GET
    init.body = JSON.stringify(body === undefined ? {} : body);
  }
  let res;
  try {
    res = await globalThis.fetch(url, init);
  } catch (exc) {
    if (exc && exc.name === 'AbortError') throw exc;
    throw new ApiError('Cannot reach the Kiply daemon. Is it running?', { status: 0, code: 'network' });
  }
  let data = null;
  let text = '';
  try {
    text = await res.text();
    data = text ? JSON.parse(text) : null;
  } catch {
    if (res.ok) throw new ApiError('The daemon returned an unreadable response', { status: res.status, code: 'bad_response' });
  }
  if (res.status === 401 && auth) {
    signalUnauthorized();
  }
  if (!res.ok) throw errorFrom(res, data);
  return data;
}

export const get = (path, query) => api('GET', path, { query });
export const post = (path, body) => api('POST', path, { body });
export const put = (path, body) => api('PUT', path, { body });
export const patch = (path, body) => api('PATCH', path, { body });
export const del = (path, body) => api('DELETE', path, { body });

/** Exchange the single-use nonce from `kiply open` for the UI token (no Authorization header). */
export async function pair(nonce) {
  const data = await api('POST', '/api/session', { body: { nonce }, auth: false });
  const token = data && (data.token ?? data.ui_token ?? data.session);
  if (typeof token !== 'string' || token.length < 16) {
    throw new ApiError('The daemon did not return a session token', { status: 502, code: 'bad_response' });
  }
  setToken(token);
  return true;
}

/**
 * An authenticated binary GET (a screenshot): a plain <img src> cannot carry the Bearer header.
 * @returns {Promise<Blob>}
 */
export async function getBlob(path, query) {
  const token = getToken();
  if (!token) {
    signalUnauthorized();
    throw new ApiError('Not paired', { status: 401, code: 'no_token' });
  }
  let res;
  try {
    res = await globalThis.fetch(buildUrl(path, query), {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
    });
  } catch {
    throw new ApiError('Cannot reach the Kiply daemon. Is it running?', { status: 0, code: 'network' });
  }
  if (res.status === 401) signalUnauthorized();
  if (!res.ok) {
    let data = null;
    try {
      data = await res.json();
    } catch {
      /* not JSON */
    }
    throw errorFrom(res, data);
  }
  return res.blob();
}

/**
 * Download an authenticated endpoint (a plain link cannot carry the Bearer header).
 * @returns {Promise<string>} the file name used
 */
export async function downloadFile(path, query, fallbackName = 'kiply-export') {
  const token = getToken();
  if (!token) {
    signalUnauthorized();
    throw new ApiError('Not paired', { status: 401, code: 'no_token' });
  }
  const res = await globalThis.fetch(buildUrl(path, query), {
    headers: { Authorization: `Bearer ${token}` },
    cache: 'no-store',
    referrerPolicy: 'no-referrer',
  });
  if (res.status === 401) signalUnauthorized();
  if (!res.ok) {
    let data = null;
    try {
      data = await res.json();
    } catch {
      /* not JSON */
    }
    throw errorFrom(res, data);
  }
  const disposition = res.headers.get('Content-Disposition') || '';
  const match = /filename="?([^";]*)"?/.exec(disposition);
  // the whole value must be a plain file name: anything with separators, markup or a leading dot falls back
  const name = match && /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/.test(match[1]) ? match[1] : fallbackName;
  const blob = await res.blob();
  const url = globalThis.URL.createObjectURL(blob);
  const a = globalThis.document.createElement('a');
  a.setAttribute('href', url);
  a.setAttribute('download', name);
  globalThis.document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => globalThis.URL.revokeObjectURL(url), 10_000);
  return name;
}
