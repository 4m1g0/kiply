// The Teams call a tab reports (that it is in a call and, when the page shows it, the meeting name) and how it is attached to a tab of
// the ingest payload. Pure functions (no chrome.* access), unit-tested with plain Node. The page side is content/teams.js.
//
// Privacy: besides titles, this is text of a web page that is sent to the daemon, so it is as narrow as possible:
//   * only a Teams host (TEAMS_HOSTS, the same hosts as the manifest's content script) and never a private window (sanitizeTab returns
//     before it gets here);
//   * only while the daemon's last answer said it wants it (it does while meetings are enabled in Kiply: `meetings.enabled`);
//   * only "this tab is in a call" and one line of text, the meeting name; never chat messages, people, roster or content.

import { MAX_TITLE_CHARS } from './config.js';

// Keep in step with manifest.json content_scripts[1].matches and kiply/enrich/browser.py TEAMS_DOMAINS.
export const TEAMS_HOSTS = Object.freeze(['teams.microsoft.com', 'teams.cloud.microsoft', 'teams.live.com']);

// A call is reported again every 30 s (content/teams.js HEARTBEAT_MS). A report older than this is a page that stopped answering (a
// discarded or crashed tab): the call counts as over instead of staying open for ever.
export const CALL_STALE_S = 180;

const INVISIBLE = /[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]/g;
const LINE_BREAKS = /[\u0000-\u001f\u007f-\u009f\u2028\u2029]+/g;

/** True for an https page on a Teams host (or a subdomain of one). */
export function isTeamsUrl(raw) {
  let u;
  try {
    u = new URL(raw);
  } catch {
    return false;
  }
  if (u.protocol !== 'https:') return false;
  const host = u.hostname.toLowerCase();
  return TEAMS_HOSTS.some((h) => host === h || host.endsWith(`.${h}`));
}

/** The origin of a URL, or null for anything that is not a URL. */
export function originOf(raw) {
  try {
    return new URL(raw).origin;
  } catch {
    return null;
  }
}

const CALL_KEY = /^[A-Za-z0-9]{1,40}:[0-9]{1,9}$/;

/**
 * What a page reported, reduced to `{name, key, title}` or null (not in a call). `name` is the meeting name the page shows, `key` tells
 * one call of the page from the next (`<random>:<counter>`), `title` is the page title when the call started (it names the chat a
 * 1:1 call was started from). Text is one line of at most MAX_TITLE_CHARS characters with bidi controls and zero-width characters
 * removed; a missing or malformed field is null.
 */
export function cleanCall(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const oneLine = (v) => (typeof v === 'string' ? v.replace(INVISIBLE, '').replace(LINE_BREAKS, ' ').replace(/\s+/g, ' ').trim().slice(0, MAX_TITLE_CHARS) : '');
  const key = typeof raw.key === 'string' && CALL_KEY.test(raw.key) ? raw.key : null;
  return { name: oneLine(raw.name) || null, key, title: oneLine(raw.title) || null };
}

/**
 * The call to put on a payload tab, or null. `entry` is what the tab's content script last reported (`{name, origin}`; the worker
 * drops entries older than CALL_STALE_S before they get here): it counts only on a Teams page and only while the tab still shows the
 * origin it was read on.
 */
export function callFor(tab, sanitizedUrl, entry) {
  if (!entry || !sanitizedUrl || !isTeamsUrl(sanitizedUrl)) return null;
  const here = originOf(tab.url || tab.pendingUrl || '');
  if (here === null || entry.origin !== here) return null;
  return cleanCall(entry);
}

/**
 * One line about the Teams call feature for the options page: off, waiting, or what the last report said (no text). `pages` is
 * `{open, running}`: how many Teams tabs are open and how many of them answered the script's ping. A tab that was open when the
 * extension was updated has no script until it is reloaded, and then a call in it is never reported.
 */
export function teamsLine(wanted, teams, now = Date.now() / 1000, pages = null) {
  if (!wanted) return 'Off (the daemon has not answered yet, or meetings are disabled in Kiply): nothing is read from Teams.';
  const missing = pages && pages.open > pages.running ? pages.open - pages.running : 0;
  const reload = missing ? ` ${missing} Teams tab${missing === 1 ? ' is' : 's are'} open without the script: reload ${missing === 1 ? 'it' : 'them'} (the extension was updated after ${missing === 1 ? 'it' : 'they'} loaded).` : '';
  if (!teams) return `On. Open Teams on the web (or the Teams app); a call is recognised while you are in it.${reload}`;
  const at = Math.max(0, Math.round(now - teams.ts));
  const when = at < 90 ? `${at} s ago` : `${Math.round(at / 60)} min ago`;
  if (!teams.call) return `On. Last report ${when}: not in a call.${reload}`;
  return `On. Last report ${when}: in a call, ${teams.named ? 'meeting name found' : 'no meeting name on the page (open the meeting chat once to read it)'}.${reload}`;
}
