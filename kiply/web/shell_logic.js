// Pure helpers of the app shell, kept apart from app.js (which boots the page on import) so they can be unit tested.

/** `#nonce=<token>` as written by `kiply open` (secrets.token_urlsafe), nothing else. */
export const NONCE_RE = /^#nonce=([A-Za-z0-9_-]{8,128})$/;

/** The one-time nonce in a location hash, or null. */
export function nonceFromHash(hash) {
  const m = NONCE_RE.exec(String(hash || ''));
  return m ? m[1] : null;
}

/** `#/rules?x=1` -> {id: 'rules', params: {x: '1', sub: []}}; an empty hash is the timeline. */
export function parseHash(hash = '') {
  const raw = String(hash).replace(/^#\/?/, '');
  const [pathPart, queryPart = ''] = raw.split('?');
  const segments = pathPart.split('/').filter(Boolean);
  const params = Object.fromEntries(new URLSearchParams(queryPart));
  params.sub = segments.slice(1);
  return { id: segments[0] || 'timeline', params };
}

/** The state shown by the header chip. Colour is never the only carrier: the chip always prints the state. */
export function trackerState(status, err) {
  if (!status) return err ? 'offline' : 'connecting';
  if (err) return 'offline';
  const t = status.tracker || {};
  const now = status.now ?? Date.now() / 1000;
  if (status.paused_until && status.paused_until > now) return 'paused';
  if (t.locked) return 'locked';
  if (t.idle) return 'idle';
  if (!t.window_source || !t.window_source.connected) return 'offline';
  return 'tracking';
}

const NON_TEXT_INPUT = new Set(['checkbox', 'radio', 'button', 'submit', 'reset', 'image', 'file', 'color']);

/**
 * True when a key press is typing into a field, so the global shortcuts (a, t, g, ?, arrows) must stay out of the way.
 * Checkboxes, radio buttons and buttons are NOT text entry: after ticking a row in Assign the focus sits on its
 * checkbox and `a` ("assign the selection") has to work from there.
 */
export function isTypingTarget(t) {
  if (!t || !t.tagName) return false;
  const tag = String(t.tagName).toUpperCase();
  if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (tag === 'INPUT') return !NON_TEXT_INPUT.has(String(t.type || 'text').toLowerCase());
  return t.isContentEditable === true;
}

const WEEKDAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/**
 * "Paused until 14:30" for a pause that ends today, "Paused until tomorrow 00:00" or "Paused until Sat 5 Dec 00:00" when it
 * ends on another day. A bare "until 00:00" (what "Pause until tomorrow" produces) reads as a time that already passed.
 * With `reason` "schedule" (the daemon's `pause_reason`: outside the tracking schedule) it reads "Outside schedule until 08:00".
 */
export function pausedUntilText(untilTs, nowTs = Date.now() / 1000, reason = null) {
  const head = reason === 'schedule' ? 'Outside schedule' : 'Paused';
  const until = new Date(Number(untilTs) * 1000);
  if (Number.isNaN(until.getTime())) return head;
  const pad = (n) => String(n).padStart(2, '0');
  const clock = `${pad(until.getHours())}:${pad(until.getMinutes())}`;
  const midnight = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const days = Math.round((midnight(until) - midnight(new Date(Number(nowTs) * 1000))) / 86_400_000);
  if (days <= 0) return `${head} until ${clock}`;
  if (days === 1) return `${head} until tomorrow ${clock}`;
  return `${head} until ${WEEKDAYS[until.getDay()]} ${until.getDate()} ${MONTHS[until.getMonth()]} ${clock}`;
}

/** A pause the user can end: the tracking schedule is not a pause that "Resume" lifts (only Settings changes it). */
export function canResume(status) {
  return trackerState(status, null) === 'paused' && status.pause_reason !== 'schedule';
}
