// Content script for Gmail: reads the RECIPIENTS (To and Cc, as addresses) of the message that is open and tells the service worker
// when they change. The subject is not read here: Gmail puts it in the page title ("<subject> - <address> - Gmail"), which the daemon
// already has. It never reads or sends the body, the sender, the attachments or the message list.
//
// This is a classic script (a content script cannot be an ES module). The extraction is exposed as globalThis.__kiplyGmail, so the
// tests can run this very file against a page.
//
// It stays silent unless the daemon asked for the details (chrome.storage.local `mailDetails`, written by the service worker from the
// daemon's answers; absent = off). Gmail's markup is not documented; the hooks below are the ones long-lived open-source Gmail tools
// use (gmail.js, InboxSDK): the subject heading `h2.hP` of an open conversation and the recipients line `.hb` of each expanded message,
// whose people carry their address in an `email` attribute. Anything else fails closed: no visible subject heading, no recipients line
// or no well-formed address means nothing is reported, never a guess.
(function (root) {
  'use strict';

  const ADDRESS = /^[^\s@<>"',;:()[\]\\]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}$/;
  const MAX_RECIPIENTS = 20;
  const SCAN_MAX = 200;

  function visible(el) {
    if (!el) return false;
    if (typeof el.getClientRects !== 'function') return true;
    const rects = el.getClientRects();
    return rects.length > 0 && !(rects[0].width <= 2 && rects[0].height <= 2);
  }

  /** The sender of a message is never a recipient: Gmail marks it `.gD` and puts it in the heading `h3.iw`. */
  function isSender(el) {
    for (let cur = el; cur; cur = cur.parentElement) {
      const cls = cur.classList;
      if (cls && cls.contains('gD')) return true;
      if (String(cur.tagName).toLowerCase() === 'h3' && cls && cls.contains('iw')) return true;
      if (cls && cls.contains('hb')) return false;
    }
    return false;
  }

  /** The body of a message (`.ii` / `.a3s`): what the sender wrote is never looked at, even if it copies Gmail's markup. */
  function insideBody(el) {
    for (let cur = el; cur; cur = cur.parentElement) {
      const cls = cur.classList;
      if (cls && (cls.contains('a3s') || cls.contains('ii'))) return true;
    }
    return false;
  }

  /**
   * What the page shows: `{mail: {subject: null, to: [...]} | null, how: {subject, to}}`. A conversation is open when its subject heading
   * is visible; the message being read is the last expanded one, whose recipients line is the last visible `.hb`.
   */
  function readMessage(doc) {
    const none = { mail: null, how: { subject: null, to: null } };
    try {
      const heading = Array.from(doc.querySelectorAll('h2.hP')).slice(0, 20).find((h) => visible(h) && !insideBody(h));
      if (!heading) return none;
      const lines = Array.from(doc.querySelectorAll('.hb')).slice(0, SCAN_MAX).filter((l) => visible(l) && !insideBody(l));
      const line = lines[lines.length - 1];
      if (!line) return none;
      const to = [];
      for (const el of Array.from(line.querySelectorAll('[email]')).slice(0, SCAN_MAX)) {
        if (isSender(el)) continue;
        const address = String(el.getAttribute('email') || '').trim().toLowerCase();
        if (ADDRESS.test(address) && !to.includes(address)) to.push(address);
        if (to.length === MAX_RECIPIENTS) break;
      }
      if (to.length === 0) return none;
      return { mail: { subject: null, to }, how: { subject: null, to: 'gmail-hb' } };
    } catch {
      return none;
    }
  }

  root.__kiplyGmail = { readMessage };

  // ---- the live part: only inside a browser, only while the service worker wants the details --------------------------------

  const inBrowser = typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.id && typeof document !== 'undefined';
  if (!inBrowser) return;
  // The service worker injects this file again into the Gmail tabs that are open when the extension is installed or updated. A page
  // that already has a live copy keeps that one.
  if (root.__kiplyGmailLive && root.__kiplyGmailLive.alive()) return;
  const alive = () => typeof chrome !== 'undefined' && Boolean(chrome.runtime && chrome.runtime.id);
  root.__kiplyGmailLive = { alive };

  const FLAG = 'mailDetails'; // lib/config.js MAIL_DETAILS_KEY
  const THROTTLE_MS = 1500;
  let enabled = false;
  let timer = null;
  let lastSignature = null;
  let observer = null;

  // Gmail names the open conversation in the fragment: it is part of the page (lib/mail.js pageKey), it never leaves the extension.
  const pageOf = () => location.origin + location.pathname + location.hash;

  function send(mail, how) {
    try {
      const sent = chrome.runtime.sendMessage({ type: 'kiply-mail', mail, how, page: pageOf() });
      if (sent && typeof sent.catch === 'function') sent.catch(() => {});
    } catch {
      // the extension was reloaded or updated under this page: the new one injects a fresh copy
    }
  }

  function tick() {
    timer = null;
    if (!enabled) return;
    if (!alive()) {
      stop();
      return;
    }
    if (document.visibilityState !== 'visible') return;
    const { mail, how } = readMessage(document);
    const signature = JSON.stringify([pageOf(), mail]);
    if (signature === lastSignature) return;
    lastSignature = signature;
    send(mail, how);
  }

  function schedule() {
    if (!enabled || timer !== null) return;
    timer = setTimeout(tick, THROTTLE_MS);
  }

  function start() {
    if (enabled) return;
    enabled = true;
    lastSignature = null;
    observer = new MutationObserver(schedule);
    observer.observe(document.documentElement, { subtree: true, childList: true });
    schedule();
  }

  function stop() {
    if (!enabled) return;
    enabled = false;
    if (observer) observer.disconnect();
    observer = null;
    if (timer !== null) clearTimeout(timer);
    timer = null;
    lastSignature = null;
  }

  const apply = (value) => (value === true ? start() : stop());
  chrome.storage.local.get(FLAG).then((got) => apply(got[FLAG])).catch(() => {});
  // The local area's own event, never chrome.storage.onChanged: that one would copy the changes of every storage area into this page.
  chrome.storage.local.onChanged.addListener((changes) => {
    if (changes[FLAG]) apply(changes[FLAG].newValue);
  });
  window.addEventListener('hashchange', schedule);
  document.addEventListener('visibilitychange', schedule);
  window.addEventListener('focus', schedule);
})(globalThis);
