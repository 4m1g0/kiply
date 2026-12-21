# Kiply ingest contract (v1)

Kiply is a local activity tracker: collectors push samples to a local daemon over HTTP, the
daemon stores them in SQLite, a web UI lets the user assign time to OpenProject work packages.

This file is the **only** thing the collectors (GNOME Shell extension, Chrome extension, and the Claude Code hook
`kiply hook`) and the daemon agree on. Do not change it without updating every consumer. The payload version `v` is still 1:
everything below that was added in v1.2 or v1.3 is a clarification of what the daemon and the collectors already
do, not a payload change. Where this file and the code disagree, the code is right
(`docs/SPEC.md` §6 and §11 give the server and collector details).

## Locations and environment overrides

| What | Default | Override env var |
|---|---|---|
| Config dir | `~/.config/kiply/` | `KIPLY_CONFIG_DIR` |
| Data dir (SQLite DB `kiply.db`) | `~/.local/share/kiply/` | `KIPLY_DATA_DIR` |
| Daemon bind address | `127.0.0.1:8731` (never `0.0.0.0`) | `KIPLY_PORT` |

The daemon writes `<config dir>/extension.json` (mode 0600) on every start:

```json
{"url": "http://127.0.0.1:8731", "token": "<64 hex chars>"}
```

Collectors read this file (the GNOME extension re-reads it on every send so a daemon restart or token
rotation is picked up without reloading the extension; it honours `KIPLY_CONFIG_DIR` from the
environment of the shell process). The Chrome extension cannot read arbitrary files, but it can read its own
directory: `install.sh` makes `pairing.json` in the installed extension directory
(`integrations.chrome_extension_dir`) a **symbolic link to `extension.json`**, so the extension sees the same JSON
and the daemon never writes into a directory that holds code Chrome runs. The extension reads it with
`fetch(chrome.runtime.getURL('pairing.json'), {cache: 'no-store'})` before sending. (If the link is missing,
`kiply doctor` says so and the options page, URL + token paste, remains a manual override.) Only the **ingest** token is ever given to collectors;
the UI token is a different secret.

**Loopback pinning (both collectors):** refuse any URL that does not parse to exactly
`http://127.0.0.1[:port]` or `http://localhost[:port]` (a pasted/phished remote URL would exfiltrate
every title; `https`, other hosts such as `127.0.0.2`, credentials, a path, a query and a fragment are refused,
not "cleaned up"). In the Chrome extension the **same check applies to every source of the URL: the
pairing file and the manual override of the options page** (the pairing file's token must also be exactly
64 hex characters); a URL that fails it shows a red `!` badge and nothing is sent. The Chrome manifest requests
no `<all_urls>`; it declares `host_permissions` for `http://127.0.0.1/*` and `http://localhost/*` (plus the Outlook and
Teams sites its content scripts already run in, so that it can put the scripts into the pages that were open before an
install or update; it never fetches from them) and the daemon sends **no CORS headers** (an MV3 service worker with host permissions is not subject to CORS;
`OPTIONS` answers 405).

All ingest requests carry the header `X-Kiply-Token: <token>` (header only, never in the URL) and
exactly one `Content-Type: application/json`. Wrong/missing token -> HTTP 401. (A repeated `X-Kiply-Token` is a 401 too.) Bodies are at most 1 MiB (a screenshot upload about 3 MiB, a Claude Code event 16 KiB) with a
`Content-Length` (a body without one is `411 length_required`, a wrong content type `415
unsupported_media_type`, an oversized body `413 payload_too_large`; all three are checked before the body is
read; `Transfer-Encoding` is not supported). The daemon does not apply the browser Origin checks to ingest
requests. Successful response:
`200 {"ok": true, "server_ts": <unix seconds float>, "paused_until": <unix seconds or null>, "pause_reason": "manual" | "schedule" | null}`
(collectors may show the paused state: `paused_until` is when recording starts again, `pause_reason` is `"manual"` for a
pause and `"schedule"` outside the user's tracking schedule, SPEC §5.1; a collector that does not know the field ignores it). Collector retry rules (as implemented in both extensions):
**401, 408, 429, 5xx and network errors are retried later** (bounded queue; a rotated token must be picked
up; the sample is kept while the token is refused); every other 4xx (400 `bad_payload`/`bad_ts`/`bad_json`, 404,
405, **411, 413, 415**) means the payload or the request is wrong or stale (**drop it, do not retry**). The
daemon therefore returns 401 only for a genuinely wrong/missing token and 400 only for payloads that can never
be accepted. **503 `unavailable` with `Retry-After: 2` means the sample was not stored** (the database was
locked or full, or the daemon is busy); it is a 5xx and **must be retried**: a collector that treated it as
success would lose the time without a trace. A short 503 `busy` (too many connections or handlers) is the same.

Timestamps are Unix seconds (float, UTC epoch) taken from the collector's own clock. The daemon accepts
only `server_now - 600 <= ts <= server_now + 5` (else `400 bad_ts`), so the retry queue must not hold
samples older than 10 minutes; **both collectors (Chrome and GNOME) drop queued samples older than 570 s
themselves** (30 s margin for the request and a few seconds of clock difference) instead of spending a
request on a guaranteed `400 bad_ts`. Bounds enforced by the daemon (`400 bad_payload` otherwise, for the **whole** sample):
`idle_ms` in [0, 7 days], `windows` at most 300 entries, at most 100 tabs per browser window, titles truncated
to 512 characters and URLs to 2048, `instance` a string of 1-64 characters from `[A-Za-z0-9_-]` (a UUID).
Because a 400 is never retried, **both collectors clamp to these bounds themselves** (the Chrome extension to
100 tabs per window and 300 windows, the GNOME extension to 300 windows). There is no bound on the number of tabs
of a whole browser sample at the API: the body limit of 1 MiB is the only one, and the daemon makes its own silent
cut afterwards (see the browser section below), which is not a 400.

## GET /api/health  (no UI token needed)

`GET /api/health` -> `200 {"ok": true, "version": "..."}`. When an `X-Kiply-Token` header is present:
a wrong token -> `401`, a correct one -> `200` with `"authenticated": true` added. The Chrome options
page "Test connection" uses it (it shows the first 200 characters of the body; the request is exempt from the
daemon's Origin check because it carries the token header). The ingest token is
persisted and only rotated on user request (`kiply rotate-tokens`), because the Chrome extension
cannot re-read it from a file on its own.

## POST /api/ingest/window  (GNOME Shell extension)

Sent immediately when something changes (focus, title of the focused window, window list,
lock state) debounced to at most one per ~500 ms, and as a heartbeat every **5 s** even if
nothing changed.

```json
{
  "v": 1,
  "ts": 1764770000.5,
  "reason": "heartbeat",
  "locked": false,
  "idle_ms": 1500,
  "focus": { "id": 123456, "wm_class": "code", "app_id": "com.visualstudio.code",
             "title": "main.c - atlas - Visual Studio Code", "pid": 4242,
             "workspace": 0, "minimized": false },
  "windows": [ { "id": 123456, "wm_class": "code", "app_id": "com.visualstudio.code",
                 "title": "main.c - atlas - Visual Studio Code", "pid": 4242,
                 "workspace": 0, "minimized": false } ]
}
```

* `reason` is one of `heartbeat|focus|title|windows|lock|unlock|startup|shutdown`; informational only.
* `locked`: screen is locked / lock screen active.
* `idle_ms`: milliseconds since last keyboard/mouse input (Mutter idle monitor); `null` if unknown.
* `focus`: the window that has keyboard focus, or `null` (nothing focused, e.g. desktop / overview).
  Same shape as an element of `windows`.
* `windows`: **all** normal (non-panel, non-dock, non-desktop) windows of the session, minimised
  ones included, when the list or any title changed since the last post **and** at least every
  30 s as a refresh; `null` when unchanged. The focused window is always also present in it.
* Window fields: `id` stable for the lifetime of the window (Meta window id/stamp), `wm_class`
  (string or null), `app_id` (GApplication / sandboxed app id or null), `title` (string, may be
  empty), `pid` (int or null), `workspace` (int or null), `minimized` (bool).
* On shutdown/disable the extension sends one final sample with `reason: "shutdown"`, `focus: null`,
  `windows: []`.

## POST /api/ingest/pause  (GNOME extension panel menu)

The collectors only hold the ingest token, so pausing is available on the ingest surface:
`{"v": 1, "action": "pause", "minutes": 30}` | `{"v": 1, "action": "pause", "until": "tomorrow"}` |
`{"v": 1, "action": "resume"}` -> `200 {"ok": true, "paused_until": <unix seconds or null>, "pause_reason": …}`.
While paused, and outside the tracking schedule when the user has one (`tracking.schedule`, off by default), the daemon
ignores window and browser samples (a gap) and still answers them with `paused_until` and `pause_reason` so collectors can
show the state. A resume ends only a pause: outside the schedule its answer still carries the schedule's next start with
`pause_reason: "schedule"`, and a collector should not offer Resume then. `minutes` is an integer in [1, 1440].

## Screenshots (GNOME extension; only while `screenshots.enabled`, SPEC §5.5)

**The request.** The `200` answer to a window sample may carry
`"screenshot": {"id": "<24 hex>", "window_id": "<Meta window id as a string>", "max_width": 1280, "quality": 70,
"thumb_width": 320, "thumb_quality": 60}`. The daemon adds it only for the focused window of a settled, non-private activity
(SPEC §5.5 says when); an answer without it asks for nothing. The extension reads it defensively: an `id` that is not 24
lowercase hex characters or a `window_id` that is not 1-20 digits is ignored, and the numbers are clamped (width 64-1920,
thumbnail 32-640, quality 10-95). It takes the screenshot only if the focused window still has that id **and the title of the
sample the request answered**, checks both again after the capture, and never while the screen is locked; then:

**`POST /api/ingest/screenshot`** (ingest token, `application/json`, body up to about 3 MiB; this route only):
`{"id": "<the request's id>", "window_id": "<the request's window_id>", "full": "<base64 JPEG>", "thumb": "<base64 JPEG>"}`.
`full` is at most `max_width` pixels wide and 2 MiB, `thumb` at most `thumb_width` and 160 KiB; both are JPEGs of the focused
window only (never the screen). One attempt, never queued or retried, and its outcome never changes the collector's state.
Answers: `200 {"ok": true, "stored": true, "id"}`; `200 {"ok": true, "stored": false, "reason": "changed"}` when the activity in
front is no longer the one the request was made for (nothing kept); `409 no_request` (no open request with that id: unknown,
already used, or older than 30 s), `409 screenshots_off`, `400 bad_payload` (wrong window id, not base64, not a JPEG, larger
than requested or than the byte bounds).

## POST /api/ingest/agent  (the Claude Code hook `kiply hook`; informative, SPEC §5.7)

Claude Code runs `kiply hook` on SessionStart, UserPromptSubmit, PostToolUse, Stop and SessionEnd. The hook takes
only `session_id`, `cwd` and `hook_event_name` from the JSON on its stdin (it never decodes the prompt, the transcript
path or the tool input and output) and sends, with the URL and token of `extension.json`, to 127.0.0.1 only:

`{"v": 1, "ts": 1764751000.123, "agent": "claude-code", "event": "UserPromptSubmit", "cwd": "/home/me/projects/atlas",
"session": "<32 lowercase hex>"}`

* `event` one of `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`, `SessionEnd`; `agent` is `claude-code`
  (the only one; default when absent); `cwd` an absolute path of at most 1024 characters with no control, line-break or
  bidi characters; `session` 16-64 lowercase hex: an HMAC-SHA256 of the Claude Code session id with a local salt
  (`agent-salt` in the config directory), **never the id itself**; `ts` as every ingest sample (`400 bad_ts`). The body
  is at most **16 KiB** (`413` otherwise). Nothing else is sent: never a prompt, an answer, a transcript or its path, a
  tool name, input or output, a model, a permission mode. Unknown fields are ignored and never stored.
* `200 {"ok": true, "server_ts", "paused_until", "stored": true|false}`: `stored` is false while tracking is paused or
  when `tracking.ignore_apps` names Claude Code (`claude`, `claude-code`, `Claude Code`); `400 bad_payload` for any field above out of
  bounds; `503 unavailable` when the database is locked.
* **One attempt, never queued or retried**, everything bounded by 150 ms from the start of the hook code (about 0.3 s in all, interpreter included, when the daemon hangs); the hook exits 0 and
  writes nothing whatever happens (the daemon down, hung, a refusal): a lost event only shortens a span.

## POST /api/ingest/browser  (Chrome extension, Manifest V3)

Sent on any change (tab activated/updated/created/removed, window focus change, window
created/removed) debounced ~1 s, and as a heartbeat every **30 s** (full state).

```json
{
  "v": 1,
  "ts": 1764770000.5,
  "reason": "heartbeat",
  "browser": "chrome",
  "instance": "7f6c1d0e-...-uuid",
  "label": "Work",
  "focused_window_id": 12,
  "windows": [
    { "id": 12, "type": "normal", "focused": true, "incognito": false, "state": "normal",
      "tabs": [ { "id": 3, "index": 0, "active": true, "pinned": false, "audible": false,
                  "url": "https://github.com/AcmeLabs/atlas/pull/482",
                  "title": "Add CSV export to reports by x · Pull Request #482" } ] }
  ]
}
```

* `instance`: random UUID generated by the extension once and kept in `chrome.storage.local`.
  `label`: optional free text from the options page (e.g. profile name), else `null`.
* `focused_window_id`: id of the Chrome window that currently has OS focus, or `null` when no
  Chrome window is focused (the user is in another application).
* `type` is Chrome's window type: `normal|popup|app|devtools`. Installed PWAs (Teams, Outlook)
  appear as `type: "app"`. A window with more than 100 tabs is sent with 100 of them: the active tab first, then
  audible tabs (a call in a background tab is a meeting signal), pinned tabs, then the tabs nearest the active one,
  in the browser's own order and `index` values. A sample with more than 300 windows is sent with 300: the focused
  window is kept first, then windows that have tabs, then the empty ones; the windows that remain are sent sorted by
  `id`, and `focused_window_id` (not the position in the list) names the one that has focus.
  A body that would pass 900 KiB is shrunk by the collector before sending: first the titles, then the URLs, of
  background tabs are dropped (the active tab of each window stays whole); a sample that is still over 1 MiB
  (an estimated ten thousand tabs or more, not measured) is refused with 413 and, as every 4xx, dropped.
* **`tabs[].mail` (Outlook on the web and Gmail only).** The active tab of an Outlook-on-the-web page (`https://outlook.office.com`,
  `outlook.office365.com`, `outlook.live.com`, `outlook.cloud.microsoft`, `outlook.office.us`, `outlook.office365.us`,
  `outlook.com`) may carry `"mail": {"subject": "Re: Quarterly numbers", "to": ["bob@example.net"]}`: the subject and the
  recipients of the message the page shows (read or being written), taken from the page by the extension's content script. Never
  the body, the sender or the attachments. `subject` is one line of at most 300 characters (the daemon keeps 200), `to` is at most 5
  recipients (the daemon keeps 3), each a bare e-mail address (lower-cased) or, because Outlook's reading pane shows recipients by name
  and gives the address only on hover, a display name (one line, at most 80 characters, no angle brackets, quotes or semicolons); text
  with an `@` that is not a bare address is dropped; either field may be missing. The active tab of a Gmail page
  (`https://mail.google.com`) may carry the same field with the recipients only, `"mail": {"subject": null, "to": ["bob@example.net"]}`
  (To and Cc of the open conversation's last visible message): Gmail's page title already names the subject and the daemon reads it
  from there. A tab that is not active, not on an Outlook or Gmail host or in a private window never has the field, and the extension does not send a message the tab no longer shows (after a navigation the
  old one is dropped). **The extension sends it only while the daemon wants it:** the `200` answer of `POST /api/ingest/browser` carries
  `"mail_details": true|false` (the user's `tracking.mail_details` setting, Settings → Tracking). The extension
  starts reading Outlook and Gmail pages when it sees `true`, and
  stops and forgets what it held when it sees `false`, when the field is missing (an older daemon) or before it has had any
  answer. With the setting off the daemon also drops `mail` from a sample that carries
  it, so a stale or modified collector cannot store a subject.
* **`tabs[].call` (Teams on the web only).** A tab of a Teams page (`https://teams.microsoft.com`, `teams.cloud.microsoft`,
  `teams.live.com`, browser tab or installed app) whose page is **in a call** carries
  `"call": {"name": "Weekly sync", "key": "k3j9x0abcd:2", "title": "Chat | Ana Torres | Microsoft Teams"}`; `name` is `null`
  when the page does not show the meeting name. `key` tells one call of the page from the next: a random token the script draws
  when it starts in the page, a colon and a counter of the calls it has seen there (`^[A-Za-z0-9]{1,40}:[0-9]{1,9}$`; anything
  else becomes `null`); a new key on the same tab is a new call, so two meetings back to back are two meetings even when the
  microphone never stopped. `title` is the page title when the call started (at most 300 characters read, one line): the chat a
  1:1 call was started from, or the meeting a calendar page named. The daemon uses it only to name the call (SPEC §5.2) and
  never stores it. A tab that is not in a call, not on a Teams host or in a private window
  never has the field. The extension's content script decides "in a call" by the call's hang-up button, and takes the name from
  the meeting chat's system message that names the meeting (the one system message made of a person chip, some text and a
  highlighted span: the span is the name; the sentence is translated, its structure is not). The name is kept for the rest of the
  call once seen (the chat panel may be closed later), is one line of at most 512 characters (the daemon keeps 200) and follows the
  redaction rules of titles, as does whatever is taken from `title`. Nothing else of the call is read: not the chat messages, the people, the roster or the shared content.
  A running call is reported again every 30 s; the extension treats a report older than 180 s as no call (a tab that stopped
  answering). The daemon takes the field as **strong meeting evidence that needs no microphone or speaker** (SPEC §5.2): the Teams
  window keeps the title of the section the user was in (`Calendar | Microsoft Teams`) during a call, so nothing else says
  that a call is going on. **The extension sends it only while the daemon wants it:** the `200` answer carries `"teams_call":
  true|false` (`true` while `meetings.enabled` is on). The extension starts reading Teams pages when it sees `true` and stops and
  forgets what it held on `false`, on a missing field (an older daemon) or before any answer; with meetings off the daemon also
  drops `call` from a sample that carries it. A `call` that is not an object, or a tab that is not on a Teams host, is ignored.
* **What the daemon keeps of a browser sample.** It stores every window of an accepted sample (up to 300) and at
  most **3000 tabs** in all. Past that it keeps every tab of the window named by `focused_window_id` first
  (a window that is only flagged `focused` gets no priority), then the active, audible and pinned tabs of the other
  windows, then the background tabs in report order; windows and the order of the surviving tabs never change, so a
  window may be left with no tabs but is still reported. The cut is silent: the answer is the usual `200`.
* **Privacy at the source:** `url` is sent **without query string and fragment** (`origin + pathname`)
  unless the user enabled "send query strings" in the options page. Incognito windows are sent with
  `incognito: true` and `url`/`title` set to `null` unless the user explicitly enabled
  "track incognito windows" (default off; note that Chrome disables extensions in incognito unless the user
  allows it per extension, so the daemon must additionally treat GNOME windows whose title contains an
  incognito marker as private — see SPEC §5.1). `chrome-extension://`, `devtools://` and `about:` URLs
  are sent with url `null` and title `null`. The one page text other than the title that the extension sends is the Outlook
  and Gmail `mail` above.
* Only HTTP(S) URLs are meaningful for tracking. **Every** other scheme (`chrome://`, `chrome-extension://`,
  `devtools://`, `about:`, `view-source:`, `data:`, `blob:`, `javascript:`, ...) is sent with `url: null` and
  `title: null`. `file://` URLs are sent as `file:///` + basename only (directory listings: `file:///`, title
  `null`). Browser `reason` values (`tab|window|focus|heartbeat|startup|settings|mail|call`; `call` when a Teams call
  in a tab starts, ends, changes or gets a name) are informational.
* Browser samples are not a metronome (alarm period 30 s, a few seconds late is normal; after an outage the queue
  is replayed oldest first and unchanged periods are coalesced to first + latest sample): the daemon treats
  consecutive samples as "state S holds from this ts until the next sample" and must not expire browser state
  faster than ~90 s. A change of the active tab of a window, or of a tab that plays sound, is sent within about a
  second; a background tab whose title or URL changes (timers, unread counts) is not news on its own and shows up
  in the next sample (at the latest the next heartbeat).
* The Chrome extension keeps its retry queue in memory only (`chrome.storage.session`: never on disk, closed to
  content scripts), so a browser restart loses what was queued (at most 570 s of samples, which the daemon could not
  have accepted much later anyway); a daemon restart or a suspension of the service worker does not.

## Behavioural rules for the daemon (consumer)

* Unknown extra fields must be ignored (forward compatibility); missing optional fields tolerated.
* Late / out-of-order samples (collector queued them while the daemon was down) must be processed
  in `ts` order; ordering and validation use the **server clock only** (a sample whose `ts` is in the
  far future must not make later legitimate samples be dropped). The daemon keeps a reordering journal of
  the last 48 events or 120 s: a late sample is rolled in and replayed in order; one older than that window
  (for example a stalled queue replayed after a pause) is dropped and counted, never reordered.
* A gap of more than `tracking.max_gap_s` (default 20 s) without window samples means "tracker not running": no
  time is attributed during the gap.
* The browser state is joined to the focused GNOME window by the daemon (title match + recency);
  collectors never try to correlate with each other. Browser state expires after ~90 s.
* **What is stored is decided by the daemon, not the collector.** A window the privacy policy ignores or
  redacts (ignored app or domain, private/incognito, Outlook/Teams raw titles, a message whose subject matches a redaction
  pattern) is stored without title, URL,
  `wm_class`, `app_id` or `pid`; a collector must still send the full fields (the daemon needs them to
  classify) and must never try to pre-filter them.
* A wrong token, a wrong nonce or any other refusal is answered with the standard error body
  `{"error": {"code", "message", "details"}}`; collectors must not log or display more than the status and `code`.

## Pairing the web UI (not a collector concern)

The UI token is a different secret and is never given to a collector. `kiply open` writes a single-use
128-bit nonce (valid 60 s) and hands the browser a **private local page** (mode 0600, in `$XDG_RUNTIME_DIR` or
the 0700 config directory) that redirects to `http://127.0.0.1:<port>/#nonce=…`, so the nonce is never in any
process's argv; the page then exchanges it with `POST /api/session {"nonce"}` for the UI token. **A wrong guess does not burn the pending nonce**
(`401 bad_nonce`); the nonce is consumed only by a correct exchange, by expiry, or when its file is unusable. When
`xdg-open` is missing or fails, `kiply open` prints the pairing URL (it contains the nonce, not a token) so the
user can still pair within the 60 s (SPEC §6, §11).

## Rules for every agent working on this project

* Code, comments, logs, UI strings, docs: **English**.
* Python: standard library only (target Python >= 3.10, developed on 3.15). Frontend: vanilla JS/CSS,
  no build step, no CDN (must work offline).
* NEVER print or log an OpenProject API key (Kiply's own in `secrets.json`, or any other key found on the machine),
  store it in a file inside the project, or send it anywhere except a trusted OpenProject host (`openproject.trusted_hosts`).
  Tests must use a fake OpenProject server, never the real one. Never print or log the ingest/UI tokens either.
* NEVER send POST/PATCH/PUT/DELETE to the real OpenProject (GET only).
* NEVER `kill`/`pkill` by process name (the user's real gnome-shell, Chrome, Teams, VS Code are
  running). Only kill PIDs you started yourself.
* NEVER modify the user's real GNOME settings/dconf, real Chrome profile (`~/.config/google-chrome`),
  real `~/.config/kiply`, or `~/.local/share/gnome-shell`. Use temporary directories
  (`mktemp -d`), `GSETTINGS_BACKEND=memory`, throw-away `--user-data-dir`, and a non-default port.
* Never run `install.sh`, `uninstall.sh` or `systemctl` against the real session (installer tests use the shim harness
  `tests/shimenv.py`). `tests/day_simulator.py` enforces the same for data: it refuses a database path inside the real
  Kiply data and config directories (their `-wal`/`-shm` files and backups included, `XDG_*` variants included, `..` and
  symlinks resolved).
* Do not read the user's browsing history, mail, chat contents, password stores or SSH keys.
* Do not `git commit`; the main session does that.
* Keep files you write inside the project directory (temp artefacts in `/tmp`).
