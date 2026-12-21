// api.js against a stubbed fetch / localStorage: authentication, request shape, error mapping, 401 handling.
// No network is involved. Run: node --test tests/js/ui-api.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { installDom } from './ui-dom-stub.mjs';

const dom = installDom();

class MemoryStorage {
  constructor() { this.map = new Map(); }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) { this.map.set(k, String(v)); }
  removeItem(k) { this.map.delete(k); }
}

const saved = {};
function install() {
  for (const k of ['fetch', 'localStorage', 'location', 'window', 'URL']) saved[k] = globalThis[k];
  const storage = new MemoryStorage();
  const events = [];
  const win = new EventTarget();
  win.addEventListener('kiply:unauthorized', () => events.push('kiply:unauthorized'));
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'location', { value: { hash: '#/timeline' }, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'window', { value: win, configurable: true, writable: true });
  const calls = [];
  const queue = [];
  Object.defineProperty(globalThis, 'fetch', {
    configurable: true,
    writable: true,
    value: async (url, init) => {
      calls.push({ url, init });
      const next = queue.shift();
      if (!next) throw new Error('unexpected fetch');
      if (next instanceof Error) throw next;
      return next;
    },
  });
  return { storage, events, calls, reply: (status, body, headers = {}) => queue.push(response(status, body, headers)), fail: (e) => queue.push(e) };
}

function response(status, body, headers) {
  const text = body === undefined ? '' : typeof body === 'string' ? body : JSON.stringify(body);
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: (k) => headers[k] ?? null },
    text: async () => text,
    json: async () => JSON.parse(text),
    blob: async () => new Blob([text]),
  };
}

test.after(() => {
  dom.restore();
  for (const [k, v] of Object.entries(saved)) {
    if (v === undefined) delete globalThis[k];
    else Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
  }
});

const API = await import('../../kiply/web/api.js');
const { api, get, post, put, patch, del, ApiError, buildUrl, pair, downloadFile, TOKEN_KEY, truncate } = API;
const TOKEN = 'a'.repeat(64);

test('buildUrl accepts same-origin /api/ paths only', () => {
  assert.equal(buildUrl('/api/status'), '/api/status');
  assert.equal(buildUrl('/api/rules/12'), '/api/rules/12');
  assert.equal(buildUrl('/api/day', { date: '2026-12-03' }), '/api/day?date=2026-12-03');
  for (const bad of ['http://evil.example/api/x', '//evil.example/api/x', 'api/x', '/api/../etc/passwd', '/other', '/api/x?y=1', '/api/x#f', '/api/a b', '', null, undefined, 42, '/apix/y']) {
    assert.throws(() => buildUrl(bad), TypeError, JSON.stringify(bad));
  }
});

test('buildUrl serialises queries: arrays repeat, null and undefined are skipped, values are encoded', () => {
  assert.equal(buildUrl('/api/x', { a: 1, b: null, c: undefined, d: ['x', 'y'], e: 'a b&c=d' }), '/api/x?a=1&d=x&d=y&e=a+b%26c%3Dd');
  assert.equal(buildUrl('/api/x', {}), '/api/x');
  assert.equal(buildUrl('/api/x', { only: null }), '/api/x');
  assert.equal(buildUrl('/api/x', { f: false, z: 0 }), '/api/x?f=false&z=0');
});

test('a GET carries the bearer token and no body or content type', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  t.reply(200, { ok: true });
  const out = await get('/api/status', { q: 'x' });
  assert.deepEqual(out, { ok: true });
  const { url, init } = t.calls[0];
  assert.equal(url, '/api/status?q=x');
  assert.equal(init.method, 'GET');
  assert.equal(init.headers.Authorization, `Bearer ${TOKEN}`);
  assert.equal(init.headers.Accept, 'application/json');
  assert.equal('Content-Type' in init.headers, false);
  assert.equal(init.body, undefined);
  assert.equal(init.cache, 'no-store');
  assert.equal(init.referrerPolicy, 'no-referrer');
});

test('every non-GET sends JSON with a body, {} when none was given', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  for (const [fn, verb] of [[post, 'POST'], [put, 'PUT'], [patch, 'PATCH'], [del, 'DELETE']]) {
    t.reply(200, {});
    await fn('/api/x');
    const { init } = t.calls.at(-1);
    assert.equal(init.method, verb);
    assert.equal(init.headers['Content-Type'], 'application/json');
    assert.equal(init.body, '{}');
  }
  t.reply(200, {});
  await post('/api/x', { a: [1, 2], b: null });
  assert.equal(t.calls.at(-1).init.body, '{"a":[1,2],"b":null}');
  t.reply(200, {});
  await api('post', '/api/x', { body: { n: 1 } });
  assert.equal(t.calls.at(-1).init.method, 'POST', 'the verb is upper-cased');
});

test('without a token nothing is sent: pairing screen and event instead', async () => {
  const t = install();
  await assert.rejects(get('/api/status'), (e) => e instanceof ApiError && e.status === 401 && e.code === 'no_token');
  assert.equal(t.calls.length, 0, 'no request without a token');
  assert.equal(globalThis.location.hash, '#/pair');
  assert.deepEqual(t.events, ['kiply:unauthorized']);
});

test('a 401 clears the stored token and signals the shell', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  t.reply(401, { error: { code: 'unauthorized', message: 'bad token' } });
  await assert.rejects(get('/api/status'), (e) => e.status === 401 && e.code === 'unauthorized' && e.message === 'bad token');
  assert.equal(t.storage.getItem(TOKEN_KEY), null);
  assert.equal(globalThis.location.hash, '#/pair');
  assert.deepEqual(t.events, ['kiply:unauthorized']);
});

test('error bodies map to ApiError {status, code, details}', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  t.reply(409, { error: { code: 'plan_stale', message: 'The plan is out of date', details: { stale_reasons: ['x'] } } });
  await assert.rejects(post('/api/push/execute', {}), (e) => {
    assert.ok(e instanceof ApiError && e instanceof Error);
    assert.equal(e.name, 'ApiError');
    assert.equal(e.status, 409);
    assert.equal(e.code, 'plan_stale');
    assert.deepEqual(e.details, { stale_reasons: ['x'] });
    return true;
  });
  t.reply(500, 'Traceback (most recent call last): secret path /home/x');
  await assert.rejects(get('/api/x'), (e) => e.status === 500 && e.code === 'http_500' && e.message === 'Request failed (500)' && e.details === null);
  t.reply(400, { error: { message: 'no code given' } });
  await assert.rejects(get('/api/x'), (e) => e.code === 'http_400' && e.message === 'no code given');
  t.reply(404, { error: 'not an object' });
  await assert.rejects(get('/api/x'), (e) => e.code === 'http_404');
  t.reply(403, { error: { code: 'forbidden' } });
  await assert.rejects(get('/api/x'), (e) => e.code === 'forbidden' && e.message === 'Request failed (403)');
  assert.equal(t.storage.getItem(TOKEN_KEY), TOKEN, 'only a 401 drops the token');
});

test('messages from the daemon (possibly from OpenProject) are cut to 300 characters', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  t.reply(502, { error: { code: 'op_error', message: 'm'.repeat(1000) } });
  await assert.rejects(get('/api/x'), (e) => e.message.length === 300 && e.message.endsWith('…'));
  assert.equal(truncate('abc'), 'abc');
  assert.equal(truncate(null), '');
  assert.equal(truncate('x'.repeat(10), 5), 'xxxx…');
});

test('network failures and unreadable answers become typed errors; aborts pass through', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  t.fail(new TypeError('Failed to fetch'));
  await assert.rejects(get('/api/x'), (e) => e instanceof ApiError && e.code === 'network' && e.status === 0);
  const abort = Object.assign(new Error('aborted'), { name: 'AbortError' });
  t.fail(abort);
  await assert.rejects(get('/api/x'), (e) => e === abort);
  t.reply(200, '<html>not json</html>');
  await assert.rejects(get('/api/x'), (e) => e.code === 'bad_response' && e.status === 200);
  t.reply(204, undefined);
  assert.equal(await del('/api/x'), null, 'an empty body is null');
});

test('auth:false sends no Authorization header and a 401 does not wipe a token', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  t.reply(401, { error: { code: 'bad_nonce', message: 'expired' } });
  await assert.rejects(api('POST', '/api/session', { body: { nonce: 'n' }, auth: false }), (e) => e.code === 'bad_nonce');
  assert.equal('Authorization' in t.calls[0].init.headers, false);
  assert.equal(t.storage.getItem(TOKEN_KEY), TOKEN);
  assert.deepEqual(t.events, []);
});

test('pair stores the session token the daemon returns', async () => {
  for (const field of ['token', 'ui_token', 'session']) {
    const t = install();
    t.reply(200, { [field]: TOKEN, ok: true });
    assert.equal(await pair('nonce-123'), true);
    assert.equal(t.storage.getItem(TOKEN_KEY), TOKEN);
    const { url, init } = t.calls[0];
    assert.equal(url, '/api/session');
    assert.equal(init.method, 'POST');
    assert.equal(init.body, '{"nonce":"nonce-123"}');
    assert.equal('Authorization' in init.headers, false, 'pairing happens before there is a token');
  }
});

test('pair refuses an answer without a usable token and stores nothing', async () => {
  for (const body of [{}, { token: 'short' }, { token: 12345678901234567890 }, { ok: true }, null]) {
    const t = install();
    t.reply(200, body === null ? 'null' : body);
    await assert.rejects(pair('n'), (e) => e instanceof ApiError && e.code === 'bad_response');
    assert.equal(t.storage.getItem(TOKEN_KEY), null);
  }
  const t = install();
  t.reply(400, { error: { code: 'bad_nonce', message: 'That link was already used' } });
  await assert.rejects(pair('n'), (e) => e.code === 'bad_nonce');
  assert.equal(t.storage.getItem(TOKEN_KEY), null);
});

test('storage that throws is tolerated (the app just asks for pairing)', async () => {
  const t = install();
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    writable: true,
    value: { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); }, removeItem() { throw new Error('denied'); } },
  });
  assert.equal(API.getToken(), null);
  API.setToken('x');
  API.clearToken();
  await assert.rejects(get('/api/x'), (e) => e.code === 'no_token');
  assert.equal(t.calls.length, 0);
});

test('downloadFile sends the bearer token, names the file safely and revokes the object URL later', async () => {
  const t = install();
  t.storage.setItem(TOKEN_KEY, TOKEN);
  const timers = [];
  const realTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms) => { timers.push(ms); return 0; };
  const urls = { created: 0, revoked: 0 };
  const realCreate = URL.createObjectURL;
  const realRevoke = URL.revokeObjectURL;
  URL.createObjectURL = () => { urls.created += 1; return 'blob:fake'; };
  URL.revokeObjectURL = () => { urls.revoked += 1; };
  try {
    t.reply(200, 'a,b\n1,2\n', { 'Content-Disposition': 'attachment; filename="kiply-2026-12-03.csv"' });
    assert.equal(await downloadFile('/api/export', { from: '2026-12-01' }, 'fallback.csv'), 'kiply-2026-12-03.csv');
    assert.equal(t.calls[0].url, '/api/export?from=2026-12-01');
    assert.equal(t.calls[0].init.headers.Authorization, `Bearer ${TOKEN}`);
    const a = dom.body.all().at(-1);
    assert.equal(a, undefined, 'the temporary link is removed again');
    assert.equal(urls.created, 1);
    assert.deepEqual(timers, [10000], 'revocation is deferred, not immediate');

    t.reply(200, 'x', { 'Content-Disposition': 'attachment; filename="../../etc/passwd"' });
    assert.equal(await downloadFile('/api/export', undefined, 'fallback.csv'), 'fallback.csv', 'path separators never reach the file name');
    t.reply(200, 'x', { 'Content-Disposition': 'attachment; filename=".hidden"' });
    assert.equal(await downloadFile('/api/export', undefined, 'fallback.csv'), 'fallback.csv', 'no leading dot');
    t.reply(200, 'x', { 'Content-Disposition': 'attachment; filename="<script>.csv"' });
    assert.equal(await downloadFile('/api/export', undefined, 'fallback.csv'), 'fallback.csv');
    t.reply(200, 'x');
    assert.equal(await downloadFile('/api/export', undefined, 'fallback.csv'), 'fallback.csv');

    t.reply(409, { error: { code: 'nothing', message: 'Nothing to export' } });
    await assert.rejects(downloadFile('/api/export'), (e) => e.code === 'nothing');
    t.reply(401, { error: { code: 'unauthorized', message: 'no' } });
    await assert.rejects(downloadFile('/api/export'), (e) => e.status === 401);
    assert.equal(t.storage.getItem(TOKEN_KEY), null);
    await assert.rejects(downloadFile('/api/export'), (e) => e.code === 'no_token');
  } finally {
    globalThis.setTimeout = realTimeout;
    URL.createObjectURL = realCreate;
    URL.revokeObjectURL = realRevoke;
  }
});
