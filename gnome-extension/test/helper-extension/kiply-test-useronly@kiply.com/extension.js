// TEST ONLY: an inert extension that supports only the default 'user' session mode.
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

export default class UserOnly extends Extension {
    enable() {}

    disable() {}
}
