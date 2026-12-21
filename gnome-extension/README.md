# Kiply GNOME Shell extension (window collector)

`kiply@kiply.com` is the window collector of Kiply. Inside GNOME Shell it watches which
window has focus, which windows exist, how long the user has been idle and whether the screen is
locked, and POSTs that to the local Kiply daemon (`POST /api/ingest/window`, see
[`docs/CONTRACT-ingest.md`](../docs/CONTRACT-ingest.md)). It is the only way to see windows on
Wayland: GNOME does not let ordinary programs list or inspect other applications' windows. It also
puts a small indicator in the top bar that shows whether the daemon is receiving the samples, and
lets you open the UI or pause tracking from there.

Targets GNOME Shell **49, 50 and 51** (ESM extension API). It was developed and tested on
GNOME Shell 51.1 / Mutter 51.1 / libsoup 3.8 / GJS 1.90 (Fedora). See [Limitations](#limitations)
for what was not verified on 49 and 50.

## Privacy

* Everything is sent to `127.0.0.1` only. The `url` in `extension.json` must be exactly
  `http://127.0.0.1[:port]` or `http://localhost[:port]` (the form the daemon writes). Anything else,
  including `https`, IPv6 literals, userinfo (`http://127.0.0.1@evil.example`), a path, a query or a
  fragment, is refused and nothing is sent: the target URL is rebuilt from the validated host and port
  instead of trusting a URL parser with hostile input. Redirects are never followed. The reason is that
  window titles are private and the file is user-writable.
* Window titles are never logged. The log contains only short state messages prefixed `Kiply:`.
* Titles are clipped to 512 characters and at most 300 windows are listed (the daemon's own bounds:
  it answers `400` to a longer list, which the collector would have to drop for good). The focused
  window is always in the list.
* Screenshots are taken only when the daemon asks for one in its answer to a window sample (it does
  that only when the user turned screenshots on in the Kiply settings; they are off by default). Only
  the focused window is captured, never the whole screen, and only if it is still the window the
  daemon asked about, with the same title, when the picture is ready. Nothing is captured while the
  screen is locked. The image goes to the same loopback daemon with the same token and is never
  written to disk or logged by the extension.

## What it sends

| Event | Detection | Notes |
|---|---|---|
| Focus change | `global.display` `notify::focus-window` | `reason: "focus"` |
| Title change of the focused window | per-window `notify::title` | `reason: "title"`; title changes of *background* windows do not trigger a post, the next heartbeat carries them as `reason: "windows"` |
| Window opened / closed / minimised / restored / moved workspace / class change | `window-created`, per-window `unmanaged`, `notify::minimized`, `workspace-changed`, `notify::wm-class`, ... | `reason: "windows"` |
| Lock / unlock | `Main.screenShield` `locked-changed` and `active-changed`, `Main.sessionMode` `updated` | `reason: "lock"` / `"unlock"`; `locked` is true if the shield is locked or active or the session mode is `unlock-dialog` |
| Heartbeat | 5 s timer, always | `reason: "heartbeat"` (or the reason of whatever the snapshot comparison finds changed) |
| Extension enabled | enable() | `reason: "startup"`, includes the window list |
| Extension disabled, shell shutdown | disable(), `global` `shutdown` signal | `reason: "shutdown"`, `focus: null`, `windows: []` |
| Screenshot of the focused window | the answer to a delivered sample has a `screenshot` request | `POST /api/ingest/screenshot` with the request `id`, `window_id` and two base64 JPEGs (`full`, `thumb`); see below |

Fields: `idle_ms` comes from `global.backend.get_core_idle_monitor().get_idletime()` (Mutter's idle
monitor, so input from any device counts), `ts` is `GLib.get_real_time()` in UNIX seconds.

Design points worth knowing:

* **Events only wake the collector up.** Each wake-up takes a snapshot (focus, sorted window list,
  lock state) and compares it with the snapshot of the previous sample; the reason and whether
  the window list is included are derived from that comparison. A noisy signal that changes nothing
  produces no sample. Stacking-order changes (every raise) do not count as window-list changes.
* **Debounce:** bursts are coalesced for ~50 ms, and change samples are at least ~500 ms apart.
* **Window list:** included whenever it changed (membership, title, class, minimised, workspace)
  and at least every 30 s; `null` otherwise. After the daemon was unreachable and came back, the
  next sample carries it again (the restarted daemon has lost it).
* **Only `NORMAL` windows** are listed (no panels, docks, desktop, popups, tooltips, dialogs).
  If the keyboard focus is in a dialog or other transient window, the focus is attributed to the
  window it belongs to (`get_transient_for()` chain), so a "Save as" dialog counts as time in the
  application that opened it. A focused window with no `NORMAL` ancestor is reported as
  `focus: null` (the overview reports that too: Mutter has no focused window there).
* **Window fields:** `id` = `Meta.Window.get_id()`, `wm_class`, `app_id` = GApplication id
  (`gtk-application-id`) else the sandboxed (Flatpak/Snap) app id, `pid`, `workspace` (index, or
  `null` for windows on all workspaces), `minimized`.
* **While the screen is locked** the collector keeps running and keeps sending heartbeats with
  `locked: true`. `focus` still reports whichever window Mutter considers focused (it does not
  change on lock), so the daemon must use `locked` to stop attributing time.
* **While tracking is paused** (see below), or outside the user's tracking schedule, the collector
  keeps posting: the daemon discards the samples and says so in every answer (`paused_until`, and
  `pause_reason`: `"manual"` or `"schedule"`), which is how the indicator knows.
* **Delivery** (`sender.js`): fully asynchronous (libsoup 3 over `Gio`), one request in flight,
  strictly ordered. `extension.json` is re-read before *every* request, so a daemon restart on a new
  port or with a rotated token is picked up with no reload. If delivery fails, samples are kept in a
  bounded in-memory queue (120, oldest dropped first) and retried with 1/2/4/5 s back-off; the queue
  is flushed in order on recovery, so a daemon restart leaves no gap. Queued samples older than 570 s
  are dropped before they are sent (the daemon refuses a sample more than 600 s old with
  `400 bad_ts`, so after a longer outage replaying them would only collect refusals); they are
  counted (`stats.stale`) and logged at most once a minute. HTTP handling: 2xx ok;
  **401, 408, 429, 5xx and network errors are retried** (a 401 may just mean the token was rotated and
  is re-read); every other 4xx (and any 3xx) drops the sample (it will never be accepted). Answers
  are read with a 16 KiB cap and the status is taken from `Soup.Message.status_code`:
  `get_status()` throws for every code that is not in libsoup's `Soup.Status` enum (429, 418, 451,
  any unlisted 4xx/5xx), which used to look like a dead daemon. Logging is limited to state changes
  (one warning when the daemon becomes unreachable, one message when it is back).
* **Screenshots** (`screenshot.js`): the daemon decides when (see SPEC 5.5) and puts
  `{id, window_id, max_width, quality, thumb_width, thumb_quality}` in its answer; `sender.js`
  clamps those values and hands the request to the extension. The extension checks that the window
  is still focused, with the same title as the sample that was answered, and that the screen is not
  locked; captures it with `Shell.Screenshot.screenshot_window` (frame included, no cursor); crops
  the transparent client-side shadow away using the window's buffer rectangle; scales and encodes
  two JPEGs off the main loop (GdkPixbuf async: the full image at most `max_width` wide, a thumbnail
  at most `thumb_width` wide); checks the focus and title again; and uploads them. At most one
  capture runs at a time. The upload is a single attempt, never queued or retried, and does not
  change the indicator: a lost screenshot is simply not kept. A failed capture logs one warning and a
  refused or failed upload a rate-limited one, never with the title (the daemon asks at most every
  2 minutes, so this cannot spam the log).
* **Config location:** `$KIPLY_CONFIG_DIR/extension.json` if that variable is set *in the
  environment of the gnome-shell process*, else `<XDG config dir>/kiply/extension.json`
  (`~/.config/kiply/extension.json`), the same rule the daemon uses. Environment variables
  exported in a terminal do not reach the shell: for a custom directory use
  `~/.config/environment.d/kiply.conf` (`KIPLY_CONFIG_DIR=/path`, which `install.sh` writes for
  you when the variable is set) and log in again.
* **No prefs.js:** there is nothing to configure here; the daemon owns the configuration and tells the
  extension where it is through `extension.json`.
* **`session-modes: ["user", "unlock-dialog"]`:** needed to keep running (and report `locked`) while
  the lock screen is up. GNOME disables extensions that do not declare `unlock-dialog` as soon as
  the screen locks.

### Panel indicator

One icon in the top bar (`indicator.js`, a `PanelMenu.Button`), coloured from the results of the
POSTs (`status.js` holds the logic and is unit-tested without a shell):

| Colour | Meaning | Menu headline |
|---|---|---|
| grey | no answer from the daemon yet since the extension was enabled | Waiting for the daemon |
| green | the last POST was accepted | Connected, tracking |
| amber | the daemon answered `paused_until` in the future | Paused until 18:30 (or `tomorrow 00:00`); `Outside schedule until 08:00` when `pause_reason` is `"schedule"` |
| red | the last POST failed | the cause, below |

Red headlines: `Daemon unreachable` (connection refused, timeout), `Token rejected (HTTP 401)` (the
token in `extension.json` is stale or the file is someone else's: run `kiply rotate-tokens` or
restart the daemon), `No daemon configuration` (`extension.json` missing or refused by the loopback
pinning: start the daemon once), `Daemon error` (408, 429, 5xx), `Request rejected` (any other
non-2xx, a payload bug). The menu's second line keeps the **last error** (`Last error: ... (14:02:11)`)
after the indicator has gone green again, so a problem that fixed itself is still visible.

Menu: **Open Kiply** (runs `kiply open` through `Gio.Subprocess` with an explicit argv, no
shell; the launcher is looked up in `PATH`, then `~/.local/bin/kiply`; a missing or failing
launcher is reported with a notification), **Pause 30 min**, **Pause until tomorrow** and **Resume**
(only while paused, and not outside the tracking schedule, which only the daemon's Settings change). They `POST /api/ingest/pause` (`{"v":1,"action":"pause","minutes":30}`,
`{"v":1,"action":"pause","until":"tomorrow"}`, `{"v":1,"action":"resume"}`) with the same token and
loopback rules; the answer's `paused_until` updates the indicator at once, and every later heartbeat
answer confirms it (so a pause set from the CLI or the UI shows up within 5 s). A failed click is not
retried: the indicator turns red with the reason. While the screen is locked the indicator is hidden
(GNOME keeps extension indicators in the lock screen's panel; a locked session must not offer
"Open Kiply" or "Pause"). The indicator is a convenience: if the panel refuses it, collection
carries on without it.

### disable() / enable() "rebasing" at the first lock

When an extension that supports only the `user` session mode (most of them: dash-to-dock,
AppIndicator, ...) was enabled *before* Kiply, GNOME Shell disables it on lock and then
disables and re-enables every extension enabled after it ("rebasing", to keep the stacking order
consistent). Kiply therefore sees `disable()` immediately followed by `enable()` at the first
lock of a session, and the daemon receives a `shutdown` (locked=true) and a `startup`
(locked=true) within a few milliseconds. Both carry `locked: true`, state is rebuilt cleanly (one
indicator again, no duplicated handlers), and this does not repeat on later locks (the extensions that
were rebased move behind Kiply in the order). The daemon should treat a `shutdown` next to a
`startup` as continuity. **Arrival order is not guaranteed:** the final `shutdown` of the old instance
is flushed from a detached session (so `disable()` never blocks the shell) and has been seen to reach
the daemon after the `startup` of the new instance (observed in 2 of 7 harness runs). The
`ts` of each sample is the collector's own time, so the `shutdown` is still the older one; a daemon
must not let a `shutdown` that arrives late wipe the window list the `startup` just gave it.

## Files

```
gnome-extension/
  kiply@kiply.com/              the extension (copy this whole directory)
    metadata.json
    extension.js                focus / window / lock tracking, snapshot diffing, heartbeat, wiring
    sender.js                   HTTP delivery, queue, config reading and loopback pinning (no shell imports)
    payload.js                  the contract's size bounds (titles 512, windows 300), screenshot crop and scale arithmetic
    screenshot.js               captures the focused window and encodes the two JPEGs (Shell.Screenshot, GdkPixbuf)
    status.js                   what the indicator shows, from POST results (no shell imports)
    indicator.js                the panel button and its menu
    launch.js                   `kiply open` (no shell imports)
  pack.sh                       builds the bundle zip: passes every *.js as --extra-source, verifies the zip
  test/
    run-unit.sh                 gjs unit tests of sender / status / launch / payload (no shell needed, ~40 s)
    unit-sender.js unit-status.js
    test_static.py              unittest: source rules and packaging (offline, < 1 s)
    test_shellenv.py            unittest: the sandbox environment of the harness (PATH, launcher, port pin; no shell needed)
    static_checks.py            the rules behind it (also run by the end-to-end harness)
    run-headless.sh             end-to-end harness (throw-away headless GNOME Shell)
    run-repeat.sh               N consecutive end-to-end runs and a one-line summary of each (flakiness)
    harness.py  shellenv.py     scenarios + sandbox infrastructure
    mock_ingest.py              mock Kiply daemon: window, pause and screenshot endpoints (stdlib http.server)
    gtk_client.py               GTK4 client opening windows with changing titles
    dbus-test.conf.in           minimal bus config for the private buses
    helper-extension/           TEST-ONLY extensions (never install in a real session)
  README.md
```

## Installing

### Does a running shell pick up a freshly copied extension? No.

Verified on GNOME Shell 51.1 (both by reading its source and empirically in the throw-away shell,
scenario `discovery_needs_restart`): the extension manager scans the extension directories **once,
at shell start** (`ExtensionManager._loadExtensions`; there is no file monitor).

* A newly copied extension is not listed by `org.gnome.Shell.Extensions.ListExtensions`.
* `EnableExtension(uuid)` (what `gnome-extensions enable` calls) returns `false` for it.
* Putting the uuid into `org.gnome.shell enabled-extensions` while the shell runs does not load it
  either.
* On X11 `Alt+F2`, `r` restarted the shell; **on Wayland (GNOME 51 has no X11 session at all) the
  only way is to log out and in again.**
* Updating an *already loaded* extension is also not possible without re-login: the module is cached
  ("A different version was loaded previously. You need to log out for changes to take effect.").

So installing is: copy, list in `enabled-extensions`, **log out and in once**. `install.sh` does the
first two (and tells you about the third); by hand:

1. Copy the directory `kiply@kiply.com/` (every file in it) to
   `~/.local/share/gnome-shell/extensions/kiply@kiply.com/`; the directory name must equal the
   uuid. (Or `./pack.sh` and `gnome-extensions install --force dist/kiply@kiply.com.shell-extension.zip`.)
2. Make it enabled in a way that survives a shell that does not know it yet:

   ```bash
   uuid=kiply@kiply.com
   if gnome-extensions info "$uuid" >/dev/null 2>&1; then
       gnome-extensions enable "$uuid"         # already known to the running shell (re-install / update case)
   fi
   # Always make sure it is in the persistent list as well, preserving the existing entries:
   python3 - "$uuid" <<'PY'
   import ast, subprocess, sys
   uuid = sys.argv[1]
   cur = subprocess.run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"],
                        capture_output=True, text=True, check=True).stdout.strip()
   items = ast.literal_eval(cur.removeprefix("@as ")) if cur else []
   if uuid not in items:
       items.append(uuid)
       subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions", repr(items)], check=True)
   dis = ast.literal_eval(subprocess.run(["gsettings", "get", "org.gnome.shell", "disabled-extensions"],
                          capture_output=True, text=True, check=True).stdout.strip().removeprefix("@as "))
   if uuid in dis:
       dis.remove(uuid)
       subprocess.run(["gsettings", "set", "org.gnome.shell", "disabled-extensions", repr(dis)], check=True)
   PY
   ```

   (`gsettings get` prints an empty list as `@as []`.) Also check that
   `org.gnome.shell disable-user-extensions` is `false`, otherwise none of the user's extensions
   load. The `enabled-extensions` change is read when the shell starts, which is exactly the
   "activates at next login" behaviour wanted. This path is tested in the harness
   (`fresh_login_default_config`: extension copied and listed in `enabled-extensions` before the shell
   starts, nothing else done: it is ACTIVE, posting, and its indicator is in the top bar).
3. **Log out and log in again** (GNOME on Wayland). Until then the daemon sees no window samples
   ("tracker not running" gaps) and its UI says the window collector is not active.

If you use a custom `KIPLY_CONFIG_DIR`, the shell has to see it too: put it in
`~/.config/environment.d/kiply.conf` (`KIPLY_CONFIG_DIR=/path`) before logging in.

Useful checks after logging in:

```bash
gnome-extensions info kiply@kiply.com          # State: ACTIVE
journalctl --user -b -o cat /usr/bin/gnome-shell | grep Kiply
```

If the extension shows `State: ERROR`, the message is in `gnome-extensions info`; common causes are
an incomplete copy (a module missing: copy the whole directory) or a GNOME version outside 49-51
(`OUT OF DATE`).

### Uninstall

```bash
gnome-extensions disable kiply@kiply.com       # takes effect immediately for a loaded extension
rm -rf ~/.local/share/gnome-shell/extensions/kiply@kiply.com
# and remove the uuid from org.gnome.shell enabled-extensions (the installer's reverse of step 2)
```

### Bundle

`./pack.sh` produces `dist/kiply@kiply.com.shell-extension.zip`, installable with
`gnome-extensions install --force <zip>` (then the same log-out/in applies). Do **not** run
`gnome-extensions pack` directly: it silently omits every module except `extension.js`. `pack.sh`
passes each `*.js` of the extension directory as `--extra-source`, so a module added later is packed
without editing it, and it fails if the finished zip lacks any file of the directory.

## Testing

Never test against your real session: you cannot restart or log out of it, and a broken extension
there needs a log-out to recover. All suites below are self-contained and work in temp directories.

### Unit tests and static checks (under a minute, no shell needed)

```bash
test/run-unit.sh                      # gjs: sender.js, status.js, launch.js, payload.js
test/run-unit.sh 'loopback'           # only the tests whose name contains the text
python3 -I -W error::ResourceWarning -m unittest discover -s test -p 'test_*.py' -v   # from gnome-extension/
```

* `sender.js` against a `Soup.Server` playing the daemon: config resolution; loopback pinning against
  ~45 hostile URLs; redirects not followed; status classification including 401/408/429/5xx retry,
  other 4xx drop, and codes missing from the `Soup.Status` enum (418, 451, 599); ordered delivery;
  outage queueing and in-order flush; the 120-sample drop-oldest bound; dropping queued samples older
  than 570 s (on enqueue, before each retry and in the final flush); token rotation; missing or
  invalid config; recovery callback fired once; result reporting (`onResult`) for every outcome;
  `control()` (pause/resume bodies, token header, `paused_until`, no retry, rotated token); answers
  of 5 MiB or non-JSON; `destroy()`, `flushFinal()`; screenshot requests in the answer (parsing and
  clamping, the callback only after a delivered sample) and `upload()` (one attempt, token, status).
* `status.js` (grey/green/amber/red, last error kept, pause expiry), `payload.js` (512/300 bounds,
  surrogate pairs, focused window kept; PNG size, shadow crop box, scale plan), `launch.js` (launcher lookup, explicit argv with a hostile
  environment, failing or missing launcher).
* `test_static.py`: the source rules (metadata, no legacy API, no shell/spawn outside `launch.js`, no
  URL literal outside the pinning pattern, no title in a log call, every relative import resolves)
  and the packaging: `pack.sh` bundles `sender.js` and every other module plus `metadata.json` with
  `shell-version` 49, 50, 51; it refuses an incomplete bundle and picks up a new module by itself.
* `test_shellenv.py`: the environment the headless harness gives the shell (it needs PyGObject only for the
  import, not a GNOME Shell): the shell's `PATH` is the stand-in directory plus `/usr/bin:/bin` and never the
  caller's, the stand-in is the only `kiply` on it, a `kiply` in `/usr/bin` or `/bin` makes the sandbox
  refuse to start, and the sandbox's `config.json` pins `server.port` away from the user's real 8731.

Neither `test_static.py` nor `test_shellenv.py` is run by `tests/run_all.sh` or `make test`; run them with
`python3 -I -W error::ResourceWarning -m unittest discover -s gnome-extension/test -p 'test_*.py'`
(the rules of `test_static.py` also run as the `static_validation` scenario of the end-to-end harness).

### End-to-end in a throw-away headless GNOME Shell (about 4 minutes)

```bash
test/run-headless.sh            # everything
test/run-headless.sh --quick    # skip the 41 s heartbeat cadence scenario
test/run-headless.sh --only lock_unlock,focus_changes
test/run-headless.sh --list
test/run-headless.sh --keep     # keep /tmp/kiply-gext-*/ (gnome-shell.log, gtk-client.log)
test/run-headless.sh --hold     # stop after setup and leave the shell + mock daemon running
test/run-repeat.sh 3            # three full runs in a row, one summary line each (logs kept under /tmp)
```

Needs `gnome-shell` (51.1 here), `dbus-daemon`, `gnome-extensions`, Python 3 with PyGObject and
GTK 4. What it does (all inside `/tmp/kiply-gext-XXXXXX`):

* starts its **own session bus and its own stand-in system bus** (two `dbus-daemon`s with a minimal
  config, no service activation), so logind, GDM, accountsservice, portals, evolution, gvfs of the
  real session are never reachable. The stand-in system bus owns only `org.gnome.DisplayManager`
  with a `Version` property, which is what makes the shell create `Main.screenShield`;
* starts `gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x720` on its own Wayland
  socket with `HOME`, `XDG_*`, `XDG_RUNTIME_DIR`, `KIPLY_CONFIG_DIR` in the temp tree and
  `GSETTINGS_BACKEND=memory` (`keyfile` inside the temp HOME for the "next login" scenario);
* builds the child environment from scratch (whitelist), so the caller's `DBUS_SESSION_BUS_ADDRESS`,
  `WAYLAND_DISPLAY` etc. cannot leak in, and signals only PIDs it started. The shell's `PATH` is only the
  stand-in directory followed by `/usr/bin:/bin` (the caller's `PATH` is never used), so "Open Kiply" can
  never reach a real installation such as `~/.local/bin/kiply`; the sandbox refuses to start if
  `/usr/bin` or `/bin` holds a `kiply` (a distribution package), and the "missing launcher" scenario
  aborts before clicking if another `kiply` is on that `PATH`. The sandbox's `config.json` pins
  `server.port` to a port that never listens until the harness points it at its mock daemon, so a launcher
  that ran anyway could not reach the real daemon on 8731;
* installs the extension plus test-only helpers into the temp `XDG_DATA_HOME`. The helper
  (`helper-extension/kiply-test-helper@kiply.com`) exposes a D-Bus control interface in the
  throw-away shell to activate / minimise windows, inject virtual pointer input (to reset the idle
  monitor), read the lock state, inspect and click the panel indicator, list notifications, block the
  main loop on purpose, and report **leaks**: it wraps `connect`/`disconnect` and
  `GLib.timeout_add`/`Source.remove` and lists every signal handler or source that the extension's own
  code created and has not released;
* runs a mock ingest daemon (`mock_ingest.py`, standard library: window, pause and screenshot
  endpoints, a `paused_until` state, injectable HTTP statuses and screenshot requests) and a GTK4 client (`gtk_client.py`) that opens
  windows, changes titles, minimises, opens modal dialogs and closes windows on command;
* after the run checks that no process of the run survives and the temp tree is gone.

**Isolation.** Every scenario starts from the same state (`reset()` in `harness.py`): extension enabled,
mock daemon up with the default config and no fault, screen unlocked, exactly two client windows
`Kiply Window A` / `Kiply Window B` with A focused, and the extension's last report equal to the
compositor's truth. A scenario can leave anything behind; the next one repairs it. Scenarios do not
depend on each other and can be run alone with `--only`.

**Timing on a shared machine.** The helper extension runs a 100 ms ticker inside the shell and records
every tick that was more than 150 ms late, i.e. every time the main loop was blocked or the shell was
not given a CPU. Timing assertions use it: a cadence bound is widened by the stall actually observed
in that interval, a check that fails while a stall was recorded is retried with fresh state, and one
that fails with no stall recorded fails at once ("this is not load"). The cadence scenario prints its
evidence (load average, the shell's CPU time and run-queue wait from `/proc/<pid>/schedstat`,
the stalls). Scenario `heartbeat_survives_stall` blocks the main loop for 3 s on purpose and checks
that the heartbeat is late by about that much once, then returns to 5 s with no catch-up burst and no
loss: that is what a starved shell looks like from inside.

Scenarios: `static_validation` (the same checks as `test_static.py`), `discovery_needs_restart`,
`setup`, `startup_sample`, `window_list` (every field compared with the compositor's own data),
`focus_changes`, `title_changes` (focused vs background), `minimize`, `dialog_attributed_to_parent`,
`window_close`, `change_debounce`, `idle_time`, `heartbeat_cadence` (5 s cadence, 30 s window refresh),
`heartbeat_survives_stall`, `lock_unlock`, `lock_with_extension_rebase` (also: one indicator, hidden
while locked), `outage_and_recovery` (queue + ordered flush + no holes), `daemon_restart_new_port_and_token`,
`auth_and_config_errors` (401 retried, config missing, non-canonical loopback URLs never reach a decoy
daemon on a real loopback port), `server_error_statuses` (400 dropped; 503, 429, 408 retried),
`panel_indicator` (grey/green/red/amber from the answers, last error text, Open / Pause 30 min /
Pause until tomorrow / Resume bodies and effects, failed pause not retried, missing launcher
notification, hidden on the lock screen), `enable_disable_cycles` (8 cycles, leak report empty each
time, indicator removed and re-added, final `shutdown` sample, disable with the daemon down returns
instantly), `log_hygiene` (no errors, no spam, no titles in the log), `contract_conformance` (every
sample of every mock validated), `shell_shutdown` (SIGTERM to the shell delivers a `shutdown`
sample), `screenshot_on_request` (one upload with the token, request id and window, JPEGs within the
requested widths; nothing for a window that is not focused or whose title changed meanwhile), and
`fresh_login_default_config` (a second shell where the extension is pre-enabled, config
found in the default `<HOME>/.config/kiply`, indicator in the top bar).

Notes on the harness environment:

* New Wayland windows do not take keyboard focus automatically in this headless shell, so focus is
  moved with `Meta.Window.activate()` through the helper (retried until the window is ready). That
  exercises the same `notify::focus-window` path as a user click.
* GNOME Shell re-enables extensions after one whose enabled state changes (the "rebase" above), so the
  helper's D-Bus object can vanish for a moment when the harness disables another extension; helper
  calls retry transient D-Bus errors for 3 s.
* Screen lock is simulated with the real code path: `org.gnome.ScreenSaver.Lock` / `SetActive(false)`
  on the shell's own `org.gnome.Shell.ScreenShield` name. logind and accountsservice are absent, so
  lock does not go through them (the shell logs a few harmless critical messages about that at
  start-up; the harness ignores those and only judges lines that concern the extension).
* A failed run keeps its temp tree (`/tmp/kiply-gext-*`, including `gnome-shell.log`); delete
  it with `rm -rf` when done.

## Limitations

* Verified only on **GNOME Shell 51.1**. The code uses only API that exists in 49, 50 and 51
  (`global.display.focus_window`, `global.get_window_actors()`, `Meta.Window.get_id()`,
  `global.backend.get_core_idle_monitor()`, `Main.screenShield`, `Main.sessionMode`,
  `Main.panel.addToStatusArea`, `PanelMenu.Button`, `PopupMenu.PopupMenuItem`, `Main.notify`,
  `Shell.Screenshot.screenshot_window`, `Meta.Window.get_buffer_rect()`, GdkPixbuf) and
  `metadata.json` declares 49, 50 and 51, but 49 and 50 were not run.
* Not run against the real session by design. Things that only exist there and were therefore not
  observed: the real lock screen with logind/accountsservice (the lock flow was exercised with the
  shell's real `ScreenShield` code), real keyboard/mouse focus, Xwayland windows (X11 windows are
  `NORMAL` windows in the same list and should behave the same; the test shell ran with `--no-x11`),
  multiple monitors/workspaces (only workspace index 0 was exercised), suspend/resume, the look of
  the indicator with a non-default theme or icon theme, and a real `kiply open` (the harness uses
  a stand-in launcher).
* Screenshots were checked in the headless shell (one 1280x720 virtual monitor, scale 1) and by
  looking at the images; HiDPI scaling, fractional scaling, several monitors and Xwayland windows
  were not exercised. A window whose shadow margin cannot be worked out is captured uncropped.
* The pause actions work through the ingest token only: if the daemon is older than the pause
  endpoint the click turns the indicator red with `Request rejected (HTTP 404)`.
* The indicator learns about the daemon from POSTs every 5 s: a pause that ends, or a daemon that
  dies, shows up within one heartbeat (a menu that is open refreshes the pause expiry itself).
* Time spent in the overview (Activities) is reported as `focus: null`: Mutter has no focused window
  there.
* Wayland does not expose pids of windows from other containers; `pid` may be a sandbox-local value
  or `null` for some Flatpak apps.
* Wayland clients do not report their own `wm_class`; Mutter fills it with the xdg-toplevel `app_id`
  (for example `org.gnome.Ptyxis`, `code`, `crx_<id>` for Chrome PWAs). X11 clients report the real
  WM_CLASS.
* A shell crash (or `kill -9`) leaves no `shutdown` sample; the daemon detects the gap (more than 20 s
  without samples). A normal disable, a log-out and a shell restart do send one.
* Any local process can listen on the daemon's port while the daemon is down and would then receive
  the token and the samples; that is inherent in the contract (a loopback HTTP daemon) and is why the
  daemon rotates the token only on request and the extension never follows redirects.
