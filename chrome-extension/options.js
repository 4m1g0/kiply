// Options page: which configuration is active (pairing file or manual override), the manual
// override itself, privacy switches, "Test connection" and the live status.

import {
  DEFAULT_SETTINGS,
  INSTANCE_KEY,
  MAIL_DETAILS_KEY,
  MAX_LABEL_CHARS,
  QUEUE_KEY,
  SETTINGS_KEY,
  STATUS_KEY,
  TEAMS_CALL_KEY,
  loadSettings,
  normalizeBaseUrl,
  readPairingFile,
  resolveConfig,
  saveSettings,
} from './lib/config.js';
import { TEAMS_HOSTS, teamsLine } from './lib/call.js';
import { mailLine } from './lib/mail.js';

const $ = (id) => document.getElementById(id);
const els = {
  form: $('form'),
  url: $('url'),
  token: $('token'),
  toggleToken: $('toggle-token'),
  clear: $('clear'),
  label: $('label'),
  sendQueryStrings: $('sendQueryStrings'),
  trackIncognito: $('trackIncognito'),
  save: $('save'),
  test: $('test'),
  message: $('message'),
  openUi: $('open-ui'),
  stSource: $('st-source'),
  stPairing: $('st-pairing'),
  stState: $('st-state'),
  stLastOk: $('st-last-ok'),
  stQueue: $('st-queue'),
  stPaused: $('st-paused'),
  stError: $('st-error'),
  stMail: $('st-mail'),
  stTeams: $('st-teams'),
  stInstance: $('st-instance'),
};

const TOKEN_RE = /^[0-9a-f]{64}$/i;
const URL_RULE = 'The daemon URL must be a loopback address: http://127.0.0.1:PORT or http://localhost:PORT.';

function say(text, kind = '') {
  els.message.textContent = text;
  els.message.className = kind;
}

function readForm() {
  return {
    url: els.url.value.trim() || DEFAULT_SETTINGS.url,
    token: els.token.value.trim(),
    label: els.label.value.trim().slice(0, MAX_LABEL_CHARS),
    sendQueryStrings: els.sendQueryStrings.checked,
    trackIncognito: els.trackIncognito.checked,
  };
}

function fillForm(settings) {
  // An untouched default URL stays blank (the placeholder shows it): the field is only an override.
  els.url.value = settings.token || settings.url !== DEFAULT_SETTINGS.url ? settings.url : '';
  els.token.value = settings.token;
  els.label.value = settings.label;
  els.sendQueryStrings.checked = settings.sendQueryStrings;
  els.trackIncognito.checked = settings.trackIncognito;
}

// ---- which configuration is active ----

let active = { settings: null, pairing: { state: 'absent' }, config: null };

async function refreshConfig() {
  const settings = await loadSettings();
  const pairing = await readPairingFile();
  active = { settings, pairing, config: resolveConfig(settings, pairing) };
  renderConfig();
}

function renderConfig() {
  const { pairing, config } = active;
  if (!config) return;
  if (config.source === 'manual') {
    els.stSource.textContent = config.ok
      ? `Manual override (${config.url})`
      : 'Manual override, but its URL is not a loopback address: nothing is sent';
  } else if (config.source === 'pairing') {
    els.stSource.textContent = `Pairing file (${config.url})`;
  } else {
    els.stSource.textContent = 'None: no pairing file and no manual token, nothing is sent';
  }
  if (pairing.state === 'ok') {
    els.stPairing.textContent = config.source === 'manual' ? `Found (${pairing.url}), not used while the manual override is set` : `Found (${pairing.url})`;
  } else if (pairing.state === 'invalid') {
    els.stPairing.textContent = `Invalid: ${pairing.error}`;
  } else {
    els.stPairing.textContent = 'Not found (the daemon writes it next to manifest.json)';
  }
  els.openUi.href = `${config.ok ? config.url : DEFAULT_SETTINGS.url}/`;
}

// ---- save / clear / test ----

function validate(form) {
  const base = normalizeBaseUrl(form.url);
  if (!base) return { error: URL_RULE };
  return { base };
}

async function onSave(event) {
  event.preventDefault();
  const form = readForm();
  const { base, error } = validate(form);
  if (error) return say(error, 'error');
  els.save.disabled = true;
  try {
    els.url.value = form.token || base !== DEFAULT_SETTINGS.url ? base : '';
    await saveSettings({ ...form, url: base });
    await refreshConfig();
    if (!form.token) {
      if (active.config.source === 'pairing') say('Saved. No manual override: the pairing file is used.', 'ok');
      else say('Saved, but there is no manual token and no valid pairing file: nothing will be sent.', 'warn');
    } else if (!TOKEN_RE.test(form.token)) say('Saved. Note: the token does not look like 64 hex characters.', 'warn');
    else say('Saved. The collector is sending the current state now.', 'ok');
  } catch (err) {
    say(`Could not save: ${err && err.message}`, 'error');
  } finally {
    els.save.disabled = false;
  }
}

async function onClear() {
  els.clear.disabled = true;
  try {
    const current = readForm();
    await saveSettings({ ...current, url: DEFAULT_SETTINGS.url, token: '' });
    els.url.value = '';
    els.token.value = '';
    await refreshConfig();
    if (active.config.source === 'pairing') say('Manual override cleared: the pairing file is used.', 'ok');
    else say('Manual override cleared, but there is no valid pairing file: nothing will be sent.', 'warn');
  } catch (err) {
    say(`Could not clear: ${err && err.message}`, 'error');
  } finally {
    els.clear.disabled = false;
  }
}

async function onTest() {
  const form = readForm();
  let base;
  let token;
  let via = '';
  if (form.token) {
    const checked = validate(form);
    if (checked.error) return say(checked.error, 'error');
    base = checked.base;
    token = form.token;
  } else {
    const pairing = await readPairingFile();
    if (pairing.state !== 'ok') {
      const why = pairing.state === 'invalid' ? `the pairing file is invalid (${pairing.error})` : 'there is no pairing file yet';
      return say(`Enter the token, or start the daemon so it writes the pairing file: ${why}.`, 'error');
    }
    base = pairing.url;
    token = pairing.token;
    via = 'Using the pairing file. ';
  }
  els.test.disabled = true;
  say('Testing...');
  try {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 6000);
    let res;
    try {
      res = await fetch(`${base}/api/health`, {
        method: 'GET',
        headers: { 'X-Kiply-Token': token },
        signal: ctl.signal,
        credentials: 'omit',
        cache: 'no-store',
        redirect: 'error',
      });
    } finally {
      clearTimeout(timer);
    }
    const text = (await res.text().catch(() => '')).slice(0, 200);
    if (res.ok) say(`Connection OK (HTTP ${res.status}). ${via}${text}`.trim(), 'ok');
    else if (res.status === 401 || res.status === 403) say(`The daemon rejected the token (HTTP ${res.status}). ${via}`.trim(), 'error');
    else say(`Unexpected answer (HTTP ${res.status}). Is this the Kiply daemon? ${text}`.trim(), 'error');
  } catch (err) {
    const reason = err && err.name === 'AbortError' ? 'timed out' : (err && err.message) || String(err);
    say(`Cannot reach the daemon at ${base}: ${reason}. Is it running?`, 'error');
  } finally {
    els.test.disabled = false;
  }
}

// ---- live status ----

const STATE_TEXT = {
  ok: 'Sending to the daemon',
  queued: 'Daemon unreachable: samples are queued and will be replayed',
  auth: 'The daemon rejected the token (HTTP 401): samples are kept and retried',
  rejected: 'The daemon rejected a sample (HTTP 4xx)',
  unconfigured: 'Not configured',
  'bad-url': 'The manual URL is not a loopback address',
  'pairing-invalid': 'The pairing file is invalid',
};

function ago(ts) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 90) return `${s} s ago`;
  return `${Math.round(s / 60)} min ago`;
}

let lastStatus = null;
let mailWanted = false; // the daemon's last answer (chrome.storage.local mailDetails)
let teamsWanted = false; // the same for the Teams call (chrome.storage.local teamsCall)
let teamsPages = null; // {open, running}: Teams tabs, and how many of them have the content script

function renderStatus() {
  const st = lastStatus;
  els.stState.textContent = st ? STATE_TEXT[st.state] || st.state : 'Waiting for the first sample';
  els.stLastOk.textContent = st && st.lastOkTs ? `${new Date(st.lastOkTs * 1000).toLocaleTimeString()} (${ago(st.lastOkTs)})` : '-';
  els.stQueue.textContent = st ? String(st.queueLength ?? 0) : '-';
  // A pause is only known from the last successful answer: say nothing in any other state.
  const paused = st && st.state === 'ok' && st.pausedUntil && st.pausedUntil > Date.now() / 1000;
  const pausedText = st && st.pauseReason === 'schedule' ? 'Outside the tracking schedule until' : 'Paused until';
  els.stPaused.textContent = paused ? `${pausedText} ${new Date(st.pausedUntil * 1000).toLocaleTimeString()}: the daemon ignores samples` : '-';
  els.stError.textContent = st && st.lastError ? st.lastError : '-';
  els.stMail.textContent = mailLine(mailWanted, st && st.mail);
  els.stTeams.textContent = teamsLine(teamsWanted, st && st.teams, Date.now() / 1000, teamsPages);
}

/** How many Teams tabs are open and how many answer the content script's ping (a tab loaded before the extension was updated does not). */
async function refreshTeamsPages() {
  const tabs = await chrome.tabs.query({ url: TEAMS_HOSTS.map((h) => `https://${h}/*`) });
  let running = 0;
  for (const tab of tabs) {
    try {
      const answer = await chrome.tabs.sendMessage(tab.id, { type: 'kiply-ping' });
      if (answer && answer.ok) running += 1;
    } catch {
      // no script in that tab
    }
  }
  teamsPages = { open: tabs.length, running };
  renderStatus();
}

async function refreshStatus() {
  const [session, local] = await Promise.all([
    chrome.storage.session.get([STATUS_KEY, QUEUE_KEY]),
    chrome.storage.local.get([INSTANCE_KEY, MAIL_DETAILS_KEY, TEAMS_CALL_KEY]),
  ]);
  lastStatus = session[STATUS_KEY] || null;
  mailWanted = local[MAIL_DETAILS_KEY] === true;
  teamsWanted = local[TEAMS_CALL_KEY] === true;
  if (lastStatus && Array.isArray(session[QUEUE_KEY])) lastStatus.queueLength = session[QUEUE_KEY].length;
  els.stInstance.querySelector('code').textContent = local[INSTANCE_KEY] || '(created on first send)';
  renderStatus();
}

// ---- wiring ----

els.form.addEventListener('submit', onSave);
els.test.addEventListener('click', onTest);
els.clear.addEventListener('click', onClear);
els.toggleToken.addEventListener('click', () => {
  const show = els.token.type === 'password';
  els.token.type = show ? 'text' : 'password';
  els.toggleToken.textContent = show ? 'Hide' : 'Show';
});
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'session' || (area === 'local' && (changes[INSTANCE_KEY] || changes[MAIL_DETAILS_KEY] || changes[TEAMS_CALL_KEY]))) {
    refreshStatus().catch(() => {});
  }
  if (area === 'local' && changes[SETTINGS_KEY]) refreshConfig().catch(() => {});
});
// The pairing file is re-read now and then: the daemon may rewrite it while this page is open.
setInterval(() => {
  renderStatus();
  refreshConfig().catch(() => {});
  refreshTeamsPages().catch(() => {});
}, 5000);

loadSettings().then(fillForm);
refreshConfig().catch(() => {});
refreshStatus().catch(() => {});
refreshTeamsPages().catch(() => {});
