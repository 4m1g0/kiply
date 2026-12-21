// TEST ONLY helper extension for the Kiply headless harness.
// It is installed exclusively into the temporary XDG_DATA_HOME of the throw-away shell.
// It deliberately contains an Eval() method: never install it in a real session.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as Signals from 'resource:///org/gnome/shell/misc/signals.js';

// A handler / source belongs to the extension under test when the code that called connect() or
// timeout_add() is a file of that extension (the first stack frame outside this helper). Handlers
// that shell code (panel.js, popupMenu.js, ...) connects on its own objects while our code is further
// up the stack are the shell's to release with those objects, and are not reported.
const WATCHED = 'kiply@kiply.com';  // also the panel role of the extension's indicator
const HELPER_ID = 'kiply-test-helper@kiply.com';

const IFACE = `
<node>
  <interface name="org.kiply.TestHelper">
    <method name="Windows"><arg type="s" direction="out" name="json"/></method>
    <method name="Activate"><arg type="s" direction="in" name="title"/><arg type="b" direction="out" name="ok"/></method>
    <method name="Minimize"><arg type="s" direction="in" name="title"/><arg type="b" direction="out" name="ok"/></method>
    <method name="Unminimize"><arg type="s" direction="in" name="title"/><arg type="b" direction="out" name="ok"/></method>
    <method name="SimulateActivity"><arg type="b" direction="out" name="ok"/></method>
    <method name="IdleMs"><arg type="x" direction="out" name="ms"/></method>
    <method name="LockState"><arg type="s" direction="out" name="json"/></method>
    <method name="LeakReport"><arg type="s" direction="out" name="json"/></method>
    <method name="Eval"><arg type="s" direction="in" name="code"/><arg type="s" direction="out" name="result"/></method>
    <method name="PanelState"><arg type="s" direction="out" name="json"/></method>
    <method name="PanelActivate"><arg type="s" direction="in" name="label"/><arg type="b" direction="out" name="ok"/></method>
    <method name="Notifications"><arg type="s" direction="out" name="json"/></method>
    <method name="Stalls"><arg type="s" direction="out" name="json"/></method>
    <method name="BlockLoop"><arg type="x" direction="in" name="ms"/><arg type="b" direction="out" name="ok"/></method>
  </interface>
</node>`;

export default class TestHelper extends Extension {
    // ------------------------------------------------------------------ leak detector
    // Wraps signal connect/disconnect and GLib source add/remove so that every handler / source
    // created by the extension under test (attributed through the JS stack) is tracked until it
    // is disconnected / removed. LeakReport() then lists whatever is still alive.
    _instrument() {
        const live = this._live = {handlers: new Map(), sources: new Map(), connects: 0, adds: 0};
        const ours = () => {
            const caller = new Error().stack.split('\n').find(frame => frame && !frame.includes(HELPER_ID));
            return !!caller && caller.includes(WATCHED);
        };
        const restore = this._restore = [];
        const patch = (target, name, fn) => {
            const original = target[name];
            target[name] = fn(original);
            restore.push(() => {
                target[name] = original;
            });
        };

        const patchConnect = (proto, label) => {
            for (const name of ['connect', 'connect_after']) {
                if (typeof proto[name] !== 'function')
                    continue;
                patch(proto, name, original => function (signal, cb) {
                    const id = original.call(this, signal, cb);
                    if (ours()) {
                        live.connects++;
                        live.handlers.set(`${label}:${signal}:${id}:${live.connects}`, {obj: this, id, signal});
                    }
                    return id;
                });
            }
            patch(proto, 'disconnect', original => function (id) {
                for (const [key, h] of live.handlers) {
                    if (h.obj === this && h.id === id)
                        live.handlers.delete(key);
                }
                return original.call(this, id);
            });
        };
        patchConnect(GObject.Object.prototype, 'gobject');
        patchConnect(Signals.EventEmitter.prototype, 'emitter');

        for (const name of ['timeout_add', 'timeout_add_seconds', 'idle_add']) {
            patch(GLib, name, original => function (...args) {
                const cbIndex = args.length - 1;
                const cb = args[cbIndex];
                let id = 0;
                const track = ours();
                if (track) {
                    args[cbIndex] = (...a) => {
                        const r = cb(...a);
                        if (r === GLib.SOURCE_REMOVE || !r)
                            live.sources.delete(id);
                        return r;
                    };
                }
                id = original.apply(this, args);
                if (track) {
                    live.adds++;
                    live.sources.set(id, {kind: name, n: live.adds});
                }
                return id;
            });
        }
        const origRemove = GLib.Source.remove;
        GLib.Source.remove = function (id) {
            live.sources.delete(id);
            return origRemove.call(this, id);
        };
        restore.push(() => {
            GLib.Source.remove = origRemove;
        });
    }

    LeakReport() {
        const live = this._live;
        return JSON.stringify({
            handlers: [...live.handlers.values()].map(h => h.signal),
            sources: [...live.sources.values()].map(s => s.kind),
            connects: live.connects,
            adds: live.adds,
        });
    }

    // ------------------------------------------------------------------ main-loop stall probe
    // A 100 ms ticker at the same priority as the extension's timers. Whenever a tick is more than
    // 150 ms late the main loop was blocked or the shell did not get the CPU; Stalls() lists those
    // events (wall clock, lateness) so the harness can tell machine load from an extension bug.
    _startProbe() {
        this._stalls = [];
        this._probeLast = GLib.get_monotonic_time();
        this._probeId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 100, () => {
            const now = GLib.get_monotonic_time();
            const late = (now - this._probeLast) / 1000 - 100;
            if (late > 150)
                this._stalls.push([GLib.get_real_time() / 1e6, Math.round(late)]);
            this._probeLast = now;
            return GLib.SOURCE_CONTINUE;
        });
    }

    Stalls() {
        return JSON.stringify(this._stalls);
    }

    BlockLoop(ms) {
        // Busy-wait on the main loop: simulates a starved or overloaded shell without burning CPU elsewhere.
        const end = GLib.get_monotonic_time() + Number(ms) * 1000;
        while (GLib.get_monotonic_time() < end);
        return true;
    }

    // ------------------------------------------------------------------ panel indicator
    _indicator() {
        return Main.panel.statusArea[WATCHED] ?? null;
    }

    PanelState() {
        const b = this._indicator();
        if (!b) {
            return JSON.stringify({present: false, rightBoxChildren: Main.panel._rightBox.get_n_children()});
        }
        const icon = b.get_first_child();
        return JSON.stringify({
            present: true,
            name: b.accessible_name,
            containerVisible: b.container.visible,
            inRightBox: Main.panel._rightBox.contains(b.container),
            rightBoxChildren: Main.panel._rightBox.get_n_children(),
            menuOpen: b.menu.isOpen,
            iconName: icon?.icon_name ?? null,
            iconClass: icon?.style_class ?? null,
            iconStyle: icon?.style ?? null,
            items: b.menu._getMenuItems().map(i => ({
                label: i.label?.text ?? null,
                visible: i.visible,
                reactive: i.reactive,
                sensitive: i.sensitive,
                separator: i instanceof PopupMenu.PopupSeparatorMenuItem,
            })),
        });
    }

    PanelActivate(label) {
        const item = this._indicator()?.menu._getMenuItems().find(i => i.label?.text === label);
        // Refuse what a user could not click: hidden or insensitive items.
        if (!item || !item.visible || !item.sensitive || !item.reactive)
            return false;
        item.activate(null);
        return true;
    }

    Notifications() {
        const out = [];
        for (const source of Main.messageTray.getSources()) {
            for (const n of source.notifications ?? [])
                out.push({title: n.title, body: n.body});
        }
        return JSON.stringify(out);
    }

    enable() {
        this._startProbe();
        this._instrument();
        this._impl = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
        this._impl.export(Gio.DBus.session, '/org/kiply/TestHelper');
        this._nameId = Gio.bus_own_name_on_connection(Gio.DBus.session, 'org.kiply.TestHelper',
            Gio.BusNameOwnerFlags.NONE, null, null);
        this._virtualKeyboard = null;
        this._virtualPointer = null;
    }

    disable() {
        if (this._probeId) {
            GLib.Source.remove(this._probeId);
            this._probeId = 0;
        }
        if (this._nameId) {
            Gio.bus_unown_name(this._nameId);
            this._nameId = 0;
        }
        this._impl?.unexport();
        this._impl = null;
        this._virtualKeyboard = null;
        this._virtualPointer = null;
        for (const undo of this._restore ?? [])
            undo();
        this._restore = null;
        this._live = null;
    }

    _find(title) {
        return global.get_window_actors()
            .map(a => a.meta_window)
            .find(w => w && w.get_title() !== null && w.get_title().includes(title)) ?? null;
    }

    Windows() {
        const out = global.get_window_actors().map(a => a.meta_window).filter(w => w).map(w => ({
            id: Number(w.get_id()),
            type: Object.keys(Meta.WindowType).find(k => Meta.WindowType[k] === w.get_window_type()),
            title: w.get_title(),
            wm_class: w.get_wm_class(),
            app_id: w.get_gtk_application_id(),
            sandboxed: w.get_sandboxed_app_id(),
            pid: w.get_pid(),
            minimized: w.minimized,
            mapped: w.mapped,
            focused: global.display.focus_window === w,
            has_focus: w.has_focus(),
            workspace: w.get_workspace()?.index() ?? null,
            on_all: w.is_on_all_workspaces(),
            skip_taskbar: w.is_skip_taskbar(),
            override_redirect: w.is_override_redirect(),
            transient_for: w.get_transient_for() ? Number(w.get_transient_for().get_id()) : null,
        }));
        return JSON.stringify(out);
    }

    Activate(title) {
        const w = this._find(title);
        if (!w)
            return false;
        if (w.minimized)
            w.unminimize();
        w.activate(global.get_current_time());
        return true;
    }

    Minimize(title) {
        const w = this._find(title);
        if (!w)
            return false;
        w.minimize();
        return true;
    }

    Unminimize(title) {
        const w = this._find(title);
        if (!w)
            return false;
        w.unminimize();
        return true;
    }

    SimulateActivity() {
        const seat = global.stage.context.get_backend().get_default_seat();
        if (!this._virtualPointer)
            this._virtualPointer = seat.create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        const t = GLib.get_monotonic_time();
        this._virtualPointer.notify_relative_motion(t, 1, 1);
        this._virtualPointer.notify_relative_motion(t + 1000, -1, -1);
        return true;
    }

    IdleMs() {
        return Number(global.backend.get_core_idle_monitor().get_idletime());
    }

    LockState() {
        return JSON.stringify({
            shield: Main.screenShield !== null,
            locked: Main.screenShield?.locked ?? null,
            active: Main.screenShield?.active ?? null,
            mode: Main.sessionMode.currentMode,
            modeIsLocked: Main.sessionMode.isLocked,
        });
    }

    Eval(code) {
        // eslint-disable-next-line no-eval
        const r = (0, eval)(code);
        return typeof r === 'string' ? r : JSON.stringify(r) ?? 'undefined';
    }
}
