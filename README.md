# Kiply

Kiply is a single-user, single-machine time tracker for people who log their hours in OpenProject. A small
local daemon notes which windows are open and focused (with just enough context to recognise the work: the
VS Code project, the Chrome site, the Teams chat, the terminal directory), detects meetings, and keeps it all in
a SQLite file on your computer. A web page served by the daemon on `127.0.0.1` shows your day and lets you
assign time to OpenProject work packages, once, through rules. Hours are sent to OpenProject only when you press
a button after reviewing a preview.

* Everything stays on your machine. The daemon listens on `127.0.0.1` only, there is no telemetry and the web
  page loads nothing from the internet. The only outbound traffic is to your OpenProject server.
* Python standard library only (3.10 or newer). No root, no containers, no build step.
* Nothing is written to OpenProject without your explicit action on a previewed plan, and anything that cannot
  be verified is blocked instead of allowed.

## How it works

```
  GNOME Shell extension ---- POST /api/ingest/window ----+
  (focus, windows, idle, lock)                           |
                                                         v
  Chrome extension --------- POST /api/ingest/browser -> Kiply daemon  (systemd USER service)
  (tabs, active tab, PWAs)       X-Kiply-Token           listens on 127.0.0.1:8731 only
                                                         |
  read-only helpers: pactl (microphone), camera, git,    |   facts, meetings        rules, manual assignments
  optional calendar (ICS)  -----------------------------+-> SQLite  ~/.local/share/kiply/kiply.db
                                                         |   (classification is computed when you look)
                                                         v
  your browser:  http://127.0.0.1:8731  <---- Authorization: Bearer <UI token> ----+
     Timeline | Assign | Rules | Push | Settings
         |
         '-- preview --> you review and press "Send to OpenProject" --> POST /api/v3/time_entries
                                                                          (only the saved, trusted host)
```

The collectors are two small extensions (GNOME Shell for windows, Chrome for tabs). They talk to the daemon
with the **ingest token**; the web page uses a different **UI token** that is never given to a collector. The
daemon is a per-user systemd service with a hardened unit (see "Safety rules and hardening").

## Requirements

| What | Needed for |
|---|---|
| Linux with a systemd **user** manager | the service (`systemctl --user`) |
| Python 3.10 or newer (`python3`) | everything (standard library only) |
| GNOME Shell 49, 50 or 51 | the window collector (the only way to see windows on Wayland) |
| Google Chrome or Chromium | the browser collector (loaded unpacked, Developer mode on) |
| An OpenProject account and API key | pushing hours |
| `pactl` (PipeWire or PulseAudio), `git`, `gh`, `notify-send`, `xdg-open` | optional: meeting detection, git evidence, GitHub pull request hints, outage notifications and the daily digest, opening the browser |

No `sudo` is ever used. If a tool is missing the installer carries on and `kiply doctor` tells you which
feature is affected.

## Install in 3 commands

From a checkout of this repository:

```
./install.sh --dry-run     # shows every file and command; changes nothing
./install.sh               # installs, starts the service and opens the web page
kiply doctor               # lists what is left to do (it is also printed at the end of the install)
```

Options: `--no-gnome-extension` (skip the window collector), `--no-open` (do not open the browser),
`--prefix DIR` (put the application and the launcher under `DIR` instead of `~/.local`; the service, desktop
entry and GNOME extension always go to their usual places under your home), `--yes` (do not ask for
confirmation). The same works through `make install ARGS="--yes"`; `make help` lists the other targets.

What it installs (all under your home directory):

| Path | What |
|---|---|
| `~/.local/share/kiply-app/` | the application (read-only at run time), including the Chrome extension and the install manifest |
| `~/.local/bin/kiply` | the launcher; it runs Python in isolated mode (`-I`) so `PYTHONPATH` or a stray `json.py` cannot hijack the daemon |
| `~/.config/systemd/user/kiply.service` | the hardened user service, enabled and started |
| `~/.local/share/gnome-shell/extensions/kiply@kiply.com/` | the GNOME extension, added to `enabled-extensions` (other entries are kept) |
| `~/.local/share/applications/kiply.desktop` | an application-menu entry that runs `kiply open` |
| `~/.config/kiply/` | configuration, tokens and the OpenProject key (mode 0700) |
| `~/.local/share/kiply/` | the database (mode 0700) |

The installer is idempotent: run it again to upgrade in place. Your configuration, tokens, key and tracked
time are never touched by an upgrade. It stops the service while it swaps the application and starts it again,
also when something fails half-way. If `KIPLY_CONFIG_DIR` or `KIPLY_DATA_DIR` is set when you run it, the
installer remembers the choice (the unit and the install manifest carry both, an `environment.d` entry carries
the config directory for the GNOME extension) and later runs inherit it. A port chosen with `KIPLY_PORT=NNNN
./install.sh` is written to `config.json` as `server.port` (other keys are kept), so the service, the extensions
and every `kiply` command you run later from any terminal use the same port; to change it afterwards, edit
`server.port` and restart the service. **It never prints the tokens.**

It refuses, and changes nothing, when Python is older than 3.10, when the port is taken by another program,
when `~/.local/bin/kiply` is not ours, when `config.json` is not valid JSON, when a path contains
characters that cannot be written safely into a unit file, or when the user systemd manager is not reachable.

## First-run checklist

`kiply doctor` shows the same list with a state per item. Do these once:

1. **Log out and back in (GNOME).** GNOME Shell discovers extensions only when it starts, so on Wayland the
   window collector stays inactive until the next login. (On X11 you can press Alt+F2, type `r`, Enter.) Until
   then the web page shows a "Finish setup" card for the window collector, and it ticks itself off when the
   collector connects.
2. **Load the Chrome extension.** Open `chrome://extensions`, switch on **Developer mode**, click **Load
   unpacked** and select `~/.local/share/kiply-app/chrome-extension`. It pairs itself: `install.sh`
   makes `pairing.json` in that directory a link to the daemon's `extension.json` and the extension reads it.
   If it shows a red `!`, run `kiply doctor` (check `pairing_json`; `./install.sh` again repairs the link) or open its
   options page and paste the URL and the token from `kiply show-token` (the extension only ever talks to
   `127.0.0.1` or `localhost`, also when you paste a URL). Keep Developer mode on (current Chrome disables
   unpacked extensions without it). **After an upgrade that changes the extension, reload it** on
   `chrome://extensions`: Chrome does not notice a changed file by itself, and the installer tells you when it
   is needed.
3. **Connect OpenProject.** Nothing is preconfigured: until the steps below are done OpenProject counts as not
   configured, exactly as with no API key (no OpenProject suggestions, no push).
   * **Trust the host** in a terminal: `kiply config trust-host openproject.acme.example` (use your own host). This is
     the only way to trust a host, and the key is only ever sent to trusted hosts.
   * **Set the URL** in the web page: Settings, OpenProject, OpenProject URL (for example
     `https://openproject.acme.example`).
   * **Add the API key** there: paste it and press Test. Or in a terminal: `kiply set-key` (hidden prompt;
     `--from-file PATH` or `--from-file -` for scripts). Create the key under *My account, Access tokens* in
     OpenProject (`<your OpenProject URL>/my/access_tokens`). The key is never an argument and never logged.
   * **Set the allowed projects** there: "Allowed projects (scope)" takes the ids of the root projects you work in
     (for example `100, 200, 300`); everything below them is included. Nothing can be pushed until it is set.
4. **Set up VS Code (optional, recommended).** Settings, Integrations, "Set up VS Code". It shows the exact
   change first, then adds a `window.title` that includes the folder name to
   `~/.config/Code/User/settings.json` (a timestamped backup is written next to it and an existing
   `window.title` is never overwritten). Without it, VS Code windows with several folders open are hard to tell
   apart. The "Finish setup" card and `kiply doctor` list this step, and the Timeline shows a dismissible
   reminder until it is done. A VS Code window with no folder (Untitled, Welcome) is recorded as VS Code with project
   "(none)" unless the folder is known.
5. **Set up Claude Code (optional).** Settings, Integrations, "Set up Claude Code..." shows the exact change to
   `~/.claude/settings.json` and the command that makes it: `kiply hook install` in a terminal (the background
   service is not allowed to write that file, see "Safety rules and hardening"). The command shows the same change,
   asks before writing, keeps a timestamped backup next to the file and its mode, and adds one `kiply hook` entry per
   event after your own hooks, which it never removes or reorders. Running it again changes nothing;
   `kiply hook uninstall` removes only Kiply's entries. `kiply doctor` says whether the hooks are installed.

## Daily use

* **Open it:** `kiply open` or the "Kiply" entry in the application menu. The command writes a
  single-use pairing code (valid for 60 seconds) and hands your browser a small private local page (mode 0600,
  in your runtime directory) that opens the web page with it, so the code is never on a command line where
  another user could read it. The page swaps the code for a session and removes it from the address bar. A
  wrong code does not use up the pending one. If `xdg-open` is missing or fails, the command prints the link
  instead (it holds the pairing code, not a token): open it within 60 seconds. An open tab that shows "Run
  `kiply open`" just needs that command again.
* **Assign.** On the Timeline, drag over a stretch of the day (or use the Assign view) and pick the work
  package. "Remember for the future (rule)" is on by default, so the same context is assigned automatically
  from then on, and changing a rule re-resolves history that has not been pushed. Every assign, ignore or delete
  shows an **Undo**. The dialog shows how much other time the choice also affects before you confirm. A rule made
  in the Assign view starts on the Monday of the earliest day it would claim (you can pick all history or a date
  instead), and the range picker has a "Last week" preset.
  Suggestions come from work-package references in titles, branches and URLs, from your own commits and from
  OpenProject (read only). Work packages outside the allowed projects are not suggested as confident matches.
* **Claude (optional).** In Settings, Claude, you can let Claude look at your activity and your OpenProject work
  packages and propose assignments, using **your own Claude account** (Claude Desktop or Claude Code; no API
  key, and Kiply never contacts Anthropic). It is off until you turn it on. Connect it once:
  `claude mcp add --scope user kiply -- kiply mcp` for Claude Code, or paste what `kiply mcp --config` prints
  into Claude Desktop's configuration. Then ask Claude, for example, to propose the assignments of yesterday (or use its
  prompt `kiply_assign_day`): it reads the day, learns from the days you already assigned, and leaves proposals.
  Each proposal says whether it is a **permanent rule**, **this day only** or **only a stretch of the day**, how
  sure Claude is and why. They wait on the Assign tab, where you accept, edit or reject them (every accept has an
  Undo). Claude can also propose a range to push, optionally with a short English comment for its entries
  (what the time was, from the activity it read); it only fills in the Push view, where the comments are yours to
  edit like any other, and the preview and the confirmation stay yours. Nothing marks a comment as written by
  Claude, and it reaches OpenProject only if you send the push. **Claude cannot assign, change a rule or write to OpenProject**, and it only runs when
  you start it. Apps listed under "Apps hidden from Claude" are never shown to it.
* **Meetings.** A detected meeting has its own lane on the Timeline, and it stays one meeting while you share your
  screen or work in another window: as long as the call's window or tab is open (in front or not) and the browser
  or the call app still uses your microphone or camera, the call goes on. That never starts a meeting by itself.
  Whatever you have in front during a meeting is **part of the meeting**, so no minute is assigned twice: the
  Timeline draws it under a band of the meeting colour, the Assign tree lists it under the meeting, without a
  checkbox, as "included in the meeting", and assigning the meeting assigns that time too. To assign that work on
  its own instead, turn off "A detected meeting overrides the window in front" in Settings, Meetings (meetings then
  only inform). A meeting is named after the calendar event it overlaps most; two meetings back to back are told
  apart by a new meeting name or by the next calendar event. The permanent rule offered for a meeting matches its
  whole title, with dates and numbers as wildcards ("Weekly sync *"). A call that an earlier version stored as
  several pieces is joined into one when the daemon starts.
* **Claude Code sessions (optional, informative).** With the hooks installed (first-run step 5), the Timeline shows a
  "Claude Code" lane below the meetings: when Claude Code was working on an answer (from your prompt until it
  stopped) and in which project and branch. The lane **adds no time**: it is not in any total, it cannot be
  assigned and it is never pushed; your time is still what was in front of you. It is evidence only: when time is
  unassigned (VS Code "(none)", a docs site) while Claude worked in a repository, the details panel says so, and the
  Assign view suggests the work package the branch names ("Claude Code worked in atlas (task/apex-17-export)"),
  never as a confident match and never assigning anything by itself. While tracking is paused nothing is
  recorded; add `claude-code` to the ignored applications (Settings, Tracking) to stop it without removing the
  hooks.
* **Week view.** The Timeline's week view adds a table of time by work package, and "Never record this..." on a
  slice adds a site or an application to the ignore lists and offers to remove what is already stored.
* **Screenshots (optional, off by default).** Turn them on in Settings, Screenshots, and Kiply keeps a small
  picture of the focused window now and then, to help you remember what a stretch of time was: about 30 seconds
  after you settle on a task, then every 15 minutes while you stay on it (at least 2 minutes apart). They are shown
  as thumbnails in the Timeline's details and selection panels; click one to see it larger. Each is a JPEG at most
  1280 pixels wide (usually 100 to 300 KB) plus a small thumbnail. Only the GNOME extension takes them, so they
  need it (and a log-out and in after an update).
* **Rules.** The Rules view lists each rule with its matcher, target and the time it matched in the last 30 days.
  You can disable, edit or delete a rule there. A line at the top says how many rules need attention ("Show them"
  filters the list): a rule that never matched anything (a typo in a project name, say), one that another rule or
  your day assignments always beat, one whose work package is closed, unknown or outside the allowed projects, or
  a branch link Kiply cannot watch. Each rule also says which other rules match the same time. "Check work
  packages with OpenProject" reads the rules' work packages again.
* **Suggest-only rules.** A rule's action can be "Suggest only": it never assigns anything. The time it matches
  stays unassigned and shows up in the Assign view under "From your suggest-only rules" (and in Claude's
  suggestions), and one click on Accept assigns exactly that time to the rule's work package, with an Undo. Use it
  for activity that is usually, but not always, the same task.
* **Link this branch.** On a branch row of the Assign view (or a suggestion for one branch, or a Timeline block
  on a branch), "Link branch..." makes a rule for that branch of that repository in any app (editor, IDE,
  terminal) and the work package you choose; the one the branch name refers to (task/apex-17-export: APEX-17) is
  preselected. The rule ends by itself when Kiply sees the branch merged into main, master, dev or develop (or
  origin/HEAD), or deleted: from the next day on it no longer applies, and the time before keeps its work package.
  Kiply only reads the repository (git for-each-ref and merge-base); it never writes to it or to any git
  configuration. The repository must be under your git roots (Settings, Git).
* **Push, with a preview.** Open Push, choose the range and press "Preview hours". Per day you see tracked time,
  what would be pushed after rounding, the daily cap, hours already logged in OpenProject, warnings and errors.
  You can edit minutes, comment and activity per entry. "Send to OpenProject" opens a confirmation that
  summarises the entries, and only then are time entries created. Today is excluded unless you switch it on.
  History lets you verify entries against OpenProject (up to 400 days back) and release a push that did not
  happen. **The very first push is limited to one entry** (see below).
* **Pause.** From the GNOME top-bar indicator (Pause 30 minutes, Pause until tomorrow), the page header, or
  the terminal: `kiply pause 30m` (also `2h`; between 1 minute and 24 hours), `kiply pause
  until-tomorrow`, `kiply resume`.
* **Tracking schedule (optional, off by default).** In Settings, Tracking, "Only record during set hours" limits
  recording to the days and hours you choose (by default Monday to Friday, 08:00 to 19:00, once you turn it on).
  Outside them Kiply records nothing, exactly as during a pause; the page header, the GNOME indicator and the
  Chrome extension's tooltip say "Outside schedule until" the next start. Hours can run past midnight (22:00 until
  06:00), and they follow your computer's clock, also on the days the clock changes. Resume does not start
  recording outside the hours: change or turn off the schedule instead.
* **Daily digest (optional, off by default).** In Settings, Notifications, "Send a summary of my day" sends one
  desktop notification a day at the time you choose (18:00 by default): the time tracked, how much of it is
  assigned and unassigned, the three contexts with the most time and what is ready to push. It is not sent on a
  day with nothing tracked or on a day your tracking schedule leaves out, and it waits while the screen is locked.
* **Keys in the page:** left and right arrows change the day, `t` is today, `a` assigns the selection, `g p`
  opens Push, `?` shows help.

## Command line

| Command | What it does |
|---|---|
| `kiply open` | pairs the browser with the daemon and opens the web page |
| `kiply doctor [--json] [--skip-op-test]` | checks service, port, tokens, extensions, OpenProject, optional tools, permissions; exit 0 all good, 1 something to do, 2 an error |
| `kiply show-token` | prints the **ingest** URL and token (for the Chrome options page); asks first, `--yes` to skip the question |
| `kiply hook [install\|uninstall] [--yes]` | without an argument it is the Claude Code hook (Claude Code runs it, you do not; it reads the event on stdin, sends one request to the daemon and always exits 0 silently); `install` / `uninstall` add or remove Kiply's entries in `~/.claude/settings.json` after showing the change and asking (`--yes` to skip the question) |
| `kiply mcp [--config]` | the Claude connection (a Model Context Protocol server on stdio); Claude starts it, you do not. `--config` prints how to connect Claude Code and Claude Desktop |
| `kiply rotate-tokens` | replaces the ingest, UI and MCP tokens and tells the running daemon (SIGHUP through systemd); the extensions re-read their pairing file (a link to `extension.json` for Chrome) |
| `kiply set-key [--from-file PATH]` | stores the OpenProject key (mode 0600) after testing it; a key OpenProject rejects is stored only if you confirm, a key that cannot be tested yet (no URL set, host not trusted, OpenProject unreachable) is stored and it says so |
| `kiply pause DURATION` / `resume` | pause tracking: `30m`, `2h`, `until-tomorrow` / end a pause (outside your tracking schedule it says when recording starts) |
| `kiply config trust-host HOST` | trusts an OpenProject host, so the API key may be sent to it; the only way to add one (interactive on purpose) |
| `kiply serve [--port N]` | runs the daemon in the foreground (this is what the service runs); `--port` listens on N instead of `server.port` for this run only |
| `kiply version` | prints the version |

## Safety rules and hardening

These are enforced by the daemon, not just by the page:

* **Only on your action, after a preview.** A push needs `confirm: true` on a plan the daemon built itself.
  Times and work packages come from the stored plan, never from the request. A request that times out is
  never retried automatically: it is marked "unknown" and reconciled by looking at OpenProject.
* **Working days only.** Weekend dates are blocked unless you enable `push.allow_weekends` or override that one
  entry; days in the future are always blocked. Holidays and personal leave are detected from OpenProject, and
  such a day (or a weekday with under an hour tracked) needs a per-day "this is a normal working day"
  confirmation.
* **Daily cap of 8.5 hours** by default (`push.max_hours_per_day`), counted in whole minutes against what OpenProject
  already has for that day. If OpenProject cannot be asked, the day is blocked. Raising the cap above 8.5 h
  needs an explicit safety confirmation.
* **Scope.** Only work packages under the allowed OpenProject projects (and their descendants), and only where
  OpenProject says you can log time, checked afresh at preview and again at execute. A failed check means
  "out of scope". Overrides are per entry, confirmed, recorded and never saved. While no allowed projects are set
  (the default) nothing can be pushed at all, and no override changes that.
* **English only.** Everything written to OpenProject must be English. Generated comments contain only app
  names, a project or site name and "Meeting (Teams)". A comment you wrote that looks Spanish needs an explicit
  acknowledgement.
* **One entry per day, work package and activity**, rounded once per day (`push.round_minutes`, default 15),
  with small remainders carried over rather than lost or double counted. Pushing the same day in several
  steps cannot inflate it: what an earlier push rounded up is taken off the next preview.
* **No double entries.** A row that is being sent right now cannot be released or marked by hand; the page
  offers only Refresh for it. Releasing an unresolved push is refused when OpenProject already holds an entry
  that looks like it (same day, work package and minutes); the page then lists the entries and offers "Mark as
  created" with one of them, or a second, explicit confirmation to release anyway. Marking a push as created
  checks that the entry exists, belongs to you and matches the push; if it does not match, the page names what
  differs and asks for a second confirmation.
* **The key** is stored only in `secrets.json` (0600), is never returned by the API and is only ever sent to
  the trusted hosts in the configuration (`openproject.trusted_hosts`, empty until you add one). Adding one needs
  `kiply config trust-host`, which asks you to retype the host.
* **The first real push is one entry.** The request format was verified against the API documentation and a
  read-only study, not against a write, so until one entry created by Kiply exists the daemon refuses to
  send more than one at a time (`push.first_push_single_entry`, on by default; edit it in `config.json`). Send
  one small entry, inspect it in OpenProject, then push the rest.

The systemd unit applies `UMask=0077`, `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=strict` (writable: the
config and data directories, plus `~/.config/Code/User` for the "Set up VS Code" button, only if it exists; the
Chrome extension directory is not writable for the daemon, its `pairing.json` is a link made by `install.sh`;
`~/.claude` is not writable for it on purpose, because Claude Code runs the commands its settings name outside any
sandbox, so `kiply hook install` makes that change from your terminal), `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`,
`LockPersonality` and `RestrictNamespaces`. Home stays readable on purpose (repositories, VS Code storage).
The unit file explains each directive and its cost. The installer checked the unit offline with
`systemd-analyze`; to check on your own machine that the tools the daemon uses still work under it, run
`packaging/verify-sandbox.sh` (it prints the command) and then `packaging/verify-sandbox.sh --run`, which starts
one short-lived transient unit and touches neither the service nor your data.

## Privacy

What is stored, in `~/.local/share/kiply/kiply.db` (mode 0600, directory 0700):

* the focused application and, after classification, a context such as a VS Code or IDE project (VS Code, Cursor,
  Windsurf, the JetBrains IDEs, Zed, Sublime Text, Eclipse, Qt Creator, Arduino IDE, GNOME Text Editor), a repository,
  a browser domain, a Teams chat or channel name, or a terminal working directory;
* window titles only where the classifier keeps them. A mail client (Outlook, the app and every Outlook-on-the-web
  page; Gmail in Chrome; Thunderbird, Evolution and Geary) is stored as a section (Mail, Calendar...), never with its
  window title. While "Record the subject and recipients of the mail I have open" is on (Settings, Tracking; on by
  default) Kiply also keeps the subject and the recipients of the message you have open, shown as
  `Subject (To: name@example.com)` (or by name when Outlook shows only names). Thunderbird, Evolution and Geary give
  the subject only, from their window title; Gmail gives the subject in its page title; the Chrome extension reads
  the recipients (To and Cc) from the Outlook and Gmail pages, and the subject from the Outlook page, never the body,
  the sender or the attachments. Turn the setting off and the extension stops reading mail pages, the daemon refuses
  what it is sent and no subject is taken from a window title; what was already recorded stays until the retention
  period purges it or you scrub it. In the same way, while meetings are enabled the extension reports from a Teams page
  (Teams on the web, also as an installed app) only whether you are in a call, the name of the meeting and the page
  title when the call started (a 1:1 call is named after the chat it was started from; that title is not stored), so
  that the call is recorded as a meeting with that name; it never reads the chat messages, the people or the shared
  content. A terminal title is kept only when it is a plain prompt (`user@host:path`), never
  when a command is typed after it. The directory of a prompt is used only when its host is this computer: Toolbx
  and Distrobox containers count as this computer (the names of your Podman containers are read from Podman's own
  list), and Settings, Tracking, Advanced takes other host names (`tracking.local_hostnames`). Chrome pages that match no known pattern are stored without a title unless
  you turn `tracking.store_unmatched_browser_titles` on. In a URL at most four path segments are kept, never a
  query or fragment, and a segment that looks like an identifier or a secret becomes `*`;
* open windows and tabs (the inventory behind "Open windows"), meeting intervals, optional git commit evidence,
  your rules and manual assignments, and a ledger of what was pushed;
* only if you install the Claude Code hooks (off by default): when Claude Code was working, as spans with the folder
  it worked in and, read from that folder, the repository, project and branch. For each event (session start,
  prompt submitted, tool used, answer stopped, session end) the hook sends the daemon on 127.0.0.1 only the time, the
  event name, the folder and a salted hash of the session id (the salt, `agent-salt`, never leaves the config
  directory). It never reads or sends your prompts, Claude's answers, the transcript or its path, or what the tools
  read, run or write;
* only if you turn screenshots on (Settings, Screenshots; off by default): JPEG pictures of the focused window in
  `~/.local/share/kiply/screenshots/` (files 0600, directories 0700), never of the whole screen. None is taken of
  "Private" activity (password managers, incognito windows, your ignore lists), while you are idle, the screen is
  locked or tracking is paused, of the applications and sites you exclude there, or during meetings unless you
  allow it. A screenshot can show anything that was on the window, so keep this off if that matters to you.

What is never read (screenshots aside, when you turn them on): message, mail or chat content (the subject and
recipients of the open mail message, in every mail client above, and the name of a Teams meeting are the only
exceptions; mail bodies and attachments are never read), browsing history, password stores.

If you turn on Claude (Settings, Claude), what Claude reads through `kiply mcp` is the activity tree you see in the
Assign view (application, project, site and page names, with their times), what earlier days were assigned to, your
rules and the subjects of your OpenProject work packages. It never includes the OpenProject key, the tokens or
Teams and mail window titles (those are not stored); with the mail setting on it does include the mail subjects
and recipients, so hide the mail apps (Outlook, Gmail, Thunderbird, Evolution, Geary) from Claude if you do not want
that. That text is sent to Anthropic by the Claude app, under the
terms of your Claude account; Kiply itself sends nothing. Hide an application from Claude with "Apps hidden from
Claude", or switch the access off, which stops it at once. Camera and microphone are
only checked for "is something using it", never opened.

The daily digest (off by default) shows the names of your three largest contexts (a project, a site, a meeting)
in a desktop notification. They are passed to `notify-send` on its command line, which other users of the same
computer can see while it runs.

Redaction happens at the source, before anything is written. By default `bitwarden`, `keepassxc`, `1password` and
`seahorse`, plus `accounts.google.com` and `bitwarden.com`, are recorded as "Private". Incognito and private
browser windows are recorded as "Private" too. A "Private" row keeps no title, URL, window class, application
id or process id. Add your own applications, domains and title patterns (case-insensitive globs) in Settings,
Tracking. After saving them the page offers to remove matching data that is already stored.

A few settings can only be changed by editing `~/.config/kiply/config.json`, because the page does not offer
them: extra incognito markers (`tracking.incognito_markers`), `tracking.store_all_terminal_titles`,
`push.first_push_single_entry` and the trusted OpenProject hosts (use `kiply config trust-host`). The Teams
and Outlook title patterns are edited in Settings, Meetings.

Retention: segments and Claude Code spans are kept for 180 days (`tracking.retention_days`) and the window and tab inventory for 30
days. Screenshots are kept for 30 days and at most 1000 MB in total by default, the oldest deleted first; change
both in Settings, Screenshots, where you can also delete the older ones or all of them at once. The daemon purges daily and compacts the database monthly. In Settings (data location and purge) you can purge before a date
(with a dry run that tells you how much assigned but unpushed time would be lost) or scrub a string. **A scrub
keeps your time:** every row whose title or URL contains the string becomes "Private" time with the same start
and end, so your totals do not change but the text is gone (the matching open-window, tab, evidence and cache
and Claude Code span rows are deleted, and so are the screenshots of the matching activity or taken while a
matching title was on screen, Claude's proposals that mention the string and the Undo records of rules that contain
it). Purging also deletes the screenshots of the purged days. Purging and scrubbing never delete your rules, manual
assignments or the push ledger; a
scrub tells you which rules still contain the text.

Files are mode 0600 and directories 0700. The tokens, the key and the database are not synced anywhere. The
ingest token goes to the collectors; the UI token stays between the daemon and your browser session; the MCP token
is read only by `kiply mcp` and opens only the Claude routes (never the web UI, never a push).

## Troubleshooting

| Symptom | What to do |
|---|---|
| `kiply: command not found` | `~/.local/bin` is not on your `PATH` (the installer says so). Add it, or run `~/.local/bin/kiply`. |
| The page says "Run `kiply open`" | That is the normal state of a tab with no session. Run `kiply open`. The code lasts 60 seconds and works once. |
| `kiply open` says Kiply is not running | `systemctl --user status kiply`, then `journalctl --user -u kiply -n 50`. The log has no titles, URLs or tokens. |
| `./install.sh` says the port is in use | Another program owns `127.0.0.1:8731`. Stop it, or choose a port: `KIPLY_PORT=8800 ./install.sh`, or `server.port` in `config.json`. |
| The "Finish setup" card still lists the window collector | Log out and back in once. Then `kiply doctor`; `gnome-extensions info kiply@kiply.com` shows the state. The installer adds your running Shell version to the installed copy's `metadata.json`; after a GNOME upgrade run `./install.sh` again. |
| Chrome extension shows a red `!` | It cannot reach the daemon or the token is wrong. Check `kiply doctor` (`pairing_json`), reload the extension, or paste the URL and `kiply show-token` into its options page. After `rotate-tokens` it re-reads the pairing file by itself. |
| Chrome extension is disabled after a restart | Developer mode was switched off, and current Chrome then disables unpacked extensions. Switch it on again. |
| No meetings are detected | `pactl` is missing or cannot see the audio server. `kiply doctor` and `packaging/verify-sandbox.sh --run` show which. Chrome's microphone cannot be tied to a tab, so the daemon joins it with window data. |
| OpenProject is "not configured" (no suggestions from it, Push refuses) | Do step 3 of the First-run checklist: trust the host, then set the URL, the API key and the allowed projects in Settings, OpenProject. |
| OpenProject says the key is not accepted | `kiply set-key` again. An error mentioning an untrusted host means the host of `openproject.base_url` is not in `openproject.trusted_hosts`: `kiply config trust-host openproject.acme.example` (your own host). |
| Preview shows a blocked day | Read the day's message: cap reached, cannot verify hours already logged, looks like a holiday (confirm the day), or weekend. Blocked entries are never sent. |
| A push is stuck on "unknown" | The request may or may not have arrived. Open Push, History and press "Re-check" on the row: OpenProject is asked once and the row is settled only when exactly one entry matches (for about two minutes after the push it answers "try again in a few minutes"; "Mark as created" works at once). Otherwise find the entry in OpenProject and use "Mark as created" with its id, or "Mark as not created" if there is none. If that is refused because OpenProject already has an entry that looks like the push, that entry is probably the push. A row shown with Refresh only is still being sent. |
| The service fails with status 226 (NAMESPACE) | A path in `ReadWritePaths` could not be mounted. The unit re-creates the config and data directories before every start; `journalctl --user -u kiply -n 50` shows which path is the problem. |
| Nothing is recorded at some hours, and the header says "Outside schedule" | The tracking schedule is on (Settings, Tracking). Change its days and hours or turn it off; Resume does not override it. |
| A desktop notification never comes | The daemon sends one `notify-send` per outage (and the daily digest, if you turned it on), only while the session is unlocked. Check `notify-send test` works in your session and `session_bus` in the probe output. |

`kiply doctor` is the first thing to run; it never prints a token or a title.

## Uninstall

```
./uninstall.sh                 # removes the service, launcher, application, GNOME extension, desktop entry
./uninstall.sh --purge-data    # ALSO deletes config, tokens, the OpenProject key and the database (asks first)
```

`uninstall.sh --dry-run` lists what would be removed. It reads the install manifest and checks every path
against the shape it expects before deleting anything; every other entry in `enabled-extensions` is kept. A
copy of it is kept in the application directory, so it still works after the checkout is deleted; that copy
knows the `--prefix` it was installed under. Run from the checkout after an install with `--prefix DIR`, pass the
same `--prefix DIR` (without it, it names the right prefix and stops, changing nothing). It also takes back the
`integrations.chrome_extension_dir` and the `server.port` the installer wrote to `config.json` (the port only while
it still holds the value the installer wrote). Your data
stays unless you pass `--purge-data` and confirm; even then a config or data directory you chose yourself
(`KIPLY_CONFIG_DIR`, `KIPLY_DATA_DIR`) loses only the files Kiply wrote there, and is removed only when that
leaves it empty. Remove the Chrome extension from `chrome://extensions`
yourself.

## Development

```
make test                  # tests/run_all.sh: the python, web, chrome and gnome-unit stages (no browser, no GNOME session)
make test-python           # python3 -I -W error::ResourceWarning -m unittest discover -s tests
make test-install          # installer, sandbox probe and CLI tests
make lint                  # bash -n, Python syntax check, shellcheck when installed
tests/run_all.sh --e2e     # also the heavy throw-away GNOME Shell and Chrome harnesses
```

Rules for tests: they run against temporary directories (`KIPLY_CONFIG_DIR`, `KIPLY_DATA_DIR`), never
against the real OpenProject (use `tests/fake_op_server.py` with `KIPLY_ALLOW_INSECURE_OP=1`), never
touch your GNOME settings, Chrome profile or systemd, and close every database connection. The install and CLI
tests run the scripts with a PATH that holds only logging shims for `systemctl`, `gsettings`,
`gnome-extensions`, `gnome-shell`, `xdg-open`, `notify-send`, `loginctl`, `pactl`, `git` and `systemd-run`.

Two optional test variables: `KIPLY_DATAVIZ_DIR` (a directory holding `scripts/validate_palette.js`, the palette
check of `tests/js`; the test is skipped, with the reason, without it) and, for the Chrome end-to-end suite,
`KIPLY_EXT_DIR` and `KIPLY_FAIL_FAST` (see `chrome-extension/README.md`).

A script that decides from `systemctl --user is-active` must read the printed word, not the exit code: for a
unit that is not installed yet it prints `inactive` and exits 4 (3 on older systemd), which the exit code alone
cannot tell apart from "no user manager".

To run the daemon from the root of a checkout without installing anything:

```
export KIPLY_CONFIG_DIR=$(mktemp -d) KIPLY_DATA_DIR=$(mktemp -d) KIPLY_PORT=8799
python3 -m kiply serve
```

Layout:

```
kiply/                the Python package: config, db, model, timeutil, sessionizer, meetings, enrich/, rules,
                      resolver, suggest, rulehealth, openproject, pushplan, api (every endpoint handler and the route table),
                      server (the HTTP layer only), app, cli, web/ (the vanilla JS page)
gnome-extension/      the GNOME Shell window collector (pack.sh builds it, never plain "gnome-extensions pack")
chrome-extension/     the Manifest V3 browser collector
install.sh uninstall.sh Makefile
systemd/              the unit template; packaging/ holds the launcher, desktop and environment.d templates,
                      the install helper (kiplyinstall.py) and the sandbox probe (verify-sandbox.sh)
tests/                one test_<module>.py per module, shared fixtures, run_all.sh
docs/                 SPEC.md (the specification), CONTRACT-ingest.md (collector protocol)
```

## Known limitations

* **Linux and GNOME only** for the window collector; it was developed and tested on GNOME Shell 51.1. Versions
  49 and 50 are declared but not verified. KDE, X11-only desktops and other browsers are not supported.
* **GNOME needs one log-out and log-in** after the first install (and after the extension is updated), because
  Shell loads extensions at start only. The Chrome extension is loaded unpacked, by hand, with Developer mode on.
* **The systemd sandbox was checked offline only** (`systemd-analyze verify` and `security --offline`).
  That `pactl`, `notify-send` and the session bus work under it has not been observed from the installer; run
  `packaging/verify-sandbox.sh --run` once on your machine.
* **Writing to OpenProject is unverified against a real write.** The payload follows the API documentation and
  a read-only study. Make the first push a single small entry and look at it in OpenProject.
* **Outlook message details** (subject and recipients) were written without access to a live Outlook page: the content
  script looks for a heading in the reading pane and a labelled subject box in the compose form, and Outlook's markup is
  not documented and can change. When it finds nothing Kiply records the section only. The extension's options page
  (Mail message) says whether the last Outlook or Gmail page gave a subject and recipients and which strategy matched.
* **Gmail recipients** are read from Gmail's markup, which is not documented and can change; when the content
  script finds nothing Kiply records the subject of the page title only (and the section only while the tab is not
  known).
* **Editor and mail window-title formats** (JetBrains IDEs, Zed, Eclipse, Qt Creator, Arduino IDE, GNOME Text
  Editor, Thunderbird, Evolution, Geary) were read in the applications' sources, not observed live; Sublime Text's
  and Gmail's label and search titles were not verified at all. A title that matches nothing fails safe: an editor
  is filed under the project "(none)", a mail client under its section without a subject. A Thunderbird folder of an
  account that is not named by its address, an Evolution folder with no unread mail and a name Kiply does not list,
  and a Gmail label without unread mail are read as a subject.
* **Teams, Outlook, Meet and Zoom window-title formats** were not verified against the live applications. The
  Teams and Outlook patterns are editable in Settings, Meetings, which also lists the titles that matched nothing
  (memory only, and an Outlook entry can be a mail subject) with a "Start pattern" button; a pattern the page
  judges too slow to be safe is refused with a reason. A Teams window title counts only as weak evidence, so without
  the Chrome extension a Teams call is detected when the microphone and the speaker of a call app are in use for a
  couple of minutes, unless you add a strong pattern there; a browser page for a meeting room alone never makes a
  meeting. With the extension, a Teams page that is in a call says so itself and the call is a meeting after 15 s,
  with no microphone needed; its name is read from the meeting chat, so it is only known once that chat has been
  opened during the call (the markup of Teams was observed on one interface language and is not documented).
  Teams counts a new call each time it redraws its call controls, so a new call alone does not start a new
  meeting: two calls less than 45 seconds apart, with no new meeting name and no next calendar event, are
  recorded as one meeting.
* **Branch links end by the day, and only on merges git can see.** A link ends on the day Kiply notices the merge or
  the deletion (it checks every 2 minutes while it runs), so later work on the branch that day still counts for its
  work package. A squash or rebase merge leaves the branch's own commits outside main, so such a link ends only when
  you delete the branch. Linking a branch that was already merged and has no new commit works the same way.
* **Claude Code spans are approximate.** Kiply sees hook events, not Claude's work itself: a span runs from the
  prompt to the answer's stop, kept alive by tool events. An answer you interrupt (Esc) sends no stop, so it ends at
  its last event; when a single tool call runs for more than 30 minutes with no other event, the span ends at the event before it.
  Time of a session whose events arrive while tracking is paused is not recorded. The hook formats were checked
  against the Claude Code hooks documentation, not observed with every Claude Code version.
* **Everything about writing to OpenProject was exercised against a fake server only**, as were the installer
  against shimmed tools and the sandbox against an offline check.
* **Camera detection** degrades to "unknown" for sandboxed applications (the daemon never opens video devices
  to probe them).
* **One user, one machine, one OpenProject account.** There is no multi-user or remote mode and there will not
  be. The daemon refuses any Host header other than `127.0.0.1` or `localhost` on its port.
* **Changing the daemon's port or config directory later** needs a re-run of `./install.sh` so the unit, the
  GNOME extension environment and the manifest agree.
* **An unusual home directory** (spaces, quotes or control characters in the path) is refused by the installer
  rather than risk writing a broken unit.
