// Kiply window collector for GNOME Shell (49, 50, 51).
//
// Watches the focused window, the open windows, idle time and screen-lock state and reports
// them to the local Kiply daemon over HTTP on 127.0.0.1 (POST /api/ingest/window, see
// docs/CONTRACT-ingest.md). Nothing is sent anywhere else, window titles are never logged.
//
//  * change events (focus, title of the focused window, window list, lock state) are coalesced
//    and posted at most once every ~500 ms;
//  * a heartbeat is posted every 5 s even if nothing changed;
//  * the full window list is included whenever it changed and at least every 30 s;
//  * a final 'shutdown' sample is sent from disable() and when the shell shuts down;
//  * a panel indicator (indicator.js) shows whether the daemon is reachable / paused / rejecting,
//    and offers Open Kiply, Pause 30 min, Pause until tomorrow and Resume;
//  * when the daemon's answer asks for it (the user turned screenshots on in Kiply), a screenshot of
//    the focused window is taken (screenshot.js) and sent to the daemon, but only if that window and
//    its title are still the ones of the sample the daemon answered.
//
// Events only wake the collector up: what actually changed is decided by comparing the new
// snapshot with the one in the previous sample, so noisy signals cost nothing.

import GLib from 'gi://GLib';
import Meta from 'gi://Meta';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {KiplyIndicator} from './indicator.js';
import {openKiply} from './launch.js';
import {clipTitle, limitWindows} from './payload.js';
import {captureFocusedWindow, toBase64} from './screenshot.js';
import {Sender, flushBlocking, flushFinal} from './sender.js';
import {StatusModel} from './status.js';

const PROTOCOL_VERSION = 1;
const HEARTBEAT_MS = 5000;
const WINDOWS_REFRESH_MS = 30000;
const COALESCE_MS = 50;
const MIN_CHANGE_INTERVAL_MS = 500;
const SHUTDOWN_FLUSH_MS = 1500;
const MAX_TRANSIENT_DEPTH = 8;

// Expected, transient conditions (daemon not running yet) are warnings; errors are bugs.
function log(level, message) {
    if (level === 'error')
        console.error(`Kiply: ${message}`);
    else if (level === 'warn')
        console.warn(`Kiply: ${message}`);
    else
        console.log(`Kiply: ${message}`);
}

function monotonicMs() {
    return GLib.get_monotonic_time() / 1000;
}

/**
 * Windows of type NORMAL only: panels, docks, desktop, popups, tooltips, dialogs, ... are skipped.
 *
 * @param {Meta.Window} win
 * @returns {boolean}
 */
function isTrackable(win) {
    return win.get_window_type() === Meta.WindowType.NORMAL && !win.is_override_redirect();
}

/**
 * Contract representation of a window.
 *
 * @param {Meta.Window} win
 * @returns {object}
 */
function describeWindow(win) {
    const pid = win.get_pid();
    return {
        id: Number(win.get_id()),
        wm_class: win.get_wm_class() || null,
        app_id: win.get_gtk_application_id() || win.get_sandboxed_app_id() || null,
        title: clipTitle(win.get_title() ?? ''),
        pid: pid > 0 ? pid : null,
        workspace: win.is_on_all_workspaces() ? null : (win.get_workspace()?.index() ?? null),
        minimized: !!win.minimized,
    };
}

export default class KiplyExtension extends Extension {
    enable() {
        this._enabled = true;
        this._shutdownSent = false;
        this._model = new StatusModel();
        this._indicator = null;
        this._sender = new Sender({
            log,
            // A restarted daemon has lost our window list: send it again with the next sample.
            onRecover: () => {
                this._forceWindows = true;
            },
            onResult: result => this._onResult(result),
            onScreenshotRequest: (request, sample) => this._screenshot(request, sample),
        });
        this._shooting = false;
        this._signals = [];
        this._tracked = new Map();
        this._heartbeatId = 0;
        this._changeId = 0;
        this._last = null;
        this._lastBuildMs = 0;
        this._lastWindowsMs = 0;
        this._forceWindows = true;

        try {
            this._createIndicator();
            this._connectSignals();
            this._emit('startup');
            this._heartbeatId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, HEARTBEAT_MS, () => {
                this._emit('heartbeat');
                return GLib.SOURCE_CONTINUE;
            });
            GLib.Source.set_name_by_id(this._heartbeatId, '[kiply] heartbeat');
        } catch (e) {
            console.error(`Kiply: failed to start: ${e.message}`);
            this._teardown();
            this._destroyIndicator();
            this._sender.destroy();
            this._sender = null;
            this._model = null;
            this._enabled = false;
            throw e;
        }
        log('log', 'enabled');
    }

    disable() {
        if (!this._enabled)
            return;
        this._enabled = false;

        // 1. Stop everything that could produce new samples.
        this._teardown();
        this._destroyIndicator();

        // 2. Final sample. The detached flush owns its own session and gives up quickly, so it
        //    does not keep any extension state alive.
        if (!this._shutdownSent) {
            try {
                const pending = this._sender.takeQueue();
                pending.push(this._makeSample('shutdown', null, [], this._isLocked()));
                flushFinal(pending, log).catch(() => {});
            } catch (e) {
                console.error(`Kiply: could not send the final sample: ${e.message}`);
            }
        }

        // 3. Release the rest.
        this._sender.destroy();
        this._sender = null;
        this._model = null;
        this._last = null;
        this._tracked = null;
        this._signals = null;
        log('log', 'disabled');
    }

    // ------------------------------------------------------------------ panel indicator

    /**
     * The indicator is a convenience: if the panel refuses it, collection must carry on.
     */
    _createIndicator() {
        try {
            const control = payload => this._sender?.control(payload);
            this._indicator = new KiplyIndicator({
                open: () => openKiply(log, error => {
                    if (error)
                        Main.notify('Kiply', error);
                }),
                pause: minutes => control({v: PROTOCOL_VERSION, action: 'pause', minutes}),
                pauseUntilTomorrow: () => control({v: PROTOCOL_VERSION, action: 'pause', until: 'tomorrow'}),
                resume: () => control({v: PROTOCOL_VERSION, action: 'resume'}),
                // Reflect a pause that expired since the last answer.
                refresh: () => this._renderIndicator(),
            });
            Main.panel.addToStatusArea(this.uuid, this._indicator);
            this._indicator.setLocked(this._isLocked());
            this._renderIndicator();
        } catch (e) {
            console.error(`Kiply: could not add the panel indicator: ${e.message}`);
            this._destroyIndicator();
        }
    }

    _destroyIndicator() {
        const indicator = this._indicator;
        this._indicator = null;
        indicator?.destroy();
    }

    _renderIndicator() {
        if (this._indicator && this._model)
            this._indicator.update(this._model.snapshot());
    }

    _onResult(result) {
        if (!this._enabled || !this._model)
            return;
        this._model.apply(result);
        this._renderIndicator();
    }

    /**
     * Is the focused window still the one, with the same title, that `sample` reported (and the daemon asked a
     * screenshot of)? A window or tab switch in between means the picture would show something else.
     *
     * @param {string} windowId - the request's window id
     * @param {object} sample - the delivered sample whose answer carried the request
     * @returns {boolean}
     */
    _sameFocus(windowId, sample) {
        if (!this._enabled || this._isLocked() || !sample?.focus || String(sample.focus.id) !== windowId)
            return false;
        const win = this._focusWindow();
        return !!win && String(win.get_id()) === windowId && clipTitle(win.get_title() ?? '') === sample.focus.title;
    }

    async _screenshot(request, sample) {
        if (this._shooting || !this._sameFocus(request.windowId, sample))
            return;
        this._shooting = true;
        try {
            const shot = await captureFocusedWindow(request);
            if (!this._sameFocus(request.windowId, sample))
                return; // it changed while the picture was being made
            await this._sender?.upload({
                id: request.id,
                window_id: request.windowId,
                full: toBase64(shot.full),
                thumb: toBase64(shot.thumb),
            });
        } catch (e) {
            log('warn', `could not take a screenshot: ${e.message}`);
        } finally {
            this._shooting = false;
        }
    }

    // ------------------------------------------------------------------ wiring

    _connectSignals() {
        const display = global.display;
        this._connect(display, 'notify::focus-window', () => this._queueChange());
        this._connect(display, 'window-created', (_display, win) => {
            this._trackWindow(win);
            this._queueChange();
        });
        for (const actor of global.get_window_actors()) {
            if (actor.meta_window)
                this._trackWindow(actor.meta_window);
        }

        // Lock state. The lock screen only exists if the session can lock at all.
        const shield = Main.screenShield;
        if (shield) {
            this._connect(shield, 'locked-changed', () => this._onLockChanged());
            this._connect(shield, 'active-changed', () => this._onLockChanged());
        }
        this._connect(Main.sessionMode, 'updated', () => this._onLockChanged());

        // Logout / shutdown: extensions are not disabled then, but the shell emits 'shutdown'.
        this._connect(global, 'shutdown', () => this._onShellShutdown());
    }

    _connect(object, signal, callback) {
        this._signals.push([object, object.connect(signal, callback)]);
    }

    _trackWindow(win) {
        if (this._tracked.has(win))
            return;
        const wake = () => this._queueChange();
        const ids = [
            win.connect('notify::title', () => {
                // Only the focused window's title is worth an immediate sample; the others are
                // picked up (as a window-list change) by the next heartbeat.
                if (win === this._focusWindow())
                    this._queueChange();
            }),
            win.connect('notify::minimized', wake),
            win.connect('notify::wm-class', wake),
            win.connect('notify::gtk-application-id', wake),
            win.connect('notify::window-type', wake),
            win.connect('notify::on-all-workspaces', wake),
            win.connect('workspace-changed', wake),
            win.connect('unmanaged', () => {
                this._untrackWindow(win);
                this._queueChange();
            }),
        ];
        this._tracked.set(win, ids);
    }

    _untrackWindow(win) {
        const ids = this._tracked?.get(win);
        if (!ids)
            return;
        this._tracked.delete(win);
        for (const id of ids) {
            try {
                win.disconnect(id);
            } catch {
                // The window is already being finalised; its handlers are gone with it.
            }
        }
    }

    /** Remove every signal handler and GLib source; safe to call more than once. */
    _teardown() {
        if (this._heartbeatId) {
            GLib.Source.remove(this._heartbeatId);
            this._heartbeatId = 0;
        }
        if (this._changeId) {
            GLib.Source.remove(this._changeId);
            this._changeId = 0;
        }
        for (const win of [...(this._tracked?.keys() ?? [])])
            this._untrackWindow(win);
        for (const [object, id] of this._signals ?? []) {
            try {
                object.disconnect(id);
            } catch (e) {
                console.error(`Kiply: could not disconnect a signal handler: ${e.message}`);
            }
        }
        this._signals = [];
    }

    _onLockChanged() {
        this._indicator?.setLocked(this._isLocked());
        this._queueChange();
    }

    _onShellShutdown() {
        if (!this._enabled || this._shutdownSent)
            return;
        this._shutdownSent = true;
        try {
            const pending = this._sender.takeQueue();
            pending.push(this._makeSample('shutdown', null, [], this._isLocked()));
            flushBlocking(pending, log, SHUTDOWN_FLUSH_MS);
        } catch (e) {
            console.error(`Kiply: could not send the shutdown sample: ${e.message}`);
        }
    }

    // ------------------------------------------------------------------ sampling

    /**
     * Schedule a change sample: coalesce bursts (~50 ms) and never post more than one change
     * sample every ~500 ms.
     */
    _queueChange() {
        if (!this._enabled || this._changeId)
            return;
        const wait = Math.max(COALESCE_MS, this._lastBuildMs + MIN_CHANGE_INTERVAL_MS - monotonicMs());
        this._changeId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, Math.ceil(wait), () => {
            this._changeId = 0;
            this._emit('change');
            return GLib.SOURCE_REMOVE;
        });
        GLib.Source.set_name_by_id(this._changeId, '[kiply] change');
    }

    /** The Meta.Window that counts as focused (dialogs resolve to their parent), or null. */
    _focusWindow() {
        let win = global.display.focus_window;
        for (let depth = 0; win && depth < MAX_TRANSIENT_DEPTH; depth++) {
            if (isTrackable(win))
                return win;
            win = win.get_transient_for();
        }
        return null;
    }

    _isLocked() {
        const shield = Main.screenShield;
        return !!(shield?.locked || shield?.active || Main.sessionMode?.isLocked);
    }

    _idleMs() {
        try {
            return Number(global.backend.get_core_idle_monitor().get_idletime());
        } catch {
            return null;
        }
    }

    _snapshot() {
        const windows = [];
        for (const actor of global.get_window_actors()) {
            const win = actor.meta_window;
            if (win && isTrackable(win))
                windows.push(describeWindow(win));
        }
        // Stacking order changes on every raise; sort so that only real changes alter the list.
        windows.sort((a, b) => a.id - b.id);

        let focus = null;
        const focusWindow = this._focusWindow();
        if (focusWindow) {
            const id = Number(focusWindow.get_id());
            focus = windows.find(w => w.id === id) ?? null;
        }
        return {
            focus,
            windows,
            locked: this._isLocked(),
            focusJson: JSON.stringify(focus),
            windowsJson: JSON.stringify(windows),
        };
    }

    _diff(snap) {
        const diff = {lock: null, focus: false, title: false, windows: false};
        const last = this._last;
        if (!last)
            return diff;
        if (snap.locked !== last.locked)
            diff.lock = snap.locked ? 'lock' : 'unlock';
        if ((snap.focus?.id ?? null) !== (last.focus?.id ?? null))
            diff.focus = true;
        else if (snap.focusJson !== last.focusJson)
            diff.title = true;
        diff.windows = snap.windowsJson !== last.windowsJson;
        return diff;
    }

    /**
     * Build a sample from the current state and queue it for delivery.
     *
     * @param {'startup'|'heartbeat'|'change'} kind - what woke us up
     */
    _emit(kind) {
        if (!this._enabled)
            return;
        try {
            const snap = this._snapshot();
            const diff = this._diff(snap);

            let reason;
            if (kind === 'startup')
                reason = 'startup';
            else if (diff.lock)
                reason = diff.lock;
            else if (diff.focus)
                reason = 'focus';
            else if (diff.title)
                reason = 'title';
            else if (diff.windows)
                reason = 'windows';
            else if (kind === 'change')
                return; // woken up by an event that changed nothing we report
            else
                reason = 'heartbeat';

            const now = monotonicMs();
            const includeWindows = diff.windows || this._forceWindows ||
                kind === 'startup' || now - this._lastWindowsMs >= WINDOWS_REFRESH_MS;

            let windows = null;
            if (includeWindows) {
                windows = limitWindows(snap.windows, snap.focus);
                this._lastWindowsMs = now;
                this._forceWindows = false;
            }

            this._last = snap;
            this._lastBuildMs = now;
            this._sender.enqueue(this._makeSample(reason, snap.focus, windows, snap.locked));
        } catch (e) {
            console.error(`Kiply: could not build a sample: ${e.message}`);
        }
    }

    _makeSample(reason, focus, windows, locked) {
        return {
            v: PROTOCOL_VERSION,
            ts: GLib.get_real_time() / 1e6,
            reason,
            locked,
            idle_ms: this._idleMs(),
            focus,
            windows,
        };
    }
}
