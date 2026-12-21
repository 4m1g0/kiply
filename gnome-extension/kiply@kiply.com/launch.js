// Kiply window collector: the "Open Kiply" menu action.
//
// `kiply open` is the one supported way to open the UI (it hands the browser a single-use
// pairing nonce), so the extension only has to start it. The command is spawned with an explicit
// argv through Gio.Subprocess: no shell is involved, so nothing in a path or an environment variable
// can be interpreted as shell syntax. No shell imports: unit-tested with plain gjs.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

/**
 * Locate the `kiply` launcher. gnome-shell's PATH is the systemd user manager's, which does not
 * always contain ~/.local/bin where install.sh puts it, so that location is tried as a fallback.
 *
 * @returns {string|null} absolute path, or null if it is not installed
 */
export function findKiply() {
    const onPath = GLib.find_program_in_path('kiply');
    if (onPath)
        return onPath;
    const fallback = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'kiply']);
    const usable = GLib.file_test(fallback, GLib.FileTest.IS_EXECUTABLE) &&
        !GLib.file_test(fallback, GLib.FileTest.IS_DIR);
    return usable ? fallback : null;
}

/**
 * Start `kiply open`. Output is discarded; the child is reaped asynchronously.
 *
 * @param {Function} log - log(level, message)
 * @param {Function} [done] - called once with the error message or null when the command exits
 * @returns {boolean} false if the command could not be started (already reported through `done`)
 */
export function openKiply(log, done = () => {}) {
    const binary = findKiply();
    if (!binary) {
        done("'kiply' was not found in PATH or ~/.local/bin (is Kiply installed?)");
        return false;
    }
    let proc;
    try {
        proc = Gio.Subprocess.new([binary, 'open'],
            Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
    } catch (e) {
        log('warn', `could not start 'kiply open': ${e.message}`);
        done(`could not start 'kiply open': ${e.message}`);
        return false;
    }
    proc.wait_check_async(null, (p, res) => {
        try {
            p.wait_check_finish(res);
            done(null);
        } catch (e) {
            log('warn', `'kiply open' failed: ${e.message}`);
            done(`'kiply open' failed: ${e.message}`);
        }
    });
    return true;
}
