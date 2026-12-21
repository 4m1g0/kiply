// Kiply browser collector: MV3 service worker.
//
// Contract: docs/CONTRACT-ingest.md, "POST /api/ingest/browser".
//
// Design rules for Manifest V3 (the service worker is killed after ~30 s of inactivity and
// every global variable is lost):
//   * All event listeners are registered synchronously at the top level, so any tab/window event
//     wakes the worker up again.
//   * Nothing needed after a wake-up lives only in the worker's memory: settings and the instance id
//     are in chrome.storage.local; the retry queue, the dirty flag, the last sent signature and the
//     back-off state are in chrome.storage.session (the browser's memory: never on disk, and closed
//     to content scripts). The only in-worker state is the debounce timer and the retry timer, both
//     merely optimisations: if the worker dies first, the dirty flag / the 30 s heartbeat alarm pick
//     the work up.
//   * The queue is written only while a sample has to wait: a sample the daemon takes at once is
//     never stored.
//   * The 30 s heartbeat is a chrome.alarms alarm (period 0.5 min, the minimum in Chrome >= 120).
//     setInterval would die with the worker.
//   * The daemon URL and token come from pairing.json (a link made by install.sh to the daemon's extension.json,
//     next to manifest.json,
//     read again before every send and after a 401) unless the user saved a manual override;
//     both are pinned to loopback (lib/config.js).
//   * Every send goes through a single promise chain so cycles never interleave.

import {
  DEBOUNCE_MS,
  FETCH_TIMEOUT_MS,
  HEARTBEAT_ALARM,
  HEARTBEAT_PERIOD_MINUTES,
  CALL_KEY,
  INSTANCE_KEY,
  MAIL_KEY,
  MAX_BODY_BYTES,
  MAX_SAMPLE_AGE_S,
  QUEUE_KEY,
  QUEUE_MAX_BYTES,
  MAIL_DETAILS_KEY,
  QUEUE_MAX_ITEMS,
  RETRY_BACKOFF_MS,
  RUNTIME_KEY,
  SETTINGS_KEY,
  STATUS_KEY,
  TEAMS_CALL_KEY,
  WINDOW_TYPES,
  loadActiveConfig,
} from './lib/config.js';
import { CALL_STALE_S, cleanCall, isTeamsUrl, originOf } from './lib/call.js';
import { cleanMail, isGmailUrl, isMailUrl, pageKey } from './lib/mail.js';
import { buildPayload, fitPayload } from './lib/privacy.js';
import { backoffMs, enqueue, pruneStale, signatureOf } from './lib/queue.js';

const DIRTY_KEY = 'dirty'; // chrome.storage.session: reason of the last unsent change
// Event-driven reasons are skipped when nothing changed since the last sample; these are not.
const ALWAYS_SEND = new Set(['heartbeat', 'startup', 'settings']);

const noop = () => {};

/** Errors must never vanish silently: log them (visible in the service worker console / chrome://extensions). */
function logError(where, err) {
  console.error(`Kiply: ${where} failed:`, err && err.stack ? err.stack : err);
  const message = String((err && err.message) || err);
  chrome.storage.session
    .get(STATUS_KEY)
    .then((got) => chrome.storage.session.set({ [STATUS_KEY]: { ...(got[STATUS_KEY] || {}), internalError: `${where}: ${message}` } }))
    .catch(noop);
}

// ---------------------------------------------------------------------------------------------
// Serialisation: one cycle at a time.
// ---------------------------------------------------------------------------------------------

let chain = Promise.resolve();
function serialized(fn) {
  const run = chain.then(() => fn());
  chain = run.catch(noop);
  return run;
}

// ---------------------------------------------------------------------------------------------
// Persisted helpers
// ---------------------------------------------------------------------------------------------

async function getRuntime() {
  const got = await chrome.storage.session.get(RUNTIME_KEY);
  return got[RUNTIME_KEY] || {};
}

async function patchRuntime(patch) {
  const next = { ...(await getRuntime()), ...patch };
  await chrome.storage.session.set({ [RUNTIME_KEY]: next });
  return next;
}

// The retry queue holds the titles and URLs of the tabs, mail subjects and recipients and meeting names: it lives in the browser's memory
// only, in the session area, which content scripts can neither read nor hear about (lib/config.js QUEUE_KEY).
const queueArea = () => chrome.storage.session;

async function getQueue() {
  const got = await queueArea().get(QUEUE_KEY);
  return Array.isArray(got[QUEUE_KEY]) ? got[QUEUE_KEY] : [];
}

async function setQueue(queue) {
  await queueArea().set({ [QUEUE_KEY]: queue });
}

async function getInstance() {
  const got = await chrome.storage.local.get(INSTANCE_KEY);
  if (typeof got[INSTANCE_KEY] === 'string' && got[INSTANCE_KEY]) return got[INSTANCE_KEY];
  const id = crypto.randomUUID();
  await chrome.storage.local.set({ [INSTANCE_KEY]: id });
  return id;
}

// ---------------------------------------------------------------------------------------------
// The mail message of each tab (subject and recipients), reported by content/outlook.js and content/gmail.js
// ---------------------------------------------------------------------------------------------
//
// Only while the daemon's last answer said it wants them (`mail_details: true`, Kiply Settings > Tracking). Until the daemon has said so, a daemon that never says it, or
// after it says no, nothing is read, kept or sent.

const MAIL_MAX_TABS = 50;
const HOW = /^[a-z+-]{1,30}$/; // the names of the page script's strategies, never page text

/** Does the daemon's answer ask for the mail details? Anything but `true` means no. */
function wantsMailDetails(answer) {
  return answer.mail_details === true;
}

/** The daemon answered a sample: remember whether it wants the mail message (anything but `true` means no). */
async function noteMailDetails(wanted) {
  const want = wanted === true;
  const got = await chrome.storage.local.get(MAIL_DETAILS_KEY);
  if ((got[MAIL_DETAILS_KEY] === true) === want) return;
  await chrome.storage.local.set({ [MAIL_DETAILS_KEY]: want });
  if (!want) await chrome.storage.session.remove(MAIL_KEY); // switched off: forget what was held
}

async function getMailMap() {
  const [flag, got] = await Promise.all([chrome.storage.local.get(MAIL_DETAILS_KEY), chrome.storage.session.get(MAIL_KEY)]);
  return flag[MAIL_DETAILS_KEY] === true ? got[MAIL_KEY] || null : null;
}

/** What the options page shows about the last read: the site, which strategies matched (names only) and how much was found. */
async function noteMailRead(mail, how, url) {
  const names = how && typeof how === 'object' ? how : {};
  const name = (v) => (typeof v === 'string' && HOW.test(v) ? v : null);
  const got = await chrome.storage.session.get(STATUS_KEY);
  const read = { ts: Date.now() / 1000, site: isGmailUrl(url) ? 'gmail' : 'outlook', subject: Boolean(mail && mail.subject), recipients: mail ? mail.to.length : 0, subjectHow: name(names.subject), toHow: name(names.to) };
  await chrome.storage.session.set({ [STATUS_KEY]: { ...(got[STATUS_KEY] || {}), mail: read } });
}

/** A content script reported the message its page shows (null: the page shows none). */
async function storeMail(msg, sender) {
  const tab = sender.tab;
  const url = sender.url || '';
  if (!tab || !Number.isInteger(tab.id) || tab.incognito || !isMailUrl(url)) return;
  const flag = await chrome.storage.local.get(MAIL_DETAILS_KEY);
  if (flag[MAIL_DETAILS_KEY] !== true) return;
  const mail = cleanMail(msg.mail);
  // Outlook and Gmail are single-page apps: opening a message changes the path (Gmail: the fragment) with no navigation, and
  // `sender.url` keeps the URL the page was loaded on. The page script reports its own location, which is where the message is
  // (same origin as the sender, else ignored).
  let page = pageKey(url);
  const own = typeof msg.page === 'string' && isMailUrl(msg.page) ? pageKey(msg.page) : null;
  if (own && own.startsWith(`${new URL(url).origin}/`)) page = own;
  const got = await chrome.storage.session.get(MAIL_KEY);
  const map = { ...(got[MAIL_KEY] || {}) };
  delete map[tab.id]; // a fresh report goes last
  if (mail && page) map[tab.id] = { subject: mail.subject, to: mail.to, href: page };
  for (const id of Object.keys(map).slice(0, Math.max(0, Object.keys(map).length - MAIL_MAX_TABS))) delete map[id];
  await chrome.storage.session.set({ [MAIL_KEY]: map });
  await noteMailRead(mail, msg.how, url);
  requestSend('mail');
}

async function forgetMail(tabId) {
  const got = await chrome.storage.session.get(MAIL_KEY);
  const map = got[MAIL_KEY];
  if (!map || !(tabId in map)) return;
  const next = { ...map };
  delete next[tabId];
  await chrome.storage.session.set({ [MAIL_KEY]: next });
}

// ---------------------------------------------------------------------------------------------
// The Teams call of each tab (in a call or not, and the meeting name), reported by content/teams.js
// ---------------------------------------------------------------------------------------------
//
// Only while the daemon's last answer said it wants it (`teams_call: true`: meetings are enabled in Kiply). Until the daemon has said
// so, an old daemon that never says it, or after it says no, nothing is read, kept or sent. The page repeats a running call every 30 s;
// a report older than CALL_STALE_S is a page that stopped answering and counts as no call.

const CALL_MAX_TABS = 50;

/** The daemon answered a sample: remember whether it wants the Teams call (anything but `true` means no). */
async function noteTeamsCall(wanted) {
  const want = wanted === true;
  const got = await chrome.storage.local.get(TEAMS_CALL_KEY);
  if ((got[TEAMS_CALL_KEY] === true) === want) return;
  await chrome.storage.local.set({ [TEAMS_CALL_KEY]: want });
  if (!want) await chrome.storage.session.remove(CALL_KEY); // switched off: forget what was held
}

/** The calls to put on a payload: `{tabId: {name, origin}}` of the fresh reports, or null while the daemon does not want them. */
async function getCallMap() {
  const [flag, got] = await Promise.all([chrome.storage.local.get(TEAMS_CALL_KEY), chrome.storage.session.get(CALL_KEY)]);
  if (flag[TEAMS_CALL_KEY] !== true) return null;
  const now = Date.now() / 1000;
  const out = {};
  for (const [id, entry] of Object.entries(got[CALL_KEY] || {})) {
    if (entry && typeof entry.ts === 'number' && now - entry.ts <= CALL_STALE_S) out[id] = entry;
  }
  return out;
}

/** A content script reported the call state of its page (null: not in a call). */
async function storeCall(msg, sender) {
  const tab = sender.tab;
  const url = sender.url || '';
  if (!tab || !Number.isInteger(tab.id) || tab.incognito || !isTeamsUrl(url)) return;
  const flag = await chrome.storage.local.get(TEAMS_CALL_KEY);
  if (flag[TEAMS_CALL_KEY] !== true) return;
  const call = cleanCall(msg.call);
  const origin = originOf(url);
  const got = await chrome.storage.session.get([CALL_KEY, STATUS_KEY]);
  const map = { ...(got[CALL_KEY] || {}) };
  const before = map[tab.id] || null;
  delete map[tab.id]; // a fresh report goes last
  if (call && origin) map[tab.id] = { ...call, origin, ts: Date.now() / 1000 };
  for (const id of Object.keys(map).slice(0, Math.max(0, Object.keys(map).length - CALL_MAX_TABS))) delete map[id];
  const teams = { ts: Date.now() / 1000, call: Boolean(call), named: Boolean(call && call.name) };
  await chrome.storage.session.set({ [CALL_KEY]: map, [STATUS_KEY]: { ...(got[STATUS_KEY] || {}), teams } });
  const after = map[tab.id] || null;
  // the repeat of a running call is not news: only a start, an end, another call or a name makes a sample
  const same = (a, b) => Boolean(a) === Boolean(b) && (!a || (a.name === b.name && a.key === b.key));
  if (!same(before, after)) requestSend('call');
}

async function forgetCall(tabId) {
  const got = await chrome.storage.session.get(CALL_KEY);
  const map = got[CALL_KEY];
  if (!map || !(tabId in map)) return;
  const next = { ...map };
  delete next[tabId];
  await chrome.storage.session.set({ [CALL_KEY]: next });
  requestSend('call');
}

// ---------------------------------------------------------------------------------------------
// Status + toolbar badge (diagnostics for the user, read by the options page)
// ---------------------------------------------------------------------------------------------

const BADGES = {
  ok: { text: '', color: '#2e7d32', title: 'Kiply: sending to the daemon' },
  unconfigured: {
    text: '!',
    color: '#c62828',
    title: 'Kiply: no pairing file and no manual token. Click to open the options page.',
  },
  auth: { text: '!', color: '#c62828', title: 'Kiply: the daemon rejected the token (HTTP 401). Samples are kept and retried.' },
  'bad-url': {
    text: '!',
    color: '#c62828',
    title: 'Kiply: the daemon URL is not http://127.0.0.1 or http://localhost. Fix it in the options page.',
  },
  'pairing-invalid': {
    text: '!',
    color: '#c62828',
    title: 'Kiply: the pairing file is invalid. Restart the daemon or use the options page.',
  },
  rejected: { text: '!', color: '#ef6c00', title: 'Kiply: the daemon rejected a sample (HTTP 4xx).' },
  // SPEC section 11: a red "!" on 401 and on network failure.
  queued: {
    text: '!',
    color: '#c62828',
    title: 'Kiply: the daemon is unreachable; samples are queued and will be replayed.',
  },
};

async function getStatus() {
  const got = await chrome.storage.session.get(STATUS_KEY);
  return got[STATUS_KEY] || {};
}

async function setStatus(state, extra = {}) {
  const queueLength = (await getQueue()).length;
  const status = {
    ...(await getStatus()),
    state,
    queueLength,
    updatedTs: Date.now() / 1000,
    ...extra,
  };
  await chrome.storage.session.set({ [STATUS_KEY]: status });
  const badge = BADGES[state] || BADGES.ok;
  let title = badge.title;
  if (state === 'ok' && status.pausedUntil && status.pausedUntil > Date.now() / 1000) {
    const until = new Date(status.pausedUntil * 1000).toLocaleTimeString();
    title = status.pauseReason === 'schedule'
      ? `Kiply: sending; outside the tracking schedule until ${until}, the daemon records nothing`
      : `Kiply: sending; the daemon is paused until ${until}`;
  }
  try {
    await chrome.action.setBadgeText({ text: badge.text });
    await chrome.action.setBadgeBackgroundColor({ color: badge.color });
    await chrome.action.setTitle({ title });
  } catch {
    // The toolbar may not exist yet while the browser is starting.
  }
}

/** The configuration cannot be used: say why (and send nothing). */
async function reportUnusable(config) {
  if (config.reason === 'bad-url') {
    return setStatus('bad-url', { source: 'manual', pausedUntil: null, lastError: 'the manual URL is not http://127.0.0.1 or http://localhost' });
  }
  if (config.reason === 'pairing-invalid') {
    return setStatus('pairing-invalid', { source: 'none', pausedUntil: null, lastError: `pairing file: ${config.error}` });
  }
  return setStatus('unconfigured', { source: 'none', pausedUntil: null, lastError: null });
}

// ---------------------------------------------------------------------------------------------
// Network
// ---------------------------------------------------------------------------------------------

/**
 * POST one sample. Result kinds follow docs/CONTRACT-ingest.md:
 *   ok     2xx
 *   auth   401: the token is wrong or was rotated; keep the sample and pick up the new token
 *   retry  network error, timeout, 408, 429, 5xx: keep it and try again later
 *   drop   every other 4xx: the payload is wrong or stale, never retried
 */
async function postSample(baseUrl, token, payload) {
  const body = JSON.stringify(fitPayload(payload, MAX_BODY_BYTES));
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(`${baseUrl}/api/ingest/browser`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Kiply-Token': token },
      body,
      signal: ctl.signal,
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
    });
    const text = await res.text().catch(() => ''); // also releases the connection
    if (res.ok) {
      let pausedUntil = null;
      let pauseReason = null; // 'schedule' outside the user's tracking schedule
      let mailDetails = false; // an answer that does not say so (an older daemon) means no
      let teamsCall = false;
      try {
        const answer = JSON.parse(text);
        if (typeof answer.paused_until === 'number') pausedUntil = answer.paused_until;
        if (answer.pause_reason === 'schedule' || answer.pause_reason === 'manual') pauseReason = answer.pause_reason;
        mailDetails = wantsMailDetails(answer);
        teamsCall = answer.teams_call === true;
      } catch {
        // an answer without a JSON body is still a success
      }
      return { kind: 'ok', status: res.status, pausedUntil, pauseReason, mailDetails, teamsCall };
    }
    const error = `HTTP ${res.status}`;
    if (res.status === 401) return { kind: 'auth', status: res.status, error };
    if (res.status === 408 || res.status === 429 || res.status >= 500) return { kind: 'retry', status: res.status, error };
    if (res.status >= 400) return { kind: 'drop', status: res.status, error };
    return { kind: 'retry', status: res.status, error }; // 1xx/3xx: not an answer we understand
  } catch (err) {
    const error = err && err.name === 'AbortError' ? 'timeout' : String((err && err.message) || err);
    return { kind: 'retry', error };
  } finally {
    clearTimeout(timer);
  }
}

let retryTimer = null;
function scheduleRetry(ms) {
  if (retryTimer !== null) clearTimeout(retryTimer);
  retryTimer = setTimeout(() => {
    retryTimer = null;
    serialized(() => drain(true)).catch((err) => logError('retry', err));
  }, Math.max(ms, 250));
}

/** Send queued samples, oldest first. Stops at the first retryable failure. Never throws. */
async function drain(force, pending = null) {
  try {
    await drainQueue(force, pending);
  } catch (err) {
    // e.g. a storage error: keep the queue and try again later instead of stalling silently
    logError('drain', err);
    scheduleRetry(RETRY_BACKOFF_MS[RETRY_BACKOFF_MS.length - 1]);
  }
}

/**
 * The status always describes the LAST HTTP outcome and is written right after it, not once at the
 * end of the loop: a worker that Chrome recycles between "sample delivered, queue emptied" and a
 * final status write would otherwise leave a stale "daemon unreachable" next to an empty queue.
 *
 * `pending` ({stored, queue}): what the storage holds and the queue a new sample was added to, not
 * stored yet. The queue is written only when it has to be: when a sample must wait (back-off, a
 * failed request, no usable configuration) and, while a backlog is being replayed, after every
 * delivery (so a worker stopped halfway never sends a sample twice). A new sample that the daemon
 * takes at once while nothing was waiting is never written at all.
 */
async function drainQueue(force, pending = null) {
  let stored = pending ? pending.stored : await getQueue();
  let queue = pending ? pending.queue : stored;
  const save = async () => {
    if (queue.length === stored.length && queue.every((sample, i) => sample === stored[i])) return;
    await setQueue(queue);
    stored = queue;
  };
  const rt = await getRuntime();
  if (!force && rt.retryAfter && Date.now() < rt.retryAfter) {
    await save();
    scheduleRetry(rt.retryAfter - Date.now());
    await setStatus((await getStatus()).state || 'queued'); // only refresh the queue length
    return;
  }
  let { config } = await loadActiveConfig();
  if (!config.ok) {
    await save();
    await reportUnusable(config);
    return;
  }
  let rereadPairing = false;
  let sentAny = false;
  for (;;) {
    const stale = pruneStale(queue, Date.now() / 1000, MAX_SAMPLE_AGE_S);
    if (stale.dropped) {
      queue = stale.queue;
      if (stored.length) await save();
      await patchRuntime({ droppedStale: ((await getRuntime()).droppedStale || 0) + stale.dropped });
    }
    if (queue.length === 0) break;
    const res = await postSample(config.url, config.token, queue[0]);
    if (res.kind === 'auth' && config.source === 'pairing' && !rereadPairing) {
      // The daemon may have rotated the token and rewritten pairing.json since we read it:
      // read it again right away and retry with the new values instead of waiting for the back-off.
      rereadPairing = true;
      const again = (await loadActiveConfig()).config;
      if (again.ok && (again.url !== config.url || again.token !== config.token)) {
        config = again;
        continue;
      }
    }
    if (res.kind === 'retry' || res.kind === 'auth') {
      await save();
      const failures = ((await getRuntime()).failures || 0) + 1;
      const delay = backoffMs(failures, RETRY_BACKOFF_MS);
      await patchRuntime({ failures, retryAfter: Date.now() + delay });
      scheduleRetry(delay);
      await setStatus(res.kind === 'auth' ? 'auth' : 'queued', {
        source: config.source,
        lastError: res.error,
        lastHttp: res.status ?? null,
      });
      return;
    }
    // ok and drop both remove the head of the queue (a 4xx sample is never retried).
    queue = queue.slice(1);
    if (stored.length) await save();
    const rt2 = await patchRuntime({ failures: 0, retryAfter: 0 });
    sentAny = true;
    if (res.kind === 'drop') {
      await patchRuntime({ droppedByDaemon: (rt2.droppedByDaemon || 0) + 1 });
      await setStatus('rejected', { source: config.source, lastError: res.error, lastHttp: res.status });
    } else {
      await noteMailDetails(res.mailDetails);
      await noteTeamsCall(res.teamsCall);
      await setStatus('ok', {
        source: config.source,
        lastOkTs: Date.now() / 1000,
        lastError: null,
        lastHttp: res.status,
        pausedUntil: res.pausedUntil,
        pauseReason: res.pauseReason,
      });
    }
  }
  if (!sentAny) {
    // Nothing was pending (or everything was stale). Keep the last known state, except that a
    // configuration error is obviously over now.
    const state = (await getStatus()).state;
    const configError = !state || state === 'unconfigured' || state === 'bad-url' || state === 'pairing-invalid';
    await setStatus(configError ? 'ok' : state, { source: config.source });
  }
}

// ---------------------------------------------------------------------------------------------
// One send cycle: snapshot -> queue -> drain
// ---------------------------------------------------------------------------------------------

async function takeSnapshot(settings, reason) {
  // windowTypes must be passed explicitly: the default is ['normal', 'popup'], which would hide
  // installed PWAs (type "app", e.g. Teams and Outlook) and detached DevTools windows.
  const [windows, lastFocused, instance, mail, calls] = await Promise.all([
    chrome.windows.getAll({ populate: true, windowTypes: WINDOW_TYPES }),
    chrome.windows.getLastFocused().catch(() => null),
    getInstance(),
    getMailMap(),
    getCallMap(),
  ]);
  return buildPayload({
    windows,
    settings,
    instance,
    ts: Date.now() / 1000,
    reason,
    lastFocusedId: lastFocused ? lastFocused.id : null,
    mail,
    calls,
  });
}

async function cycle(forcedReason) {
  const got = await chrome.storage.session.get(DIRTY_KEY);
  await chrome.storage.session.remove(DIRTY_KEY);
  const reason = forcedReason || got[DIRTY_KEY];
  if (!reason) return; // the debounce timer fired after another cycle already covered the change

  // Nothing is read from the browser, let alone queued, unless a valid configuration exists.
  const { settings, config } = await loadActiveConfig();
  if (!config.ok) {
    await reportUnusable(config);
    return;
  }

  let payload;
  try {
    payload = await takeSnapshot(settings, reason);
  } catch (err) {
    console.warn('Kiply: could not read windows:', err && err.message);
    return;
  }

  const sig = signatureOf(payload);
  const rt = await getRuntime();
  if (!ALWAYS_SEND.has(reason) && rt.lastSig === sig) {
    return; // e.g. a resize or a favicon change: nothing the daemon cares about
  }

  const stored = await getQueue();
  const kept = pruneStale(stored, payload.ts, MAX_SAMPLE_AGE_S);
  const { queue, dropped } = enqueue(kept.queue, payload, {
    maxItems: QUEUE_MAX_ITEMS,
    maxBytes: QUEUE_MAX_BYTES,
  });
  await patchRuntime({
    lastSig: sig,
    droppedByOverflow: (rt.droppedByOverflow || 0) + dropped,
  });
  await drain(ALWAYS_SEND.has(reason), { stored, queue }); // stores the queue only if the sample cannot go at once
}

// ---------------------------------------------------------------------------------------------
// Triggers
// ---------------------------------------------------------------------------------------------

let debounceTimer = null;

/**
 * Does a tabs.onUpdated event make a sample at once? It also fires for favicons, loading spinners and the like, which never do. A tab
 * that starts or stops playing sound always does (a call in a background tab is a meeting). A new URL, title or pin does only for the
 * tab the user sees (the active tab of its window) or hears: background tabs change their titles all the time (timers, "Inbox (3)"),
 * and those changes wait for the next heartbeat, which carries the whole state anyway.
 */
function tabUpdateIsNews(changeInfo, tab) {
  if (changeInfo.audible !== undefined) return true;
  if (changeInfo.url === undefined && changeInfo.title === undefined && changeInfo.pinned === undefined) return false;
  return !tab || tab.active === true || tab.audible === true;
}

/** Record that something changed and send a sample within DEBOUNCE_MS (throttled, not postponed). */
function requestSend(reason) {
  chrome.storage.session.set({ [DIRTY_KEY]: reason }).catch(noop);
  if (debounceTimer !== null) return;
  debounceTimer = setTimeout(() => {
    debounceTimer = null;
    serialized(() => cycle(null)).catch((err) => logError('cycle', err));
  }, DEBOUNCE_MS);
}

async function ensureHeartbeatAlarm() {
  const existing = await chrome.alarms.get(HEARTBEAT_ALARM);
  // Re-creating an alarm resets its schedule; if the worker woke up every 25 s for tab events
  // the heartbeat would never fire. Only create it when it is missing or has the wrong period.
  if (existing && existing.periodInMinutes === HEARTBEAT_PERIOD_MINUTES) return;
  await chrome.alarms.create(HEARTBEAT_ALARM, {
    periodInMinutes: HEARTBEAT_PERIOD_MINUTES,
    delayInMinutes: HEARTBEAT_PERIOD_MINUTES,
  });
}

// --- tabs ---
chrome.tabs.onActivated.addListener(() => requestSend('tab'));
chrome.tabs.onCreated.addListener(() => requestSend('tab'));
chrome.tabs.onRemoved.addListener((tabId) => {
  serialized(() => forgetMail(tabId)).catch((err) => logError('forget mail', err));
  serialized(() => forgetCall(tabId)).catch((err) => logError('forget call', err));
  requestSend('tab');
});
chrome.tabs.onMoved.addListener(() => requestSend('tab'));
chrome.tabs.onAttached.addListener(() => requestSend('tab'));
chrome.tabs.onDetached.addListener(() => requestSend('tab'));
chrome.tabs.onReplaced.addListener(() => requestSend('tab'));
chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
  if (tabUpdateIsNews(changeInfo, tab)) requestSend('tab');
});

// --- windows ---
chrome.windows.onCreated.addListener(() => requestSend('window'));
chrome.windows.onRemoved.addListener(() => requestSend('window'));
chrome.windows.onFocusChanged.addListener(() => requestSend('focus'));
// Fires on minimise/maximise/fullscreen too; resizes are filtered out by the signature check.
chrome.windows.onBoundsChanged.addListener(() => requestSend('window'));

// --- the mail message a page reports (content/outlook.js, content/gmail.js) ---
chrome.runtime.onMessage.addListener((msg, sender) => {
  if (!msg || msg.type !== 'kiply-mail' || sender.id !== chrome.runtime.id) return;
  serialized(() => storeMail(msg, sender)).catch((err) => logError('mail message', err));
});

// --- the Teams call a page reports (content/teams.js) ---
chrome.runtime.onMessage.addListener((msg, sender) => {
  if (!msg || msg.type !== 'kiply-call' || sender.id !== chrome.runtime.id) return;
  serialized(() => storeCall(msg, sender)).catch((err) => logError('teams message', err));
});

// --- heartbeat ---
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === HEARTBEAT_ALARM) serialized(() => cycle('heartbeat')).catch((err) => logError('heartbeat', err));
});

// --- settings changed from the options page: apply immediately, reset the back-off ---
chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== 'local' || !changes[SETTINGS_KEY]) return;
  serialized(async () => {
    await patchRuntime({ failures: 0, retryAfter: 0, lastSig: null });
    await cycle('settings');
  }).catch((err) => logError('settings change', err));
});

// --- toolbar button opens the options page ---
chrome.action.onClicked.addListener(() => {
  chrome.runtime.openOptionsPage().catch(noop);
});

// --- lifecycle ---
/**
 * Chrome runs the manifest's content scripts only in pages that load after the extension is installed or updated: an Outlook, Gmail or Teams
 * window that stays open keeps the copy of the old version, which can no longer talk to this worker, and its messages and calls would
 * go unreported until the page is reloaded. So the content scripts are injected into those pages now (each script keeps a copy that
 * is already alive and the orphan of the old version stops by itself). Private windows are left alone.
 */
async function injectIntoOpenPages() {
  if (!chrome.scripting || typeof chrome.scripting.executeScript !== 'function') return;
  for (const script of chrome.runtime.getManifest().content_scripts || []) {
    const tabs = await chrome.tabs.query({ url: script.matches }).catch(() => []);
    for (const tab of tabs) {
      if (!Number.isInteger(tab.id) || tab.incognito || tab.discarded) continue;
      await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: script.js }).catch(noop);
    }
  }
}

chrome.runtime.onInstalled.addListener(async (details) => {
  await ensureHeartbeatAlarm();
  await serialized(() => getInstance()).catch(noop);
  await injectIntoOpenPages().catch((err) => logError('inject content scripts', err));
  if (details.reason === 'install') {
    // With a pairing file there is nothing to do; otherwise ask for the manual configuration.
    const { config } = await loadActiveConfig();
    if (!config.ok) chrome.runtime.openOptionsPage().catch(noop);
  }
  requestSend('startup');
});

chrome.runtime.onStartup.addListener(async () => {
  await ensureHeartbeatAlarm();
  requestSend('startup');
});

// --- every (re)start of the worker ---
ensureHeartbeatAlarm().catch((err) => logError('alarm setup', err));
chrome.storage.session
  .get(DIRTY_KEY)
  .then((got) => {
    // The previous worker was killed between an event and its debounced send.
    if (got[DIRTY_KEY]) requestSend(got[DIRTY_KEY]);
  })
  .catch(noop);

// Entry points for the Node tests (tests/background.test.mjs); nothing in the extension uses them.
export const __testing = {
  cycle: (reason) => serialized(() => cycle(reason)),
  drain: (force) => serialized(() => drain(force)),
  storeMail: (msg, sender) => serialized(() => storeMail(msg, sender)),
  forgetMail: (tabId) => serialized(() => forgetMail(tabId)),
  storeCall: (msg, sender) => serialized(() => storeCall(msg, sender)),
  forgetCall: (tabId) => serialized(() => forgetCall(tabId)),
  injectIntoOpenPages: () => injectIntoOpenPages(),
  tabUpdateIsNews,
};
