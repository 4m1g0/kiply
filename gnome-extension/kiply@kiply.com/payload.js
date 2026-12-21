// Kiply window collector: the size bounds of the ingest contract (docs/CONTRACT-ingest.md).
//
// The daemon truncates titles to 512 characters and answers `400 bad_payload` (which the collector
// must drop, never retry) to a sample with more than 300 windows, so a user with an unusual
// number of windows would silently lose every sample. The limits are applied here, before sending.
// No shell imports: unit-tested with plain gjs.

export const MAX_TITLE_CHARS = 512;
export const MAX_WINDOWS = 300;

/**
 * Clip a title to the contract's length.
 *
 * @param {string} title
 * @returns {string}
 */
export function clipTitle(title) {
    if (title.length <= MAX_TITLE_CHARS)
        return title;
    let end = MAX_TITLE_CHARS;
    // Never cut a surrogate pair in half: the daemon could not store a lone surrogate.
    const last = title.charCodeAt(end - 1);
    if (last >= 0xD800 && last <= 0xDBFF)
        end--;
    return title.slice(0, end);
}

/**
 * The window list for a sample: at most MAX_WINDOWS entries and always containing the focused window
 * (the contract requires it, and the daemon looks the focus up in this list).
 *
 * @param {object[]} windows - every trackable window, sorted by id
 * @param {object|null} focus - the focused window (an element of `windows`) or null
 * @param {number} [max]
 * @returns {object[]}
 */
export function limitWindows(windows, focus, max = MAX_WINDOWS) {
    if (windows.length <= max)
        return windows.slice();
    const others = focus ? windows.filter(w => w.id !== focus.id) : windows;
    const kept = others.slice(0, focus ? max - 1 : max);
    if (focus)
        kept.push(focus);
    return kept;
}

/**
 * Width and height from the IHDR chunk of a PNG, or null when the bytes are not a PNG.
 *
 * @param {Uint8Array} bytes
 * @returns {{width: number, height: number}|null}
 */
export function pngSize(bytes) {
    const sig = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];
    if (!bytes || bytes.length < 24 || sig.some((b, i) => bytes[i] !== b))
        return null;
    if (String.fromCharCode(...bytes.slice(12, 16)) !== 'IHDR')
        return null;
    const u32 = i => ((bytes[i] << 24) >>> 0) + (bytes[i + 1] << 16) + (bytes[i + 2] << 8) + bytes[i + 3];
    const width = u32(16);
    const height = u32(20);
    return width > 0 && height > 0 ? {width, height} : null;
}

/**
 * The part of a window screenshot that is the window itself. The shell renders the window's whole buffer, which for a
 * window with client-side decorations has a transparent margin for the shadow; `area` is the visible window and
 * `buffer` the buffer, both in stage coordinates (the image may be in device pixels: a scale is derived). Null when
 * the two do not describe the image (nothing is cropped then).
 *
 * @param {number} imgW
 * @param {number} imgH
 * @param {{x: number, y: number, width: number, height: number}|null} buffer
 * @param {{x: number, y: number, width: number, height: number}|null} area
 * @returns {{x: number, y: number, width: number, height: number}|null}
 */
export function cropBox(imgW, imgH, buffer, area) {
    if (!buffer || !area || !(buffer.width > 0) || !(buffer.height > 0))
        return null;
    const sx = imgW / buffer.width;
    const sy = imgH / buffer.height;
    const x = Math.round((area.x - buffer.x) * sx);
    const y = Math.round((area.y - buffer.y) * sy);
    const width = Math.round(area.width * sx);
    const height = Math.round(area.height * sy);
    if (x < 0 || y < 0 || width <= 0 || height <= 0 || x + width > imgW || y + height > imgH)
        return null;
    if (x === 0 && y === 0 && width === imgW && height === imgH)
        return null;
    return {x, y, width, height};
}

/**
 * How to decode an image of `imgW` x `imgH` so that its `box` (the whole image when null) comes out at most
 * `maxWidth` wide: the size to decode at, and the box in the decoded pixels.
 *
 * @param {number} imgW
 * @param {number} imgH
 * @param {{x: number, y: number, width: number, height: number}|null} box
 * @param {number} maxWidth
 * @returns {{decodeWidth: number, decodeHeight: number, x: number, y: number, width: number, height: number}}
 */
export function scalePlan(imgW, imgH, box, maxWidth) {
    const b = box ?? {x: 0, y: 0, width: imgW, height: imgH};
    const f = Math.min(1, maxWidth / b.width);
    const decodeWidth = Math.max(1, Math.round(imgW * f));
    const decodeHeight = Math.max(1, Math.round(imgH * f));
    const x = Math.min(decodeWidth - 1, Math.floor(b.x * f));
    const y = Math.min(decodeHeight - 1, Math.floor(b.y * f));
    const width = Math.max(1, Math.min(decodeWidth - x, maxWidth, Math.round(b.width * f)));
    const height = Math.max(1, Math.min(decodeHeight - y, Math.round(b.height * f)));
    return {decodeWidth, decodeHeight, x, y, width, height};
}
