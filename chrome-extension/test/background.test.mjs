// Tests of the service worker logic (background.js) in Node with a fake `chrome` and a fake `fetch`:
// delivery semantics, pairing, loopback pinning, persistence. No browser needed.
//   node --test chrome-extension/test/*.test.mjs
//
// Timers are faked and never fire by themselves, so nothing is left running when the tests end.
import test, { beforeEach } from 'node:test';
import assert from 'node:assert/strict';

const TOKEN = 'ab'.repeat(32);
const TOKEN2 = 'cd'.repeat(32);
const BASE = 'http://127.0.0.1:8731';

// ---- fake platform -------------------------------------------------------------------------

const env = {
  local: {},
  session: {},
  badge: { text: '', title: '' },
  pairingText: null, // content of pairing.json, or null when the file does not exist
  posts: [], // {url, token, body}
  respond: () => ({ status: 200, body: { ok: true, server_ts: 1, paused_until: null } }),
  listeners: {},
  timers: new Map(),
  nextTimer: 1,
  windows: [],
  opened: 0,
  injected: [],
  queried: [],
};

const clone = (v) => (v === undefined ? undefined : structuredClone(v));

function area(store, name) {
  return {
    async get(keys) {
      const list = keys == null ? Object.keys(store) : typeof keys === 'string' ? [keys] : Array.isArray(keys) ? keys : Object.keys(keys);
      const out = {};
      for (const k of list) if (k in store) out[k] = clone(store[k]);
      return out;
    },
    async set(obj) {
      const changes = {};
      for (const [k, v] of Object.entries(obj)) {
        changes[k] = { oldValue: clone(store[k]), newValue: clone(v) };
        store[k] = clone(v);
      }
      for (const fn of env.listeners.storageChanged || []) fn(changes, name);
    },
    async remove(keys) {
      for (const k of [].concat(keys)) delete store[k];
    },
  };
}

const ev = (name) => ({ addListener: (fn) => (env.listeners[name] ||= []).push(fn) });

globalThis.chrome = {
  storage: { local: area(env.local, 'local'), session: area(env.session, 'session'), onChanged: ev('storageChanged') },
  runtime: {
    id: 'test-ext',
    getURL: (p) => `chrome-extension://test/${p}`,
    onMessage: ev('message'),
    openOptionsPage: async () => { env.opened++; },
    onInstalled: ev('installed'),
    getManifest: () => ({ content_scripts: [{ matches: ['https://outlook.cloud.microsoft/*'], js: ['content/outlook.js'] }, { matches: ['https://teams.cloud.microsoft/*'], js: ['content/teams.js'] }] }),
    onStartup: ev('startup'),
  },
  alarms: { get: async () => null, create: async () => {}, onAlarm: ev('alarm') },
  scripting: { executeScript: async (opts) => { env.injected.push(opts); } },
  action: {
    setBadgeText: async ({ text }) => { env.badge.text = text; },
    setBadgeBackgroundColor: async ({ color }) => { env.badge.color = color; },
    setTitle: async ({ title }) => { env.badge.title = title; },
    onClicked: ev('clicked'),
  },
  tabs: {
    ...Object.fromEntries(['onActivated', 'onCreated', 'onRemoved', 'onMoved', 'onAttached', 'onDetached', 'onReplaced', 'onUpdated'].map((n) => [n, ev(n)])),
    query: async ({ url }) => {
      env.queried.push(url);
      const all = env.windows.flatMap((w) => w.tabs.map((t) => ({ ...t, incognito: w.incognito })));
      return all.filter((t) => url.some((pattern) => t.url.startsWith(pattern.replace('*', ''))));
    },
  },
  windows: {
    getAll: async () => clone(env.windows),
    getLastFocused: async () => ({ id: 1 }),
    ...Object.fromEntries(['onCreated', 'onRemoved', 'onFocusChanged', 'onBoundsChanged'].map((n) => [n, ev(n)])),
  },
};

globalThis.setTimeout = (fn, ms) => {
  const id = env.nextTimer++;
  env.timers.set(id, { fn, ms });
  return id;
};
globalThis.clearTimeout = (id) => { env.timers.delete(id); };

globalThis.fetch = async (url, init = {}) => {
  if (url === 'chrome-extension://test/pairing.json') {
    if (env.pairingText === null) throw new TypeError('Failed to fetch');
    return { ok: true, status: 200, text: async () => env.pairingText };
  }
  // A mutant (or a bug) that never shrinks the queue would loop here forever and starve the event
  // loop: fail the request instead so the loop ends and an assertion reports the problem.
  if (env.posts.length > 200) throw new Error('runaway sending loop');
  const result = env.respond({ url, init, n: env.posts.length });
  env.posts.push({ url, token: init.headers && init.headers['X-Kiply-Token'], contentType: init.headers && init.headers['Content-Type'], redirect: init.redirect, credentials: init.credentials, body: JSON.parse(init.body) });
  if (result === 'network-error') throw new TypeError('Failed to fetch');
  return { ok: result.status >= 200 && result.status < 300, status: result.status, text: async () => JSON.stringify(result.body ?? {}) };
};

const { __testing } = await import('../background.js');
const { QUEUE_KEY, SETTINGS_KEY, STATUS_KEY, RUNTIME_KEY, MAIL_KEY, MAIL_DETAILS_KEY, CALL_KEY, TEAMS_CALL_KEY } = await import('../lib/config.js');

const tab = (o = {}) => ({ id: 3, index: 0, active: true, pinned: false, audible: false, url: 'https://example.com/a?secret=1', title: 'Title', ...o });
const win = (o = {}) => ({ id: 1, type: 'normal', focused: true, incognito: false, state: 'normal', tabs: [tab()], ...o });
const pairing = (o = {}) => JSON.stringify({ url: BASE, token: TOKEN, ...o });
const sample = (ts, extra = {}) => ({ v: 1, ts, reason: 'tab', browser: 'chrome', instance: 'i', label: null, focused_window_id: 1, windows: [{ id: 1, type: 'normal', focused: true, incognito: false, state: 'normal', tabs: [tab({ url: `https://example.com/${ts}`, title: null })] }], ...extra });
const nowS = () => Date.now() / 1000;
const status = () => env.session[STATUS_KEY] || {};
const queue = () => env.session[QUEUE_KEY] || [];

beforeEach(() => {
  for (const k of Object.keys(env.local)) delete env.local[k];
  for (const k of Object.keys(env.session)) delete env.session[k];
  env.pairingText = null;
  env.posts.length = 0;
  env.timers.clear();
  env.windows = [win()];
  env.opened = 0;
  env.injected.length = 0;
  env.queried.length = 0;
  env.badge = { text: '', title: '' };
  env.respond = () => ({ status: 200, body: { ok: true, server_ts: 1, paused_until: null } });
});

const manual = (o = {}) => { env.local[SETTINGS_KEY] = { url: BASE, token: TOKEN, label: '', sendQueryStrings: false, trackIncognito: false, ...o }; };

// ---- configuration ------------------------------------------------------------------------

test('nothing is read from the browser, queued or sent while unconfigured', async () => {
  await __testing.cycle('heartbeat');
  assert.equal(env.posts.length, 0);
  assert.equal(queue().length, 0);
  assert.equal(status().state, 'unconfigured');
  assert.equal(env.badge.text, '!');
});

test('pairing file: used without any manual setting, token header + json content type, no redirects, no cookies', async () => {
  env.pairingText = pairing();
  await __testing.cycle('startup');
  assert.equal(env.posts.length, 1);
  const p = env.posts[0];
  assert.equal(p.url, `${BASE}/api/ingest/browser`);
  assert.equal(p.token, TOKEN);
  assert.equal(p.contentType, 'application/json');
  assert.equal(p.redirect, 'error');
  assert.equal(p.credentials, 'omit');
  assert.equal(p.body.windows[0].tabs[0].url, 'https://example.com/a', 'query stripped');
  assert.equal(status().state, 'ok');
  assert.equal(status().source, 'pairing');
  assert.equal(env.badge.text, '');
  assert.equal(queue().length, 0);
});

test('pairing file is read again for every send: a rewritten file is used at once', async () => {
  env.pairingText = pairing();
  await __testing.cycle('heartbeat');
  env.pairingText = pairing({ token: TOKEN2, url: 'http://localhost:9000' });
  await __testing.cycle('heartbeat');
  assert.deepEqual(env.posts.map((p) => [p.url, p.token]), [[`${BASE}/api/ingest/browser`, TOKEN], ['http://localhost:9000/api/ingest/browser', TOKEN2]]);
});

test('manual token overrides the pairing file and the pairing file is not even read', async () => {
  env.pairingText = pairing({ token: TOKEN2 });
  manual({ url: 'http://localhost:9999' });
  await __testing.cycle('heartbeat');
  assert.equal(env.posts[0].url, 'http://localhost:9999/api/ingest/browser');
  assert.equal(env.posts[0].token, TOKEN);
  assert.equal(status().source, 'manual');
});

test('loopback pinning: a non-loopback manual URL sends nothing and queues nothing', async () => {
  for (const url of ['http://127.0.0.2:8731', 'http://example.com', 'https://127.0.0.1:8731', 'http://127.0.0.1:8731/x']) {
    manual({ url });
    await __testing.cycle('heartbeat');
  }
  assert.equal(env.posts.length, 0);
  assert.equal(queue().length, 0);
  assert.equal(status().state, 'bad-url');
  assert.equal(env.badge.text, '!');
});

test('loopback pinning: an invalid pairing file sends nothing; the error never contains the token', async () => {
  for (const text of [pairing({ url: 'http://127.0.0.2:8731' }), pairing({ url: 'http://evil.example' }), pairing({ token: 'short' }), '{bad', '[]']) {
    env.pairingText = text;
    await __testing.cycle('heartbeat');
    assert.equal(status().state, 'pairing-invalid', text);
    assert.ok(!JSON.stringify(status()).includes(TOKEN));
  }
  assert.equal(env.posts.length, 0);
  assert.equal(queue().length, 0);
});

test('first install opens the options page only when there is no usable configuration', async () => {
  const onInstalled = env.listeners.installed[0];
  await onInstalled({ reason: 'install' });
  assert.equal(env.opened, 1);
  env.pairingText = pairing();
  await onInstalled({ reason: 'install' });
  assert.equal(env.opened, 1, 'a pairing file makes the options page unnecessary');
  await onInstalled({ reason: 'update' });
  assert.equal(env.opened, 1);
});

// ---- delivery semantics (docs/CONTRACT-ingest.md) ------------------------------------------

test('401 is retried: the sample stays queued and is delivered once the token is right', async () => {
  manual();
  env.respond = () => ({ status: 401, body: { error: { code: 'unauthorized' } } });
  await __testing.cycle('tab');
  assert.equal(queue().length, 1, '401 must not drop the sample');
  assert.equal(status().state, 'auth');
  assert.equal(env.badge.text, '!');
  assert.ok(env.session[RUNTIME_KEY].retryAfter > Date.now(), 'back-off, not a retry storm');
  const ts = queue()[0].ts;
  env.respond = () => ({ status: 200, body: { ok: true } });
  await __testing.drain(true);
  assert.equal(queue().length, 0);
  assert.equal(env.posts.at(-1).body.ts, ts, 'the very same sample is delivered');
  assert.equal(status().state, 'ok');
});

test('401 with a pairing file: re-read it right away and resend with the new token (one 401 only)', async () => {
  env.pairingText = pairing();
  env.respond = ({ init }) => {
    if (init.headers['X-Kiply-Token'] === TOKEN) {
      env.pairingText = pairing({ token: TOKEN2 }); // the daemon rotated the token and rewrote the file
      return { status: 401, body: {} };
    }
    return { status: 200, body: { ok: true } };
  };
  await __testing.cycle('tab');
  assert.deepEqual(env.posts.map((p) => p.token), [TOKEN, TOKEN2]);
  assert.equal(queue().length, 0);
  assert.equal(status().state, 'ok');
  assert.equal(env.session[RUNTIME_KEY].failures, 0);
});

test('401 with an unchanged pairing file: kept, back-off, and picked up on the next attempt', async () => {
  env.pairingText = pairing();
  env.respond = () => ({ status: 401, body: {} });
  await __testing.cycle('tab');
  assert.equal(env.posts.length, 1, 'the file was re-read, found unchanged, so no second request');
  assert.equal(queue().length, 1);
  assert.equal(status().state, 'auth');
  env.pairingText = pairing({ token: TOKEN2 });
  env.respond = ({ init }) => (init.headers['X-Kiply-Token'] === TOKEN2 ? { status: 200, body: {} } : { status: 401, body: {} });
  await __testing.drain(true);
  assert.equal(env.posts.at(-1).token, TOKEN2);
  assert.equal(queue().length, 0);
  assert.equal(status().state, 'ok');
});

test('401 with a manual token is not "fixed" by the pairing file (explicit override wins)', async () => {
  env.pairingText = pairing({ token: TOKEN2 });
  manual();
  env.respond = () => ({ status: 401, body: {} });
  await __testing.cycle('tab');
  assert.equal(env.posts.length, 1);
  assert.equal(queue().length, 1);
  assert.equal(status().state, 'auth');
  assert.equal(status().source, 'manual');
});

for (const code of [408, 429, 500, 502, 503, 504, 'network-error']) {
  test(`${code} is retried: the sample stays queued, state queued, red badge`, async () => {
    manual();
    env.respond = () => (code === 'network-error' ? 'network-error' : { status: code, body: {} });
    await __testing.cycle('tab');
    assert.equal(queue().length, 1);
    assert.equal(status().state, 'queued');
    assert.equal(env.badge.text, '!');
    assert.equal(env.badge.color, '#c62828');
    assert.equal(env.timers.size > 0, true, 'a retry timer is scheduled');
    env.respond = () => ({ status: 200, body: {} });
    await __testing.drain(true);
    assert.equal(queue().length, 0);
    assert.equal(status().state, 'ok');
  });
}

for (const code of [400, 403, 404, 410, 413, 415, 422]) {
  test(`${code} drops the sample and is never retried`, async () => {
    manual();
    env.respond = () => ({ status: code, body: {} });
    await __testing.cycle('tab');
    assert.equal(queue().length, 0, 'dropped');
    assert.equal(env.posts.length, 1);
    await __testing.drain(true);
    assert.equal(env.posts.length, 1, 'nothing left to retry');
    assert.equal(status().state, 'rejected');
    assert.equal(env.badge.text, '!');
    assert.equal(status().lastHttp, code);
  });
}

// The daemon answers 400 bad_payload for the WHOLE sample when one window has more than 100 tabs (or there
// are more than 300 windows), and a 400 is never retried: the collector must stay inside those bounds.
const daemonBounds = ({ init }) => {
  const b = JSON.parse(init.body);
  const bad = b.windows.length > 300 || b.windows.some((w) => w.tabs.length > 100);
  return bad ? { status: 400, body: { ok: false, error: { code: 'bad_payload' } } } : { status: 200, body: { ok: true, server_ts: 1, paused_until: null } };
};
const manyTabs = (n, active) => Array.from({ length: n }, (_, i) => tab({ id: 1000 + i, index: i, active: i === active, url: `https://example.com/${i}` }));

test('a window with more than 100 tabs is delivered (clamped), not rejected by the daemon', async () => {
  manual();
  env.respond = daemonBounds;
  env.windows = [win({ tabs: manyTabs(150, 120) }), win({ id: 2, focused: false, tabs: manyTabs(5, 0) })];
  await __testing.cycle('tab');
  assert.equal(env.posts.length, 1);
  assert.equal(status().state, 'ok', JSON.stringify(status()));
  assert.equal(queue().length, 0);
  const sent = env.posts[0].body;
  assert.equal(sent.windows[0].tabs.length, 100);
  assert.ok(sent.windows[0].tabs.some((t) => t.active && t.index === 120), 'the active tab is in the sample');
  assert.equal(sent.windows[1].tabs.length, 5, 'the other window is untouched and is not lost with the big one');
  assert.equal(env.badge.text, '');
});

test('more than 300 windows are delivered (clamped), the focused one included', async () => {
  manual();
  env.respond = daemonBounds;
  env.windows = Array.from({ length: 320 }, (_, i) => win({ id: i + 1, focused: i === 319, tabs: [tab({ id: i + 1, index: 0 })] }));
  env.windows.reverse(); // chrome.windows.getAll promises no order
  await __testing.cycle('tab');
  assert.equal(status().state, 'ok', JSON.stringify(status()));
  assert.equal(env.posts[0].body.windows.length, 300);
  assert.equal(env.posts[0].body.focused_window_id, 320);
});

test('success state is written right after the delivery, not at the end of the loop', async () => {
  manual();
  env.session[QUEUE_KEY] = [sample(nowS() - 5), sample(nowS() - 4), sample(nowS() - 3)];
  const states = [];
  env.listeners.storageChanged.push((changes, area) => {
    if (area === 'session' && changes[STATUS_KEY]) states.push([changes[STATUS_KEY].newValue.state, changes[STATUS_KEY].newValue.queueLength]);
  });
  await __testing.drain(true);
  assert.deepEqual(states, [['ok', 2], ['ok', 1], ['ok', 0]]);
  env.listeners.storageChanged.pop();
});

test('queue is oldest first, keeps original timestamps, stops at the first retryable failure', async () => {
  manual();
  const t = nowS();
  env.session[QUEUE_KEY] = [sample(t - 30), sample(t - 20), sample(t - 10)];
  env.respond = ({ n }) => (n < 1 ? { status: 200, body: {} } : { status: 503, body: {} });
  await __testing.drain(true);
  assert.deepEqual(env.posts.map((p) => p.body.ts), [t - 30, t - 20], 'stopped after the first failure');
  assert.deepEqual(queue().map((s) => s.ts), [t - 20, t - 10]);
  env.respond = () => ({ status: 200, body: {} });
  await __testing.drain(true);
  assert.deepEqual(env.posts.map((p) => p.body.ts), [t - 30, t - 20, t - 20, t - 10]);
  assert.equal(queue().length, 0);
});

test('samples older than the daemon accepts (10 min) are dropped locally, not sent', async () => {
  manual();
  const t = nowS();
  env.session[QUEUE_KEY] = [sample(t - 900), sample(t - 601), sample(t - 100)];
  await __testing.drain(true);
  assert.deepEqual(env.posts.map((p) => p.body.ts), [t - 100]);
  assert.equal(env.session[RUNTIME_KEY].droppedStale, 2);
  assert.equal(status().state, 'ok', 'no 400 bad_ts round trip, so no "rejected" state');
  // and a fresh cycle also prunes the stored queue
  env.session[QUEUE_KEY] = [sample(t - 800)];
  env.respond = () => ({ status: 503, body: {} });
  await __testing.cycle('tab');
  assert.equal(queue().length, 1, 'only the fresh sample is left in the queue');
  assert.ok(queue()[0].ts > t - 5);
});

test('the queue is kept in chrome.storage.session while the daemon is down and survives a worker restart (it is not a worker variable)', async () => {
  manual();
  env.respond = () => 'network-error';
  await __testing.cycle('tab');
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/two' })] })];
  await __testing.cycle('tab');
  assert.equal(env.session[QUEUE_KEY].length, 2);
  assert.equal(status().queueLength, 2);
  // "worker restart": the in-memory state is gone, the next drain starts from storage alone
  env.timers.clear();
  env.respond = () => ({ status: 200, body: {} });
  await __testing.drain(true);
  assert.deepEqual(env.posts.slice(-2).map((p) => p.body.windows[0].tabs[0].url), ['https://example.com/a', 'https://example.com/two']);
  assert.equal(queue().length, 0);
});

// The queue holds the titles and URLs of every tab, mail subjects and recipients and meeting names. chrome.storage.local is on disk and
// every write to it is copied into the storage events of the content scripts (Outlook, Gmail and Teams pages): the queue must never be
// there. chrome.storage.session is memory only and closed to content scripts.
function recordWrites() {
  const writes = [];
  const fn = (changes, area) => writes.push([area, Object.keys(changes), JSON.stringify(changes)]);
  env.listeners.storageChanged.push(fn);
  return { writes, stop: () => env.listeners.storageChanged.splice(env.listeners.storageChanged.indexOf(fn), 1) };
}

test('the retry queue never goes to chrome.storage.local: nothing about a sample is written where content scripts and the disk see it', async () => {
  manual();
  env.local.mailDetails = true;
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/private-page', title: 'Private title' })] })];
  const rec = recordWrites();
  env.respond = () => 'network-error';
  await __testing.cycle('tab');
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/second-page', title: 'Second title' })] })];
  await __testing.cycle('tab');
  env.respond = () => ({ status: 200, body: { ok: true, mail_details: true } });
  await __testing.drain(true);
  rec.stop();
  assert.equal(queue().length, 0, 'delivered');
  assert.ok(rec.writes.some(([area, keys]) => area === 'session' && keys.includes(QUEUE_KEY)), 'the queue was kept while the daemon was down');
  const local = rec.writes.filter(([area]) => area === 'local');
  assert.deepEqual(local.filter(([, keys]) => keys.includes(QUEUE_KEY)), []);
  for (const [, , text] of local) {
    assert.ok(!text.includes('private-page') && !text.includes('Private title') && !text.includes('second-page'), text);
  }
  assert.ok(!(QUEUE_KEY in env.local));
});

test('a sample the daemon takes at once is never written to storage; one that has to wait is', async () => {
  manual();
  const rec = recordWrites();
  await __testing.cycle('tab');
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/b' })] })];
  await __testing.cycle('tab');
  await __testing.cycle('heartbeat');
  assert.equal(env.posts.length, 3);
  assert.deepEqual(rec.writes.filter(([, keys]) => keys.includes(QUEUE_KEY)), [], 'no queue write while the daemon answers');
  assert.equal(status().queueLength, 0);
  env.respond = () => ({ status: 503, body: {} });
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/c' })] })];
  await __testing.cycle('tab');
  rec.stop();
  const queued = rec.writes.filter(([, keys]) => keys.includes(QUEUE_KEY));
  assert.equal(queued.length, 1, 'stored once, when it could not be delivered');
  assert.equal(queued[0][0], 'session');
  assert.deepEqual(queue().map((x) => x.windows[0].tabs[0].url), ['https://example.com/c']);
  assert.equal(status().queueLength, 1);
});

test('a background tab whose title ticks waits for the heartbeat; the tab the user sees or hears is sent at once', async () => {
  const news = __testing.tabUpdateIsNews;
  const bg = { active: false, audible: false };
  assert.equal(news({ title: 'Inbox (3)' }, bg), false, 'a background title tick');
  assert.equal(news({ url: 'https://example.com/x' }, bg), false, 'a background tab that navigates');
  assert.equal(news({ title: 'Inbox (3)' }, { active: true, audible: false }), true, 'the active tab');
  assert.equal(news({ title: '00:42 | Call' }, { active: false, audible: true }), true, 'a tab that plays sound');
  assert.equal(news({ audible: true }, bg), true, 'a background tab that starts playing sound');
  assert.equal(news({ audible: false }, bg), true, 'and stops');
  assert.equal(news({ favIconUrl: 'x', status: 'complete' }, { active: true }), false, 'favicons and spinners never');
  // through the real listener: only the active tab's change marks the state dirty
  const onUpdated = env.listeners.onUpdated[0];
  onUpdated(9, { title: 'Inbox (4)' }, { id: 9, active: false, audible: false });
  await Promise.resolve();
  assert.equal(env.session.dirty, undefined);
  onUpdated(3, { title: 'Inbox (4)' }, { id: 3, active: true, audible: false });
  await Promise.resolve();
  assert.equal(env.session.dirty, 'tab');
});

test('nothing in the extension opens chrome.storage.session (the queue) to content scripts', async () => {
  const { readFileSync, readdirSync } = await import('node:fs');
  const root = new URL('../', import.meta.url);
  const files = ['background.js', 'options.js', ...readdirSync(new URL('lib/', root)).map((f) => `lib/${f}`), ...readdirSync(new URL('content/', root)).map((f) => `content/${f}`)];
  for (const f of files.filter((x) => x.endsWith('.js'))) {
    const code = readFileSync(new URL(f, root), 'utf8').replace(/\/\/.*$/gm, '');
    assert.ok(!code.includes('setAccessLevel'), `${f} changes a storage access level`);
  }
});

test('queued samples are sanitised before they are stored (no query string, no incognito url)', async () => {
  manual();
  env.windows = [win(), win({ id: 2, focused: false, incognito: true, tabs: [tab({ id: 9, url: 'https://bank.example/acct?id=7', title: 'Bank' })] })];
  env.respond = () => 'network-error';
  await __testing.cycle('tab');
  const stored = JSON.stringify(env.session[QUEUE_KEY]);
  assert.ok(!stored.includes('secret=1'));
  assert.ok(!stored.includes('bank.example'));
  assert.ok(!stored.includes('Bank'));
});

test('daemon pause is surfaced (status and toolbar title), not treated as an error', async () => {
  manual();
  const until = nowS() + 1800;
  env.respond = () => ({ status: 200, body: { ok: true, server_ts: nowS(), paused_until: until } });
  await __testing.cycle('tab');
  assert.equal(status().state, 'ok');
  assert.equal(status().pausedUntil, until);
  assert.match(env.badge.title, /paused until/);
  env.respond = () => ({ status: 200, body: { ok: true, paused_until: null } });
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/b' })] })];
  await __testing.cycle('tab');
  assert.equal(status().pausedUntil, null);
  assert.doesNotMatch(env.badge.title, /paused/);
});

test('outside the tracking schedule the toolbar title says so', async () => {
  manual();
  const until = nowS() + 3600;
  env.respond = () => ({ status: 200, body: { ok: true, server_ts: nowS(), paused_until: until, pause_reason: 'schedule' } });
  await __testing.cycle('tab');
  assert.equal(status().state, 'ok');
  assert.equal(status().pauseReason, 'schedule');
  assert.match(env.badge.title, /outside the tracking schedule until/);
  env.respond = () => ({ status: 200, body: { ok: true, paused_until: until, pause_reason: 'manual' } });
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/c' })] })];
  await __testing.cycle('tab');
  assert.match(env.badge.title, /paused until/);
});

test('an event-driven cycle without a change sends nothing; heartbeat always does', async () => {
  manual();
  await __testing.cycle('tab');
  await __testing.cycle('tab');
  assert.equal(env.posts.length, 1, 'same state, same signature');
  await __testing.cycle('heartbeat');
  assert.equal(env.posts.length, 2);
});

test('a drain during back-off from an event does not hammer the daemon and keeps the state', async () => {
  manual();
  env.respond = () => ({ status: 401, body: {} });
  await __testing.cycle('tab');
  assert.equal(status().state, 'auth');
  env.windows = [win({ tabs: [tab({ url: 'https://example.com/c' })] })];
  await __testing.cycle('tab');
  assert.equal(env.posts.length, 1, 'back-off respected for event-driven sends');
  assert.equal(status().state, 'auth', 'the state is not flipped to queued by an unrelated event');
  assert.equal(queue().length, 2);
});

// ---- the mail message (subject and recipients) of an Outlook or Gmail tab --------------------------------------------------------

const OWA = 'https://outlook.office.com/mail/inbox/id/AAMkAD';
const owaWin = (o = {}) => win({ type: 'app', tabs: [tab({ id: 3, url: OWA, title: 'Mail - me@x.org - Outlook', ...o })] });
const report = (mail = { subject: 'Re: Quarterly numbers', to: ['bob@example.net'] }, how = { subject: 'heading+list', to: 'to-line' }) => ({ type: 'kiply-mail', mail, how, page: OWA });
const from = (o = {}) => ({ id: 'test-ext', url: OWA, tab: { id: 3, incognito: false, url: OWA }, ...o });
const sentTab = () => env.posts.at(-1).body.windows[0].tabs[0];

test('the Outlook message is off until the daemon says it wants it: a report is dropped and nothing is attached', async () => {
  env.pairingText = pairing();
  env.windows = [owaWin()];
  await __testing.storeMail(report(), from());
  assert.equal(env.session[MAIL_KEY], undefined);
  await __testing.cycle('heartbeat');
  assert.ok(!('mail' in sentTab()));
  assert.notEqual(env.local[MAIL_DETAILS_KEY], true, 'the daemon answered without mail_details: no');
});

test('the daemon answering mail_details true turns it on, and the next sample carries the reported message', async () => {
  env.pairingText = pairing();
  env.windows = [owaWin()];
  env.respond = () => ({ status: 200, body: { ok: true, mail_details: true } });
  await __testing.cycle('startup');
  assert.equal(env.local[MAIL_DETAILS_KEY], true);
  await __testing.storeMail(report(), from());
  assert.deepEqual(env.session[MAIL_KEY][3], { subject: 'Re: Quarterly numbers', to: ['bob@example.net'], href: 'https://outlook.office.com/mail/inbox/id/AAMkAD' });
  assert.ok(env.session.dirty, 'a new message asks for a sample');
  await __testing.cycle('mail');
  assert.deepEqual(sentTab().mail, { subject: 'Re: Quarterly numbers', to: ['bob@example.net'] });
  const read = status().mail;
  assert.deepEqual([read.site, read.subject, read.recipients, read.subjectHow, read.toHow], ['outlook', true, 1, 'heading+list', 'to-line']);
  assert.ok(!JSON.stringify(status()).includes('Quarterly'), 'the status keeps no message text');
});

test('a single-page navigation: the message belongs to the path the page reports, not to the URL the page was loaded on', async () => {
  env.pairingText = pairing();
  env.windows = [owaWin()];
  env.respond = () => ({ status: 200, body: { ok: true, mail_details: true } });
  await __testing.cycle('startup');
  // Outlook opens a message with history.pushState: the browser's tab URL moves on, `sender.url` keeps the one the page was loaded on
  await __testing.storeMail(report(), from({ url: 'https://outlook.office.com/mail/' }));
  assert.equal(env.session[MAIL_KEY][3].href, OWA);
  await __testing.cycle('mail');
  assert.deepEqual(sentTab().mail, { subject: 'Re: Quarterly numbers', to: ['bob@example.net'] }, 'attached to the tab that shows that path');
});

test('the path a page reports counts only on the origin of the sender and only for an Outlook address', async () => {
  env.pairingText = pairing();
  env.windows = [owaWin()];
  env.respond = () => ({ status: 200, body: { ok: true, mail_details: true } });
  await __testing.cycle('startup');
  const elsewhere = ['https://evil.example/mail/inbox/id/AAMkAD', 'https://outlook.live.com/mail/inbox/id/AAMkAD', 'javascript:alert(1)', 7, null];
  for (const page of elsewhere) {
    await __testing.storeMail({ ...report(), page }, from({ url: 'https://outlook.office.com/mail/' }));
    assert.equal(env.session[MAIL_KEY][3].href, 'https://outlook.office.com/mail/', `the sender's own page stays: ${page}`);
  }
  await __testing.cycle('mail');
  assert.ok(!('mail' in sentTab()), 'and a message read on another page is not attached to this one');
});

test('turning it off in the daemon forgets what was held and stops attaching it', async () => {
  env.pairingText = pairing();
  env.windows = [owaWin()];
  env.local[MAIL_DETAILS_KEY] = true;
  await __testing.storeMail(report(), from());
  assert.ok(env.session[MAIL_KEY]);
  env.respond = () => ({ status: 200, body: { ok: true, mail_details: false } });
  await __testing.cycle('heartbeat'); // this sample was built while it was still on; the daemon drops its message at the door
  assert.equal(env.local[MAIL_DETAILS_KEY], false);
  assert.equal(env.session[MAIL_KEY], undefined);
  await __testing.cycle('heartbeat');
  assert.ok(!('mail' in sentTab()), 'from the next sample on nothing is attached');
});

test('an older daemon that never says anything keeps it off', async () => {
  env.pairingText = pairing();
  env.windows = [owaWin()];
  env.local[MAIL_DETAILS_KEY] = true; // left over from a newer daemon
  env.respond = () => ({ status: 200, body: { ok: true } });
  await __testing.cycle('heartbeat');
  assert.equal(env.local[MAIL_DETAILS_KEY], false);
});

test('reports are accepted only from an Outlook page of this extension, in a normal window', async () => {
  env.local[MAIL_DETAILS_KEY] = true;
  await __testing.storeMail(report(), from({ url: 'https://example.com/mail', tab: { id: 3, incognito: false } }));
  await __testing.storeMail(report(), from({ url: 'http://outlook.office.com/mail', tab: { id: 3, incognito: false } }));
  await __testing.storeMail(report(), from({ tab: undefined }));
  await __testing.storeMail(report(), from({ tab: { id: 3, incognito: true } }));
  await __testing.storeMail(report(), from({ tab: { id: 'x', incognito: false } }));
  assert.equal(env.session[MAIL_KEY], undefined);
  // the listener itself ignores other senders and other message types
  const listener = env.listeners.message[0];
  listener(report(), from({ id: 'someone-else' }));
  listener({ type: 'other', mail: { subject: 'S', to: [] } }, from());
  listener(null, from());
  await __testing.forgetMail(0); // drains the serialized chain
  assert.equal(env.session[MAIL_KEY], undefined);
  listener(report(), from());
  await __testing.forgetMail(0);
  assert.equal(env.session[MAIL_KEY][3].subject, 'Re: Quarterly numbers');
});

test('a report of "no message" removes the earlier one, and a tab that closes is forgotten', async () => {
  env.local[MAIL_DETAILS_KEY] = true;
  await __testing.storeMail(report(), from());
  await __testing.storeMail(report(null, { subject: null, to: null }), from());
  assert.deepEqual(env.session[MAIL_KEY], {});
  assert.deepEqual([status().mail.subject, status().mail.recipients], [false, 0]);
  await __testing.storeMail(report(), from());
  env.listeners.onRemoved[0](3);
  await __testing.forgetMail(999); // drains
  assert.deepEqual(env.session[MAIL_KEY], {});
});

test('the message is not attached once the tab shows another page, nor to a background tab', async () => {
  env.pairingText = pairing();
  env.local[MAIL_DETAILS_KEY] = true;
  env.respond = () => ({ status: 200, body: { ok: true, mail_details: true } });
  await __testing.storeMail(report(), from());
  env.windows = [owaWin({ url: 'https://outlook.office.com/mail/inbox/id/NEXT' })];
  await __testing.cycle('tab');
  assert.ok(!('mail' in sentTab()), 'navigated to another message');
  env.windows = [owaWin({ active: false })];
  await __testing.cycle('heartbeat');
  assert.ok(!('mail' in sentTab()));
});

const GMAIL = 'https://mail.google.com/mail/u/0/#inbox/FMfcgzQXJ';
const gmailWin = (o = {}) => win({ tabs: [tab({ id: 5, url: GMAIL, title: 'Re: APEX-17 review - robin.lee@example.net - Gmail', ...o })] });
const fromGmail = (o = {}) => ({ id: 'test-ext', url: 'https://mail.google.com/mail/u/0/', tab: { id: 5, incognito: false, url: GMAIL }, ...o });
const gmailReport = (to = ['jane.doe@example.net'], page = GMAIL) => ({ type: 'kiply-mail', mail: { subject: null, to }, how: { subject: null, to: 'gmail-hb' }, page });

test('Gmail: the recipients of the open conversation are attached to its tab, without the fragment, and only to that conversation', async () => {
  env.pairingText = pairing();
  env.windows = [gmailWin()];
  env.respond = () => ({ status: 200, body: { ok: true, mail_details: true } });
  await __testing.cycle('startup');
  await __testing.storeMail(gmailReport(), fromGmail());
  assert.equal(env.session[MAIL_KEY][5].href, GMAIL, 'the conversation the page named');
  await __testing.cycle('mail');
  assert.deepEqual(sentTab().mail, { subject: null, to: ['jane.doe@example.net'] });
  assert.equal(sentTab().url, 'https://mail.google.com/mail/u/0/', 'the fragment never leaves the extension');
  assert.equal(status().mail.site, 'gmail');
  env.windows = [gmailWin({ url: 'https://mail.google.com/mail/u/0/#inbox', title: 'Inbox (3) - robin.lee@example.net - Gmail' })];
  await __testing.cycle('tab');
  assert.ok(!('mail' in sentTab()), 'back in the inbox: nothing attached');
});

test('Gmail: nothing is kept while the daemon does not want it, nor from another Google site', async () => {
  await __testing.storeMail(gmailReport(), fromGmail());
  assert.equal(env.session[MAIL_KEY], undefined);
  env.local[MAIL_DETAILS_KEY] = true;
  await __testing.storeMail(gmailReport(), fromGmail({ url: 'https://docs.google.com/document/d/x' }));
  assert.equal(env.session[MAIL_KEY], undefined);
  await __testing.storeMail(gmailReport(['jane.doe@example.net'], 'https://evil.example/#inbox/x'), fromGmail());
  assert.equal(env.session[MAIL_KEY][5].href, 'https://mail.google.com/mail/u/0/', 'a page on another site is not taken');
});

test('the stored map is bounded', async () => {
  env.local[MAIL_DETAILS_KEY] = true;
  for (let id = 1; id <= 60; id++) await __testing.storeMail(report(), from({ tab: { id, incognito: false } }));
  const ids = Object.keys(env.session[MAIL_KEY]).map(Number);
  assert.equal(ids.length, 50);
  assert.ok(ids.includes(60) && !ids.includes(1));
});

// ---- the Teams call of a tab ------------------------------------------------------------------------------------------

const TEAMS = 'https://teams.cloud.microsoft/v2/';
const teamsWin = (o = {}) => win({ type: 'app', tabs: [tab({ id: 3, url: TEAMS, title: 'Calendar | Microsoft Teams', ...o })] });
const callReport = (call = { name: 'test' }) => ({ type: 'kiply-call', call, page: 'https://teams.cloud.microsoft' });
const fromTeams = (o = {}) => ({ id: 'test-ext', url: TEAMS, tab: { id: 3, incognito: false, url: TEAMS }, ...o });

test('the Teams call is off until the daemon says it wants it: a report is dropped and nothing is attached', async () => {
  env.pairingText = pairing();
  env.windows = [teamsWin()];
  await __testing.storeCall(callReport(), fromTeams());
  assert.equal(env.session[CALL_KEY], undefined);
  await __testing.cycle('heartbeat');
  assert.ok(!('call' in sentTab()));
  assert.notEqual(env.local[TEAMS_CALL_KEY], true, 'the daemon answered without teams_call: no');
});

test('the daemon answering teams_call true turns it on, and the next sample carries the reported call', async () => {
  env.pairingText = pairing();
  env.windows = [teamsWin()];
  env.respond = () => ({ status: 200, body: { ok: true, teams_call: true } });
  await __testing.cycle('startup');
  assert.equal(env.local[TEAMS_CALL_KEY], true);
  await __testing.storeCall(callReport(), fromTeams());
  assert.deepEqual(env.session[CALL_KEY][3].name, 'test');
  assert.equal(env.session[CALL_KEY][3].origin, 'https://teams.cloud.microsoft');
  assert.ok(env.session.dirty, 'a call that starts asks for a sample');
  await __testing.cycle('call');
  assert.deepEqual(sentTab().call, { name: 'test', key: null, title: null });
  assert.deepEqual([status().teams.call, status().teams.named], [true, true]);
  assert.ok(!JSON.stringify(status()).includes('test'), 'the status keeps no meeting name');
});

test('the repeat of a running call is not news, a new name or the end of the call is', async () => {
  env.local[TEAMS_CALL_KEY] = true;
  await __testing.storeCall(callReport(), fromTeams());
  delete env.session.dirty;
  await __testing.storeCall(callReport(), fromTeams());
  assert.ok(!env.session.dirty, 'the 30 s repeat asks for nothing');
  await __testing.storeCall(callReport({ name: 'renamed' }), fromTeams());
  assert.ok(env.session.dirty, 'a new name');
  delete env.session.dirty;
  await __testing.storeCall(callReport(null), fromTeams());
  assert.deepEqual(env.session[CALL_KEY], {});
  assert.ok(env.session.dirty, 'the end of the call');
});

test('a call whose page stopped answering is no call any more', async () => {
  env.pairingText = pairing();
  env.windows = [teamsWin()];
  env.local[TEAMS_CALL_KEY] = true;
  env.respond = () => ({ status: 200, body: { ok: true, teams_call: true } });
  await __testing.storeCall(callReport(), fromTeams());
  env.session[CALL_KEY][3].ts = nowS() - 179;
  await __testing.cycle('heartbeat');
  assert.equal(sentTab().call.name, 'test', 'a late repeat is still a call');
  env.session[CALL_KEY][3].ts = nowS() - 181;
  await __testing.cycle('heartbeat');
  assert.ok(!('call' in sentTab()), 'no word for three minutes: the page is gone');
});

test('turning it off in the daemon forgets what was held and stops attaching it', async () => {
  env.pairingText = pairing();
  env.windows = [teamsWin()];
  env.local[TEAMS_CALL_KEY] = true;
  await __testing.storeCall(callReport(), fromTeams());
  assert.ok(env.session[CALL_KEY]);
  env.respond = () => ({ status: 200, body: { ok: true, teams_call: false } });
  await __testing.cycle('heartbeat');
  assert.equal(env.local[TEAMS_CALL_KEY], false);
  assert.equal(env.session[CALL_KEY], undefined);
  await __testing.cycle('heartbeat');
  assert.ok(!('call' in sentTab()));
});

test('an older daemon that never says anything keeps the Teams call off', async () => {
  env.pairingText = pairing();
  env.windows = [teamsWin()];
  env.local[TEAMS_CALL_KEY] = true; // left over from a newer daemon
  env.respond = () => ({ status: 200, body: { ok: true } });
  await __testing.cycle('heartbeat');
  assert.equal(env.local[TEAMS_CALL_KEY], false);
});

test('call reports are accepted only from a Teams page of this extension, in a normal window', async () => {
  env.local[TEAMS_CALL_KEY] = true;
  await __testing.storeCall(callReport(), fromTeams({ url: 'https://example.com/teams', tab: { id: 3, incognito: false } }));
  await __testing.storeCall(callReport(), fromTeams({ url: 'http://teams.microsoft.com/', tab: { id: 3, incognito: false } }));
  await __testing.storeCall(callReport(), fromTeams({ tab: undefined }));
  await __testing.storeCall(callReport(), fromTeams({ tab: { id: 3, incognito: true } }));
  await __testing.storeCall(callReport(), fromTeams({ tab: { id: 'x', incognito: false } }));
  assert.equal(env.session[CALL_KEY], undefined);
  const listener = env.listeners.message[1]; // the second listener is the Teams one
  listener(callReport(), fromTeams({ id: 'someone-else' }));
  listener({ type: 'other', call: { name: 'x' } }, fromTeams());
  listener(null, fromTeams());
  await __testing.forgetCall(0); // drains the serialized chain
  assert.equal(env.session[CALL_KEY], undefined);
  listener(callReport(), fromTeams());
  await __testing.forgetCall(0);
  assert.equal(env.session[CALL_KEY][3].name, 'test');
});

test('a tab that closes is forgotten, and the call is not attached once the tab shows another origin', async () => {
  env.pairingText = pairing();
  env.local[TEAMS_CALL_KEY] = true;
  env.respond = () => ({ status: 200, body: { ok: true, teams_call: true } });
  await __testing.storeCall(callReport(), fromTeams());
  env.windows = [teamsWin({ url: 'https://teams.microsoft.com/v2/' })];
  await __testing.cycle('tab');
  assert.ok(!('call' in sentTab()), 'another origin than the one the call was read on');
  env.listeners.onRemoved[0](3);
  await __testing.forgetCall(999); // drains
  assert.deepEqual(env.session[CALL_KEY], {});
});

test('the stored call map is bounded', async () => {
  env.local[TEAMS_CALL_KEY] = true;
  for (let id = 1; id <= 60; id++) await __testing.storeCall(callReport(), fromTeams({ tab: { id, incognito: false } }));
  const ids = Object.keys(env.session[CALL_KEY]).map(Number);
  assert.equal(ids.length, 50);
  assert.ok(ids.includes(60) && !ids.includes(1));
});

test('on install or update the content scripts are put into the Outlook and Teams pages already open, never into a private window', async () => {
  env.windows = [
    win({ id: 1, tabs: [tab({ id: 3, url: 'https://outlook.cloud.microsoft/mail/' }), tab({ id: 4, url: 'https://example.com/' })] }),
    win({ id: 2, type: 'app', tabs: [tab({ id: 5, url: 'https://teams.cloud.microsoft/' })] }),
    win({ id: 6, incognito: true, tabs: [tab({ id: 7, url: 'https://teams.cloud.microsoft/' })] }),
    win({ id: 8, tabs: [tab({ id: 9, url: 'https://teams.cloud.microsoft/', discarded: true })] }),
  ];
  await __testing.injectIntoOpenPages();
  assert.deepEqual(env.injected.map((o) => [o.target.tabId, o.files]), [[3, ['content/outlook.js']], [5, ['content/teams.js']]]);
});

test('a call that changes its key is news even with the same name', async () => {
  env.local[TEAMS_CALL_KEY] = true;
  await __testing.storeCall(callReport({ name: 'Daily', key: 'p1:1' }), fromTeams());
  delete env.session.dirty;
  await __testing.storeCall(callReport({ name: 'Daily', key: 'p1:1' }), fromTeams());
  assert.ok(!env.session.dirty);
  await __testing.storeCall(callReport({ name: 'Daily', key: 'p1:2' }), fromTeams());
  assert.ok(env.session.dirty, 'the next meeting');
  assert.equal(env.session[CALL_KEY][3].key, 'p1:2');
});
