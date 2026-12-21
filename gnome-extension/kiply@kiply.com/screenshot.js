// Kiply window collector: the screenshot of the focused window that the daemon asks for (SPEC 5.5).
//
// Only when the daemon's answer to a sample carries a `screenshot` request (the user turned screenshots on in Kiply),
// and only of the focused window: never the whole screen, the panel or other windows. The shell renders the window
// into a PNG (in a worker thread); gdk-pixbuf decodes it already scaled down and encodes the JPEGs in its own threads,
// so nothing heavy runs on the shell's main loop. Nothing is written to disk here and nothing is logged about the
// window. The bytes go to the local daemon only (sender.js upload()).

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GdkPixbuf from 'gi://GdkPixbuf';
import Shell from 'gi://Shell';

import {cropBox, pngSize, scalePlan} from './payload.js';

function rect(r) {
    return r ? {x: r.x, y: r.y, width: r.width, height: r.height} : null;
}

/**
 * The focused window as the shell renders it: a PNG of the window's whole buffer (with the transparent margin a
 * client-side shadow leaves around it), the window's visible area and its buffer, both in stage coordinates.
 */
function shootFocusedWindow() {
    const shooter = new Shell.Screenshot();
    const stream = Gio.MemoryOutputStream.new_resizable();
    const buffer = rect(global.display.focus_window?.get_buffer_rect());
    return new Promise((resolve, reject) => {
        // include_frame=true: the title bar too (what the user sees); no cursor
        shooter.screenshot_window(true, false, stream, (obj, res) => {
            try {
                const [, area] = obj.screenshot_window_finish(res);
                stream.close(null);
                resolve({png: stream.steal_as_bytes().toArray(), area: rect(area), buffer});
            } catch (e) {
                reject(e);
            }
        });
    });
}

function decodeScaled(png, width, height) {
    const input = Gio.MemoryInputStream.new_from_bytes(new GLib.Bytes(png));
    return new Promise((resolve, reject) => {
        GdkPixbuf.Pixbuf.new_from_stream_at_scale_async(input, width, height, false, null, (_obj, res) => {
            try {
                resolve(GdkPixbuf.Pixbuf.new_from_stream_finish(res));
            } catch (e) {
                reject(e);
            }
        });
    });
}

function encodeJpeg(pixbuf, quality) {
    const out = Gio.MemoryOutputStream.new_resizable();
    return new Promise((resolve, reject) => {
        pixbuf.save_to_streamv_async(out, 'jpeg', ['quality'], [String(quality)], null, (_obj, res) => {
            try {
                GdkPixbuf.Pixbuf.save_to_stream_finish(res);
                out.close(null);
                resolve(out.steal_as_bytes().toArray());
            } catch (e) {
                reject(e);
            }
        });
    });
}

async function scaledJpeg(png, size, box, maxWidth, quality) {
    const plan = scalePlan(size.width, size.height, box, maxWidth);
    const pixbuf = await decodeScaled(png, plan.decodeWidth, plan.decodeHeight);
    // a view into the decoded pixels (no copy): the window without the transparent shadow margin, which a JPEG
    // would turn black
    return encodeJpeg(pixbuf.new_subpixbuf(plan.x, plan.y, plan.width, plan.height), quality);
}

/**
 * The focused window as two JPEGs: one at most `req.maxWidth` wide and a thumbnail at most `req.thumbWidth` wide.
 *
 * @param {{maxWidth: number, quality: number, thumbWidth: number, thumbQuality: number}} req
 * @returns {Promise<{full: Uint8Array, thumb: Uint8Array}>}
 */
export async function captureFocusedWindow(req) {
    const shot = await shootFocusedWindow();
    const size = pngSize(shot.png);
    if (!size)
        throw new Error('the shell did not return a PNG');
    const box = cropBox(size.width, size.height, shot.buffer, shot.area);
    const [full, thumb] = await Promise.all([
        scaledJpeg(shot.png, size, box, req.maxWidth, req.quality),
        scaledJpeg(shot.png, size, box, req.thumbWidth, req.thumbQuality),
    ]);
    return {full, thumb};
}

/**
 * Base64 of bytes, for the JSON upload.
 *
 * @param {Uint8Array} bytes
 * @returns {string}
 */
export function toBase64(bytes) {
    return GLib.base64_encode(bytes);
}
