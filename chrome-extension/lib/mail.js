// The mail message a tab reports (subject and recipients) and how it is attached to a tab of the ingest payload.
// Pure functions (no chrome.* access), unit-tested with plain Node. The page side is content/outlook.js (Outlook on the
// web: subject and recipients) and content/gmail.js (Gmail: the recipients; its subject is in the page title).
//
// Privacy: this is the one place where text of a web page other than its title is sent to the daemon. It is sent only
//   * for the ACTIVE tab of a window, on a mail host (MAIL_HOSTS, the same hosts as the manifest's content scripts),
//   * while the daemon's last answer said it wants them (Kiply Settings > Tracking > "Record the subject and recipients
//     of the mail I have open"; the daemon drops them anyway when that is off),
//   * never from a private window (sanitizeTab returns before it gets here) and never the body or the sender.

import { MAX_TITLE_CHARS } from './config.js';

// Keep in step with manifest.json content_scripts[0].matches and kiply/enrich/browser.py OUTLOOK_DOMAINS.
export const OUTLOOK_HOSTS = Object.freeze([
  'outlook.office.com',
  'outlook.office365.com',
  'outlook.live.com',
  'outlook.cloud.microsoft',
  'outlook.office.us',
  'outlook.office365.us',
  'outlook.com',
]);

// Keep in step with manifest.json (content/gmail.js) and kiply/enrich/browser.py GMAIL_DOMAINS.
export const GMAIL_HOSTS = Object.freeze(['mail.google.com']);
export const MAIL_HOSTS = Object.freeze([...OUTLOOK_HOSTS, ...GMAIL_HOSTS]);

export const MAX_RECIPIENTS = 5;
export const MAX_RECIPIENT_NAME = 80; // Outlook's reading pane shows recipients by display name: the address only appears on hover
// bidi controls and zero-width characters are dropped (a subject must not be able to reorder what the UI shows); control characters
// and line breaks become spaces
const INVISIBLE = /[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]/g;
const LINE_BREAKS = /[\u0000-\u001f\u007f-\u009f\u2028\u2029]+/g;
const ADDRESS = /^[^\s@<>"',;:()[\]\\]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}$/;

function httpsHost(raw) {
  try {
    const u = new URL(raw);
    return u.protocol === 'https:' ? u.hostname.toLowerCase() : null;
  } catch {
    return null;
  }
}

/** True for an https page on an Outlook-on-the-web host (or a subdomain of one). */
export function isOutlookUrl(raw) {
  const host = httpsHost(raw);
  return host !== null && OUTLOOK_HOSTS.some((h) => host === h || host.endsWith(`.${h}`));
}

/** True for an https Gmail page (that exact host: no other Google site is a mail page). */
export function isGmailUrl(raw) {
  const host = httpsHost(raw);
  return host !== null && GMAIL_HOSTS.includes(host);
}

/** True for a page whose open message the extension may report: Outlook on the web or Gmail. */
export function isMailUrl(raw) {
  return isOutlookUrl(raw) || isGmailUrl(raw);
}

/**
 * The page a message belongs to: origin and path, without query or fragment. null for anything that is not a URL. Gmail keeps
 * every view under one path and names the open conversation in the fragment (#inbox/<id>), so there the fragment is part of
 * the page: what was read in one conversation is never attached once another view is open. The key stays in the extension.
 */
export function pageKey(raw) {
  try {
    const u = new URL(raw);
    return u.origin + u.pathname + (isGmailUrl(raw) ? u.hash : '');
  } catch {
    return null;
  }
}

/**
 * What a page reported, reduced to `{subject: string|null, to: string[]}` or null when it holds neither. The subject is one
 * line of at most MAX_TITLE_CHARS characters; a recipient is a bare e-mail address (lower-cased) or a display name (one line, at most
 * MAX_RECIPIENT_NAME characters), listed once, at most MAX_RECIPIENTS. Text with an "@" that is not a bare address ("Bob <bob@x.org>")
 * and text with angle brackets, quotes or semicolons are dropped, so something that merely sits near the recipients cannot slip in.
 */
export function cleanMail(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const oneLine = (v) => v.replace(INVISIBLE, '').replace(LINE_BREAKS, ' ').replace(/\s+/g, ' ').trim();
  const subject = typeof raw.subject === 'string' ? oneLine(raw.subject).slice(0, MAX_TITLE_CHARS) : '';
  const to = [];
  const seen = new Set();
  for (const value of Array.isArray(raw.to) ? raw.to.slice(0, 40) : []) {
    let recipient = typeof value === 'string' ? oneLine(value) : '';
    if (!recipient || recipient.length > 254) continue;
    if (recipient.includes('@')) {
      recipient = recipient.toLowerCase();
      if (!ADDRESS.test(recipient)) continue;
    } else if (recipient.length > MAX_RECIPIENT_NAME || /[<>";]/.test(recipient)) {
      continue;
    }
    if (seen.has(recipient.toLowerCase())) continue;
    seen.add(recipient.toLowerCase());
    to.push(recipient);
    if (to.length === MAX_RECIPIENTS) break;
  }
  if (!subject && to.length === 0) return null;
  return { subject: subject || null, to };
}

/**
 * The message to put on a payload tab, or null. `entry` is what the tab's content script last reported (`{subject, to, href}`):
 * it counts only for the active tab, only on a mail page, and only while the tab still shows the page it was read on
 * (after a navigation the old subject is never attached to the new page).
 */
export function mailFor(tab, sanitizedUrl, entry) {
  if (!entry || !tab.active || !sanitizedUrl || !isMailUrl(sanitizedUrl)) return null;
  const here = pageKey(tab.url || tab.pendingUrl || '');
  if (here === null || entry.href !== here) return null;
  return cleanMail(entry);
}

/** One line about the mail message feature: off, waiting for a page, or what the last read found (names only, no text). */
export function mailLine(wanted, mail, now = Date.now() / 1000) {
  if (!wanted) return 'Off (Kiply > Settings > Tracking, or the daemon has not answered yet): nothing is read from Outlook or Gmail.';
  if (!mail) return 'On. Open Outlook or Gmail on the web and select a message.';
  const at = Math.max(0, Math.round(now - mail.ts));
  const when = at < 90 ? `${at} s ago` : `${Math.round(at / 60)} min ago`;
  const site = mail.site === 'gmail' ? ' in Gmail' : mail.site === 'outlook' ? ' in Outlook' : '';
  if (!mail.subject && !mail.recipients) {
    return `On. Last read${site} ${when}: no subject or recipients found on the page (the page may not show a message, or its markup is not recognised).`;
  }
  // Gmail's subject is not read from the page: the daemon takes it from the page title
  const subject = mail.subject ? `subject found${mail.subjectHow ? ` (${mail.subjectHow})` : ''}` : mail.site === 'gmail' ? 'subject from the page title' : 'no subject';
  const to = mail.recipients ? `${mail.recipients} recipient${mail.recipients === 1 ? '' : 's'}${mail.toHow ? ` (${mail.toHow})` : ''}` : 'no recipients';
  return `On. Last read${site} ${when}: ${subject}, ${to}.`;
}
