# Kiply browser collector (Chrome, Manifest V3)

Part of Kiply. This extension tells the local Kiply daemon which Chrome windows and tabs are
open, which tab is active and which window has OS focus. The daemon joins that with the focused
GNOME window to work out *which website, chat or PWA you were working in*. Nothing leaves your
computer: the only network traffic is HTTP to the daemon on `127.0.0.1` (or `localhost`) and the
extension refuses to talk to anything else.

The wire format is `POST /api/ingest/browser` in `docs/CONTRACT-ingest.md` (the contract is the single
source of truth; this README only describes how the extension implements it).

## Install (about one minute, nothing to paste)

1. Run `./install.sh` (once). It copies the extension to `~/.local/share/kiply-app/chrome-extension`,
   starts the daemon and records that directory in the daemon's config. It also makes `pairing.json` there a
   symbolic link to the daemon's `extension.json` (the daemon itself never writes into this directory).
2. In Chrome open `chrome://extensions`, switch on **Developer mode** (top right), click **Load unpacked**
   and select `~/.local/share/kiply-app/chrome-extension`.
   * The extension id is always `debanjbhijimpnbnpdjaenfkjpjajfpe` because the public key is pinned in
     `manifest.json`.
   * Load the *installed* directory, not the one in the source checkout: the daemon only knows the
     installed one. (A checkout works too, but then you have to paste the URL and token, see
     "Manual override".)
3. That is all. The extension reads the pairing file, sends its first sample within a few seconds and the
   options page does not even open. Open it (click the toolbar icon) to see which source is active and the
   live state.
4. Optional: pin the toolbar icon (the white K on blue, see "Icons" below). Its badge tells you when something is wrong:

   | Badge | Meaning |
   |---|---|
   | (none) | the daemon accepts samples (the tooltip says when the daemon is paused, or outside the tracking schedule and until when) |
   | `!` red | no pairing file and no manual token; the pairing file or the manual URL is invalid; the token was rejected (HTTP 401); or the daemon is unreachable (samples are queued and replayed) |
   | `!` orange | the daemon rejected a sample with another 4xx (that sample is dropped) |

   The options page tells these apart (State, Last error) and shows the queue length and the instance id.

Use one extension install per Chrome profile (Teams and Outlook run as PWAs inside your normal
profile, so usually one is enough). Give each profile its own **label** if you report several to the same
daemon; every profile also gets its own random `instance` UUID.

> Unpacked extensions need Developer mode to stay enabled in current Chrome (Chrome 138+ disables
> unpacked extensions when Developer mode is off). Keep it on.

## Pairing without paste

The daemon writes `{"url": "http://127.0.0.1:8731", "token": "<64 hex>"}` to `extension.json` in its config
directory (mode 0600, atomically, on every start; docs/CONTRACT-ingest.md) and `install.sh` makes `pairing.json`
inside the installed extension directory a symbolic link to it. An extension cannot read arbitrary files, but it
can read its own directory (Chrome follows the link, checked on Chrome 156), so:

* **Before every send** the service worker reads it with
  `fetch(chrome.runtime.getURL('pairing.json'), {cache: 'no-store'})`. A rewritten file (daemon restart,
  `kiply rotate-tokens`) is therefore used by the very next send, with no reload and no cache.
* **After a 401** it reads the file once more straight away; if the token changed, it resends at once (one 401,
  no waiting for the back-off). If the file is unchanged the sample stays queued and every later retry (2, 4, 8,
  then every 15 s, and the 30 s heartbeat) reads the file again, so a token fixed later is picked up by itself.
* **Loopback pinning on the file:** the URL must be exactly `http://127.0.0.1[:port]` or
  `http://localhost[:port]` (no https, no other host, not even `127.0.0.2`, no credentials, path, query or
  fragment) and the token exactly 64 hex characters. Anything else is refused: nothing is sent or queued,
  the badge is red and the options page says `Invalid: <reason>` (never the token).
* A pairing file that appears after the extension started (the daemon was not running yet) is noticed at the next
  event or heartbeat, within 30 s.
* Web pages cannot read `pairing.json`: the manifest has no `web_accessible_resources`. The file is in
  `.gitignore` (`chrome-extension/.gitignore`) and never part of an artefact built with `tools/pack_extension.py`
  (an allowlist, not an exclusion list; a unit test plants the file in several places and checks it never gets in).
  The installer's own copy of the extension also leaves it out of the source and keeps the installed one across
  updates.

### Manual override

The options page keeps a **Manual override** (URL + token). It exists for a checkout that is not the installed
directory, a second daemon on another port, or a missing pairing file. Rules:

* A token saved there **takes precedence** over the pairing file, and the pairing file is not even read while it is
  set. A custom URL without a token does not hide the pairing file (the daemon knows its own port).
* The URL must pass the same loopback pinning; the options page refuses to save anything else.
* **Clear override** removes URL and token (label and privacy switches stay) and goes back to the pairing file.
* The options page shows the active source (`Pairing file (url)`, `Manual override (url)` or `None`), whether the
  pairing file was found, and *Test connection* uses the pairing file when the token field is empty.

## Options

| Option | Default | Effect |
|---|---|---|
| Daemon URL (override) | `http://127.0.0.1:8731` | Only used together with a manual token. Only `http://127.0.0.1[:port]` and `http://localhost[:port]` are accepted. |
| Token (override) | empty | Empty: the pairing file is used. Otherwise sent as `X-Kiply-Token`. Stored in `chrome.storage.local` (not synced to your Google account). |
| Label | empty | Free text, sent as `label` (or `null`). Applies to both sources. |
| Send query strings and fragments | off | Off: only `origin + path` is sent. |
| Track incognito windows | off | Off: incognito windows are sent without URL and title. Only relevant if you also enabled *Allow in Incognito* for the extension in `chrome://extensions`; otherwise Chrome hides incognito windows from the extension entirely and they simply do not appear. |

## What is sent and what is not

One sample is the full browser state (all windows and their tabs); see the contract for the exact JSON.

| Situation | `url` | `title` |
|---|---|---|
| `http://` / `https://` page | `origin + pathname`; query, fragment and `user:pass@` removed (query + fragment kept only if "Send query strings" is on; credentials are never sent) | as is, cut at 300 characters |
| `file://` | `file:///` + file name only (query dropped) | as is, except `null` for directory listings (Chrome titles those "Index of /full/path") |
| `chrome://`, `chrome-extension://`, `devtools://`, `about:`, `view-source:`, `data:`, `blob:`, `javascript:` and every other non-http(s)/non-file scheme | `null` | `null` |
| Tab that has not committed a URL yet (new tab) | `null` (the target `pendingUrl` is used when there is one) | `null` |
| Any tab in an incognito window while "Track incognito" is off | `null` | `null` |

### Gmail message (recipients)

On Gmail pages only (`https://mail.google.com`; the second entry of `content_scripts`) the content script
`content/gmail.js` reads **the recipients** (To and Cc, bare addresses) of the open conversation's last visible message,
under the same switch and with the same rules as the Outlook one: off until the daemon asks for it, never in private
windows, attached only to the active tab while it still shows the conversation it was read on (for Gmail the page
includes the URL fragment, which names the conversation; the fragment is never sent to the daemon), and nothing at all
when the page shows no conversation. It reports no subject: Gmail's page title already names it
(`<subject> - <address> - Gmail`), and the daemon reads it from there. It never reads the body (`.a3s`, `.ii` and
everything in them), the sender (`.gD`, `h3.iw`), the attachments or the message list. The selectors (`h2.hP` for the
open conversation, `.hb [email]` for the recipients line) come from Gmail's markup, which is not documented and can
change: when they find nothing the daemon records the subject of the page title only. `test/test_gmail_content.py` has
the page shapes the script is tested against and `test/test_gmail_e2e.py` runs it end to end against a fake page.

### Teams call (in a call, and the meeting name)

During a call the Teams window keeps the title of the section you were in ("Calendar | Microsoft Teams"), so nothing outside the
page says that a call is going on or how the meeting is called. On Teams pages only (`teams.microsoft.com`,
`teams.cloud.microsoft`, `teams.live.com`; the third entry of `content_scripts` in the manifest) the content script
`content/teams.js` reports two things: **whether the page is in a call** (the call's hang-up button is there) and **the meeting name**.
The tab then carries `"call": {"name": "...", "key": "...", "title": "..."}` in the sample (see the contract) and the daemon records a
meeting with no help from the microphone or the speaker. `key` changes with every new call of the page, so two meetings back to back
are two meetings; `title` is the page title when the call started, which names a 1:1 call after the chat it was started from. It never reads the chat messages, the people, the roster or the shared content, and it never runs in private windows.

The name is the one Teams announces in the meeting chat ("<person> named the meeting <name>."). The sentence is translated, so
it is found by structure (the system message with a person chip, text and a highlighted span) and works in any language of the
interface. It is in the page only **while the chat panel is open**: the name is kept for the rest of the call once seen, and a call
whose chat was never opened is named after the page's title when that carries it (`Calendar | <meeting> | Microsoft Teams`, which Teams uses while a meeting is on) and otherwise recorded as "Call" (open the meeting chat once to get the name).

Like the mail message it is **off until the daemon asks for it**: the daemon's answer to every sample says whether meetings are
enabled in Kiply (`teams_call`). On `true` the extension starts reading Teams pages; on `false`, on no answer or from an older
daemon it stops, reads nothing and forgets what it held. A running call is repeated every 30 s; a report older than three minutes
counts as no call (a tab that stopped answering). The options page, row **Teams call**, says whether it is on and what the last report
found (never text). `test/test_teams_content.py` has the page shapes the script is tested against (the structure of a real page with
the people and texts replaced); Teams' markup is not documented and changes without notice, so if the row says "no meeting name"
on a page that shows one, the identifiers in `content/teams.js` need adjusting.

### Outlook message (subject and recipients)

On Outlook-on-the-web pages only (`outlook.office.com`, `outlook.office365.com`, `outlook.live.com`,
`outlook.cloud.microsoft`, `outlook.office.us`, `outlook.office365.us`, `outlook.com`; the same hosts as
`content_scripts` in the manifest, which is why Chrome asks you to accept "read and change your data on" those sites
when this version is installed) a content script, `content/outlook.js`, reads the **subject and the
recipients** (addresses, or names when the page shows only names) of the message the page shows, read or being written, and tells the service worker when they change. The
active tab of that page then carries `"mail": {"subject", "to"}` in the sample (see the contract). It never reads the
message body (an element marked as the body is skipped together with everything in it), the sender, the attachments
or the message list, and it never runs in private windows.

It is **off until the daemon asks for it**: the daemon's answer to every sample says whether Kiply's setting
*Settings > Tracking > Record the subject and recipients of the mail I have open* is on (`mail_details`). On `true` the extension
starts reading Outlook and Gmail pages (the content scripts follow the flag `mailDetails` in `chrome.storage.local`, through
`chrome.storage.local.onChanged` only: the every-area `chrome.storage.onChanged` would copy the changes of the other storage areas
into the page); on
`false`, on no answer, or from an older daemon that does not say, it stops, reads nothing and forgets what it held
(`chrome.storage.session`). A message is attached only to the active tab, only
while the tab still shows the page it was read on, and a page that shows no message reports none.

Outlook's markup is not documented and was not available when this was written, so the page script tries a few
strategies in order and reports none when nothing matches (Kiply then records the section only): the compose form
(a subject box whose label says "subject" in one of a dozen languages and the "To" well next to it), then the heading of
the reading pane confirmed against the selected line of the message list, then, with no usable heading, the text of the
selected list line that is repeated outside the list in the largest type (the sender's name is repeated too, so it only counts
when it stands out), and finally an unconfirmed heading; the recipients come from the addresses of the "To" line of the header; otherwise
(the real Outlook shows recipients by name) from the persona chips after the "To" label, up to the "Cc" label: each chip's accessible name (`aria-label`), or its visible text when it has none (the visual copy is `aria-hidden` in the real page, which does not make it invisible); and only as a last resort from
the header's addresses after the first (the sender's). The options page, row **Mail message**, says whether the setting is on, when the last page was read, and
which strategies matched (names, never text). If it says no subject was found on a page that shows a message,
the strategies need to be adjusted to the markup: `content/outlook.js` has the selectors and
`test/test_outlook_content.py` the page shapes they are tested against. To see what a real page looks like, paste
`tools/outlook_probe.js` into the DevTools console of an Outlook tab that shows a message (Chrome asks you to type
"allow pasting" first), answer the two questions and read the output: it lists the structure around your subject and one
recipient (tags, roles, class names, type sizes) and replaces every text by its length; the subject, the recipient and any
`@` value are masked. Nothing is sent anywhere.

Without any typing, while the setting is on and a page shows no message or only part of one (no recipients, or a heading nothing confirms), the content script also keeps **a text-free outline of the page**
in the extension's own local storage (`chrome.storage.local`, key `outlookOutline`; at most one every 30 s, only the latest): the
tags, roles, class names and type sizes around the places a subject and recipients would be (the selected line of the message list, the
headings, the "To" lines, the large texts outside the list), with where addresses live **counted, never copied**. A text is only its
length, an attribute value is its length unless it is a generic interface name ("Message list") or a plain word, an id that is not a plain
word (a message id) is its length, the body of a message is not looked at, and the page is recorded by its first path segment only.
It is removed once a whole message is read and when the setting is turned off. It never leaves the browser profile: it is there so the
strategies can be adjusted to the real markup (`test/test_outlook_content.py` pins what it holds and what it never holds).

The daemon refuses a whole sample when one window has more than 100 tabs or there are more than 300 windows (and a
rejected sample is never retried), so the extension stays inside both bounds. A window with more than 100 tabs
is sent with 100: its active tab first, then audible tabs (a call in a background tab), then pinned tabs, then the
tabs nearest the active one; the tabs keep their own `index`. With more than 300 windows the focused window is kept
first, then windows that have tabs. Only the windows or tabs that do not fit are left out of the sample. The windows
that remain are sent sorted by `id`; `focused_window_id` (not the position in the list) says which one has focus.

A body of more than 900 KiB (the daemon's limit is 1 MiB) is shrunk before sending by `fitPayload`: first the
titles of background tabs are dropped, then their URLs; the active tab of each window stays whole. A sample that is
still over 1 MiB after that (roughly ten thousand tabs, an estimate that was not measured with real tabs) is
answered with 413 and dropped, because a 4xx is never retried. The daemon has a bound of its own that the extension
does not see: it stores every window of an accepted sample (up to 300) but at most 3000 tabs in all. Past that it
keeps every tab of the window named by `focused_window_id`, then the active, audible and pinned tabs of the other
windows, then background tabs in report order, so a window can be left without tabs. The answer is still 200.

The contract lists `chrome-extension://`, `devtools://` and `about:` explicitly; the extension applies
the same rule to all other non-web schemes (a superset), because only http(s) is "meaningful for tracking"
and e.g. `view-source:` would otherwise leak a query string.

Samples that are waiting in the retry queue are sanitised **before** they are stored, so the queue never
holds anything the daemon would not have received (with "Track incognito" on, incognito URLs are stored in
the queue like any other until they are delivered). Nothing is read from the browser, let alone queued, while
there is no valid configuration.

The queue holds tab titles and URLs, mail subjects and recipients and meeting names, so it lives in the
browser's memory only (`chrome.storage.session`): it is never written to the profile on disk, and only the
service worker and the options page can read it or hear about its changes (Chrome's default access level for
the session area, which the extension never changes; content scripts in the Outlook, Gmail and Teams pages
get neither the queue nor its changes). It is written only while a sample has to wait: a sample the daemon
takes at once is never stored. It survives a suspension of the service worker, but not a browser restart or
a reload or update of the extension; what it held then was at most 570 s old, and the next sample carries
the whole state again. A queue that a release before this one left in `chrome.storage.local` is moved into
memory (what is still young enough) and deleted on the worker's first start.

## How it works (Manifest V3 details)

* **No persistent background page.** The service worker is suspended after ~30 s of inactivity and every
  JavaScript variable is lost. All listeners are registered synchronously at the top level of
  `background.js`, so any tab/window event wakes the worker. State that must survive lives in storage:
  `chrome.storage.local` holds settings, the `instance` UUID and the two switches the daemon sets
  (`mailDetails`, `teamsCall`);
  `chrome.storage.session` holds the retry queue, the dirty flag, the last-sent signature, the back-off counters and the
  status shown in the options. The only in-memory state is the 1 s debounce timer and the retry timer,
  both pure optimisations (if the worker is killed first, the persisted dirty flag and the heartbeat alarm
  pick the work up).
* **Event-driven samples.** `tabs.onActivated/onCreated/onRemoved/onMoved/onAttached/onDetached/onReplaced`,
  `tabs.onUpdated` (when `audible` changed, and when `url`, `title` or `pinned` changed in the active tab of its
  window or in a tab that plays sound; background tabs change their titles all the time, with timers and unread
  counts, and those changes wait for the next heartbeat), `windows.onCreated/onRemoved/
  onFocusChanged/onBoundsChanged`. They are *throttled* to at most one sample per second (the first event
  starts a 1 s timer; later events inside it are merged), and an event whose resulting state equals the
  last sent state (resizes, favicon changes, focus flicker) sends nothing.
  The state is read after the timer, from `chrome.windows.getAll({populate: true, windowTypes: [normal,
  popup, app, devtools]})`, never from the event arguments, because Linux window managers can emit a
  transient "no window focused" between two Chrome windows.
* **Heartbeat every 30 s** with the full state, driven by `chrome.alarms` (`periodInMinutes: 0.5`). Chrome 120+
  allows a minimum period of 30 seconds for packed extensions (unpacked ones may go lower, which is why
  the manifest requires `minimum_chrome_version` 120 and the code never goes below 0.5). The alarm is created
  only if it does not exist yet: re-creating an alarm resets its schedule, and a worker that wakes up every
  20 s for tab events would otherwise push the heartbeat out forever. Chrome keeps the alarm across browser
  restarts (`persistAcrossSessions`), and the worker re-checks it on every start. Alarm firing can be a few
  seconds late; the daemon must treat the 30 s as nominal.
* **Reliable delivery** (the retry rules of docs/CONTRACT-ingest.md). A new sample is added to the queue in
  memory and the queue is POSTed oldest first; the queue is stored (`chrome.storage.session`) only when a sample
  has to wait, and while a backlog is replayed it is written after every delivery, so a worker stopped halfway
  never sends a sample twice:

  | Answer | What happens |
  |---|---|
  | 2xx | delivered; the answer's `paused_until` is shown in the options page and the toolbar tooltip |
  | **401** | kept and retried: the token is wrong or was rotated; with a pairing file it is re-read at once (see above) |
  | network error, timeout (8 s), **408**, **429**, **5xx** | kept and retried with back-off (2, 4, 8, then every 15 s; the heartbeat also forces an attempt) |
  | any other 4xx | the payload is wrong: dropped, **never retried** (state `rejected`, orange badge) |

  * The status is written right after every HTTP outcome, not once at the end of a drain, so it can never say
    "daemon unreachable" next to an empty queue.
  * The daemon rejects `ts` older than 10 minutes with `400 bad_ts`, so samples older than 570 s are dropped
    locally instead of costing a request each (the queue is also pruned when a new sample is added).
  * The queue is bounded to 300 samples **and** 3 MiB (oldest dropped first). While the daemon is down an
    unchanged state is coalesced: only the first and the latest of an unchanged period are kept, which is all
    the daemon needs ("state S from t1 to t3"). Replayed samples keep their original `ts`, in order.
  * A body larger than 900 KiB (many windows full of tabs) is shrunk by dropping title, then URL, of background tabs.
* **Permissions** (minimal): `tabs` (URL/title of tabs), `storage`, `alarms`, `scripting`; host permissions for
  `http://127.0.0.1/*` and `http://localhost/*` (the daemon) and for the Outlook, Gmail (`https://mail.google.com/*`) and
  Teams sites of `content_scripts` (nothing else). There is no `<all_urls>` and no optional host permission: the daemon
  URL is pinned to loopback in code as well. `scripting` and the Outlook/Gmail/Teams host permissions serve one purpose: Chrome does not run a manifest
  content script in a page that was already open when the extension was installed, updated or reloaded, so on
  `runtime.onInstalled` the service worker runs the content scripts in those tabs itself (`injectIntoOpenPages`; not in
  private or discarded tabs). A script that finds a live copy of itself in the page does nothing; the copy left by
  the previous version (its `chrome.runtime` is gone) stops at its next tick. Host permission is what lets the service worker call the
  daemon without CORS; the daemon sends no CORS headers (OPTIONS answers 405) and no preflight request is made
  (proved against a mock that refuses preflights, see Tests).
* `redirect: "error"` and `credentials: "omit"` on every request, so the token cannot be forwarded by a
  redirect; the token is only ever in the `X-Kiply-Token` header, never in a URL.

## Files

| File | Purpose |
|---|---|
| `manifest.json` | MV3 manifest, pinned `key` (public key only) |
| `background.js` | service worker: triggers, snapshot, queue, send |
| `lib/config.js` | constants, settings, loopback pinning, pairing file parsing/reading, config resolution |
| `lib/privacy.js` | pure functions: URL/tab/window sanitising, payload building, size fitting |
| `lib/queue.js` | pure functions: bounded + coalescing queue, stale pruning, signatures, back-off |
| `lib/mail.js` | pure functions: Outlook and Gmail hosts, cleaning the reported subject and recipients, attaching them to a tab, the options page line |
| `lib/call.js` | pure functions: Teams hosts, cleaning the reported call, attaching it to a tab, the options page line |
| `content/outlook.js` | content script of the Outlook pages (classic script, no imports): reads subject and recipients, reports changes |
| `content/gmail.js` | content script of the Gmail pages (classic script, no imports): reads the recipients of the open conversation, reports changes |
| `content/teams.js` | content script of the Teams pages (classic script, no imports): reports whether the page is in a call and the meeting name |
| `tools/outlook_probe.js` | console snippet that prints the structure of an Outlook page around a subject and a recipient, without any text |
| `options.html`, `options.css`, `options.js` | options page |
| `icons/`, `tools/make_icons.py` | the icons, generated (`python3 tools/make_icons.py` regenerates them), see "Icons" |
| `tools/pack_extension.py` | builds a zip from an allowlist (no `pairing.json`, no keys, no tests) |
| `.gitignore` | `pairing.json`, `*.pem`, build output |
| `test/` | unit + end-to-end tests (below) |

`pairing.json` is the only file added to this directory, and only as a link made by `install.sh`. It is runtime state, not part of the source.

### Icons

One icon for the extension and for the web page: a white **K** on a blue (`#1A56DB`, the Kiply blue) rounded
square, drawn at 16, 32, 48 and 128 px by `tools/make_icons.py` (standard library only, anti-aliased). The
manifest uses all four sizes for the extension and the toolbar action. The daemon serves the 16, 32 and 48 px
files from `kiply/web/` as the web page's tab icon, and a test fails if those three copies differ from `icons/`;
after regenerating, run `cp icons/icon16.png icons/icon32.png icons/icon48.png ../kiply/web/`. The desktop entry
uses the 128 px file.

### The signing key

`manifest.json` contains the **public** key only, which fixes the extension id. The matching private key is
not in this repository (`*.pem` is git-ignored) and is **not needed** to load the extension unpacked. It is only
needed to build a signed `.crx`. If you ever need one, generate a new pair
(`openssl genrsa -out key.pem 2048`, public part: `openssl rsa -in key.pem -pubout -outform DER | base64 -w0`),
replace `key` in the manifest and note that the extension id changes. The id derives from the key as
`sha256(DER)[:16]` with each nibble mapped to `a..p`; `test/run_e2e.py` re-derives it and compares it with the id
Chrome assigns.

## Tests

```
node --test chrome-extension/test/*.test.mjs                                   # logic + background.js with a fake chrome, no browser (Node >= 22)
python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_*.py'   # mock daemon strictness, packaging, gitignore, the content scripts on fixture pages, Outlook/Gmail/Teams end to end incl. "a Teams page's content-script world can neither read chrome.storage.session nor hear the retry queue" (headless Chrome)
python3 chrome-extension/test/run_e2e.py                    # end to end, about 6 min, needs /usr/bin/google-chrome
python3 chrome-extension/test/run_e2e.py --phases main,paired   # a subset (main, paired, daemon, app, incognito, restart)
python3 chrome-extension/test/mutation_check.py             # breaks a copy of the extension 19 ways and checks the tests notice (about 15 min with Chrome; --no-e2e: seconds)
python3 chrome-extension/test/screenshots.py --out /tmp/kiply-shots   # options page, light and dark
python3 chrome-extension/test/mock_ingest_server.py --port 8731 --token <64 hex> [--pairing-dir DIR]   # mock daemon for manual use
```

**The mock daemon is as strict as the real one will be**: no CORS headers on any answer, `OPTIONS` (and every other
method but GET/POST) answers 405, exactly one `Host` header equal to `127.0.0.1:<port>`/`localhost:<port>`,
`Content-Type: application/json` (415) and `Content-Length` (411) required, at most 1 MiB (413), token checked first
(401), the daemon's timestamp window (`server_now - 600 <= ts <= server_now + 5`), strict payload validation, answers
`{"ok": true, "server_ts", "paused_until"}`, and `GET /api/health` as in the contract (200 without a token, 401 with a
wrong one, `"authenticated": true` with the right one). The end-to-end run proves the extension works against it (no
preflight was ever needed) and that *Test connection* shows its answer.

`run_e2e.py` starts the real Chrome in `--headless=new` with a throw-away `--user-data-dir` (so it never hands off
to a running Chrome and never touches `~/.config/google-chrome`), in its own process group (only that group is ever
signalled), and talks CDP over `--remote-debugging-pipe` from plain Python. Branded Chrome >= 137 ignores
`--load-extension` (verified on 156: even with `--disable-features=DisableLoadExtensionCommandLineSwitch`), so the
extension is loaded with the CDP method `Extensions.loadUnpacked` (needs `--enable-unsafe-extension-debugging`).
It never uses the network except loopback. The extension is loaded from a temp copy of the runtime files, never
from the source tree, so a developer's `pairing.json` can not leak into a run. Set `KIPLY_EXT_DIR` to run the suite
against another copy and `KIPLY_FAIL_FAST=1` to stop a phase at its first failure (`test/mutation_check.py` sets
`KIPLY_FAIL_FAST` and runs the broken copy's own `test/run_e2e.py`, so it does not need `KIPLY_EXT_DIR`).

What the end-to-end run asserts (phase `main`): stable extension id; options page opens on install when there is
no pairing file; nothing sent while unconfigured; options validation incl. refusing every non-loopback URL, *Test
connection* (wrong token -> 401 message, right token -> OK with the health body, daemon down), *Save*; token header
on every request; strict contract validation of every sample; tab navigation, active-tab switch, in-tab navigation,
new/closed windows, popup; query/fragment stripping; `chrome://`, `view-source:`, extension pages -> null/null;
`file://` handling incl. directory listings; "send query strings" on/off; debounce of bursts; heartbeat period
(30 s); heartbeat and event wake-up after the service worker was force-stopped (CDP `ServiceWorker.stopWorker`); 5xx,
429 and 408 retried with the same `ts`; 4xx never retried; 401 keeps the sample and recovers after saving the token;
daemon down -> queue in `chrome.storage.session`, nothing of it in `chrome.storage.local` (also across a worker suspension) -> replay in `ts` order with original timestamps;
a background tab that navigates makes no sample of its own, the active one does;
a 700 s old sample is never sent; manual URLs and settings that are not pinned to loopback never produce a request;
no runtime errors reported by `chrome://extensions`. Phase `paired`: first sample with no configuration and no
options page; the options page names the source and never shows the token; *Test connection* via the pairing file;
a token rotated on the daemon is picked up after exactly one 401; a stale file keeps the sample queued until it is
fixed; seven kinds of invalid pairing file (127.0.0.2, remote host, https, path, credentials, short token, corrupt
JSON) send nothing to anyone; a missing file; the manual override wins and *Clear override* returns to the file;
a web page cannot fetch `pairing.json`. Phases `app` (PWA-like window is `type: app`), `incognito` (null/null by
default, real values when enabled, with *Allow in Incognito* switched on through `chrome://extensions`) and
`restart` (the queue is memory only: a sample queued before a browser restart is never written to the extension's storage on
disk and is not replayed after it; the instance id and the heartbeat alarm survive). Phase `daemon` repeats the pairing with the
**real** daemon (`kiply/server.py`, started from temp config/data dirs on a free port, no mock): it writes
`extension.json`, the staged `pairing.json` is a link to it as `install.sh` makes it, Chrome pairs without any paste, the tokens are rotated with `SIGHUP` while Chrome runs and the next
sample is accepted, and a daemon restart is survived with the queue replayed. It is skipped when the daemon does not
exist. `test_real_daemon.py` checks the same daemon without a browser (file mode, the extension's own parser run
with Node on the file the daemon wrote, headers real Chrome sends, health, `paused_until`, 401/400/415, no CORS; and the window
cases: 320 windows are cut by the extension to 300 with the focused one kept and accepted, the
focused window with the highest id of 120 is the one the daemon stores as focused, every window of such a sample is
stored, and the window and tab bounds of the extension, the API and the sessionizer are asserted equal; the
daemon's 3000-tab cut is not covered by this file).

Limitations of the automated run (headless Chrome cannot do it): real OS focus changes (headless reports the most
recently created/activated window as focused, so `onFocusChanged` with `WINDOW_ID_NONE` when you alt-tab to another
application is **not exercised**), the 30 s minimum alarm period of *packed* extensions (unpacked extensions are
exempt), and `windows.onBoundsChanged` for minimise/maximise on a real window manager. The incognito path needs
*Allow in Incognito* for the extension (Chrome's own switch, off by default): without it Chrome hides incognito
windows from the extension completely, which is also why the daemon treats GNOME windows with an incognito marker in
the title as private.

## Troubleshooting

* Red `!`: open the options page; **Configuration**, **Pairing file** and **State** say why. "None: no pairing file"
  means the folder you loaded has no `pairing.json` link (load
  `~/.local/share/kiply-app/chrome-extension`, run `./install.sh` again, check `kiply doctor`) or you can use the manual override.
  "The daemon rejected the token" after `kiply rotate-tokens` fixes itself within a retry when the pairing file
  is used; with a manual override paste the new token or press *Clear override*.
* "Daemon unreachable": the daemon is not running or the URL is wrong. Samples are queued in memory (up to 300 / 3 MiB / 570 s
  old; a browser restart forgets them) and sent when it is back.
* Nothing arrives although the badge is clear: windows of another Chrome profile are only seen by that profile's
  extension install; load the extension in that profile too.
* Outlook subjects or Gmail recipients do not show up: the row **Mail message** of the options page says what is wrong. "Off" means the
  daemon did not say it wants them (turn on Kiply > Settings > Tracking > "Record the subject and recipients..." and wait a
  heartbeat); "no subject or recipients found" means the page was read but its markup is not recognised.
  After updating the extension Chrome may have disabled it until you accept the new site access in `chrome://extensions`. The
  extension puts its script into the Outlook and Gmail tabs that are already open when it is installed or updated; a tab that was
  discarded by Chrome at that moment gets it when it is reloaded.
* A Teams call is not recorded as a meeting, or has no name: the row **Teams call** of the options page says what is wrong. "Off" means
  the daemon did not say it wants it (meetings must be enabled in Kiply; wait a heartbeat); "not in a call" during a call means the
  page's markup is not recognised; "no meeting name" means the meeting chat was not open (open it once). The extension puts its script into the Teams
  tabs that are already open when it is installed or updated; one it could not reach (discarded by Chrome at that moment)
  makes the row say "N Teams tabs are open without the script: reload them", and a call in such a tab is never reported
  until it is reloaded.
* After Chrome updates the extension is disabled: check that Developer mode is still on in `chrome://extensions`.
