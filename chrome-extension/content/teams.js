// Content script for Microsoft Teams on the web (the browser tab and the installed app): tells the service worker whether the page is
// IN A CALL and, when the page shows it, the NAME of the meeting. It never reads or sends the chat messages, the names of the people,
// the roster, the shared content or anything else of the call.
//
// This is a classic script (a content script cannot be an ES module). The extraction lives in one object, exposed as
// globalThis.__kiplyTeams, so the Node unit tests can load this very file and run it against a fake document.
//
// Why it exists: during a call the Teams window keeps the title of the section the user was in ("Calendar | Microsoft Teams"), so
// nothing outside the page says that a call is going on or how the meeting is called. Both facts are in the page:
//   * a call has a hang-up button (data-tid="hangup-main-btn"): present for the whole call, absent on the join screen, in the chat
//     and in the calendar. The data-tid values are the app's own identifiers, the same in every language of the interface;
//   * the meeting name appears once, in the meeting chat, as a system message "<person> named the meeting <name>." (the sentence is
//     translated, so it is not matched by its words): it is the only system message made of a person chip, some text and one plain
//     highlighted span, and that span is the name. The chat is only in the page while its panel is open; a name seen once is kept
//     for the rest of the call.
// Teams' real markup is not documented and changes without notice: every check fails safe (nothing found: the call is reported
// without a name, or not at all).
(function (root) {
  'use strict';

  const HANGUP = '[data-tid="hangup-main-btn"], #hangup-button';
  const SYSTEM_MESSAGE_BODY = '[data-tid="control-message-renderer"] [data-message-content]';
  const PERSON_CHIP = '[data-person-mri]';
  const NAME_MAX = 200;

  const text = (node) => String((node && node.textContent) || '').replace(/\s+/g, ' ').trim();

  /** True while the page shows the controls of a call in progress. */
  function inCall(doc) {
    return doc.querySelector(HANGUP) !== null;
  }

  /**
   * The meeting name the meeting chat announces, or null. Of every system message only its structure is looked at: a person chip
   * (the one who named it), then text, then plain highlighted spans that are not inside a chip. The newest such message wins (a
   * meeting renamed during the call), and within it the last span (what the meeting was renamed TO).
   */
  function meetingName(doc) {
    let name = null;
    for (const body of doc.querySelectorAll(SYSTEM_MESSAGE_BODY)) {
      const chip = body.querySelector(PERSON_CHIP);
      if (!chip) continue;
      const plain = [...body.querySelectorAll('span')].filter((s) => s.children.length === 0 && text(s) && s.closest(PERSON_CHIP) === null);
      if (plain.length === 0) continue;
      const found = text(plain[plain.length - 1]).slice(0, NAME_MAX);
      if (found) name = found;
    }
    return name;
  }

  /** `{name}` while the page is in a call (name null when the page does not show it), else null. */
  function readCall(doc) {
    if (!inCall(doc)) return null;
    return { name: meetingName(doc) };
  }

  const api = { readCall, inCall, meetingName, NAME_MAX };
  root.__kiplyTeams = api;

  // ---- the live part: only inside a browser, only while the service worker wants the call ------------------------------------

  const inBrowser = typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.id && typeof document !== 'undefined';
  if (!inBrowser) return;
  // The service worker injects this file again into the Teams tabs that are open when the extension is installed or updated (Chrome
  // does not do it for pages that are already open). A page that already has a live copy keeps that one.
  if (root.__kiplyTeamsLive && root.__kiplyTeamsLive.alive()) return;
  const alive = () => typeof chrome !== 'undefined' && Boolean(chrome.runtime && chrome.runtime.id);
  root.__kiplyTeamsLive = { alive };

  const FLAG = 'teamsCall'; // lib/config.js TEAMS_CALL_KEY
  const THROTTLE_MS = 1500;
  const HEARTBEAT_MS = 30000; // lib/call.js CALL_STALE_S is six times this: a page that stops answering ends the call on the daemon's side
  const TITLE_MAX = 300;
  // One key per call: a random one for this page and a counter that grows each time a call starts, so that two meetings joined one
  // after the other are two meetings for the daemon even when the microphone never stops in between.
  const PAGE = Math.random().toString(36).slice(2, 12);
  let seq = 0;
  let enabled = false;
  let timer = null;
  let beat = null;
  let observer = null;
  let lastSignature = null;
  let held = null; // the name seen during this call (the chat panel may be closed later)
  let startTitle = null; // the page title when the call started (it names the chat a 1:1 call was started from)

  function send(call) {
    try {
      const sent = chrome.runtime.sendMessage({ type: 'kiply-call', call, page: location.origin });
      if (sent && typeof sent.catch === 'function') sent.catch(() => {});
    } catch {
      // the extension was reloaded or updated under this page: the new one injects a fresh copy
    }
  }

  function tick() {
    timer = null;
    if (!enabled) return;
    if (!alive()) {
      stop(); // an orphan left behind by an update of the extension: the fresh copy takes over
      return;
    }
    const call = readCall(document);
    if (call === null) {
      held = null;
      startTitle = null;
    } else {
      if (startTitle === null) {
        seq += 1;
        startTitle = String(document.title || '').slice(0, TITLE_MAX);
      }
      if (call.name) held = call.name;
      else call.name = held;
      call.key = `${PAGE}:${seq}`;
      call.title = startTitle;
    }
    const signature = JSON.stringify(call);
    if (signature === lastSignature) return;
    lastSignature = signature;
    send(call);
  }

  function schedule() {
    if (!enabled || timer !== null) return;
    timer = setTimeout(tick, THROTTLE_MS);
  }

  function heartbeat() {
    if (!enabled || lastSignature === null || lastSignature === 'null') return; // only a running call needs to say that it still runs
    if (!alive()) {
      stop();
      return;
    }
    send(JSON.parse(lastSignature));
  }

  function start() {
    if (enabled) return;
    enabled = true;
    lastSignature = null;
    held = null;
    startTitle = null;
    observer = new MutationObserver(schedule);
    observer.observe(document.documentElement, { subtree: true, childList: true });
    beat = setInterval(heartbeat, HEARTBEAT_MS);
    schedule();
  }

  function stop() {
    if (!enabled) return;
    enabled = false;
    if (observer) observer.disconnect();
    observer = null;
    if (timer !== null) clearTimeout(timer);
    timer = null;
    if (beat !== null) clearInterval(beat);
    beat = null;
    lastSignature = null;
    held = null;
    startTitle = null;
  }

  // The options page asks every Teams tab whether the script is there: a tab that was open when the extension was updated has none
  // until it is reloaded or the extension injects it, and nothing else would say so.
  chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (msg && msg.type === 'kiply-ping') reply({ ok: true, enabled, inCall: lastSignature !== null && lastSignature !== 'null' });
  });

  const apply = (value) => (value === true ? start() : stop());
  chrome.storage.local.get(FLAG).then((got) => apply(got[FLAG])).catch(() => {});
  // The local area's own event, never chrome.storage.onChanged: that one would copy the changes of every storage area into this page.
  chrome.storage.local.onChanged.addListener((changes) => {
    if (changes[FLAG]) apply(changes[FLAG].newValue);
  });
})(globalThis);
