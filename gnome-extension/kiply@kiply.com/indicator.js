// Kiply window collector: the panel indicator.
//
// A single icon whose colour says whether samples are reaching the daemon (green), tracking is
// paused (amber) or something is wrong (red; grey until the daemon has answered once), and a menu
// with the last error plus Open Kiply / Pause 30 min / Pause until tomorrow / Resume. It only
// renders what StatusModel.snapshot() says and forwards clicks to the `actions` it is given.

import GObject from 'gi://GObject';
import St from 'gi://St';

import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

// Lighter variants of the GNOME palette: the top bar is dark.
const COLORS = {unknown: '#9a9996', ok: '#57e389', paused: '#f5c211', error: '#ff7b63'};

export const KiplyIndicator = GObject.registerClass(
class KiplyIndicator extends PanelMenu.Button {
    /**
     * @param {{open: Function, pause: Function, pauseUntilTomorrow: Function, resume: Function,
     *     refresh: Function}} actions - invoked from the menu; refresh() runs when the menu opens
     */
    _init(actions) {
        super._init(0.0, 'Kiply');
        this._actions = actions;
        this._connections = [];
        this._shownKey = null;

        this._icon = new St.Icon({
            icon_name: 'preferences-system-time-symbolic',
            style_class: 'system-status-icon kiply-unknown',
        });
        this.add_child(this._icon);

        // Inert lines: what is going on, and the last problem even after it has gone away.
        this._headline = new PopupMenu.PopupMenuItem('', {reactive: false});
        this._lastError = new PopupMenu.PopupMenuItem('', {reactive: false});
        this._lastError.visible = false;
        // Error texts can be long: wrap them instead of letting them stretch the menu across the screen.
        for (const line of [this._headline, this._lastError]) {
            line.label.clutter_text.line_wrap = true;
            line.label.set_style('max-width: 24em;');
        }
        this.menu.addMenuItem(this._headline);
        this.menu.addMenuItem(this._lastError);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._addAction('Open Kiply', () => this._actions.open());
        this._addAction('Pause 30 min', () => this._actions.pause(30));
        this._addAction('Pause until tomorrow', () => this._actions.pauseUntilTomorrow());
        this._resume = this._addAction('Resume', () => this._actions.resume());
        this._resume.visible = false;

        this._connect(this.menu, 'open-state-changed', (_menu, open) => {
            if (open)
                this._actions?.refresh();
        });
    }

    _addAction(label, callback) {
        const item = new PopupMenu.PopupMenuItem(label);
        this._connect(item, 'activate', callback);
        this.menu.addMenuItem(item);
        return item;
    }

    _connect(object, signal, callback) {
        this._connections.push([object, object.connect(signal, callback)]);
    }

    /** @param {{level: string, headline: string, lastError: string|null, paused: boolean, key: string}} snap */
    update(snap) {
        if (snap.key === this._shownKey)
            return;
        this._shownKey = snap.key;
        const color = COLORS[snap.level] ?? COLORS.unknown;
        this._icon.style_class = `system-status-icon kiply-${snap.level}`;
        this._icon.set_style(`color: ${color};`);
        this.accessible_name = `Kiply: ${snap.headline}`;
        this._headline.label.text = snap.headline;
        this._lastError.label.text = snap.lastError ?? '';
        this._lastError.visible = !!snap.lastError;
        this._resume.visible = snap.paused;
    }

    /**
     * The lock screen keeps the extension's indicator in its panel: hide it there, a locked
     * session must not offer to open the UI or pause tracking.
     */
    setLocked(locked) {
        if (locked)
            this.menu.close(false);
        this.container.visible = !locked;
    }

    destroy() {
        for (const [object, id] of this._connections) {
            try {
                object.disconnect(id);
            } catch {
                // the object is already being finalised
            }
        }
        this._connections = [];
        this._actions = null;
        super.destroy();
    }
});
