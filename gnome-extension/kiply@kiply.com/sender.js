// Kiply window collector: HTTP delivery with an ordered, bounded retry queue.
//
// This module deliberately imports nothing from the shell (only Gio / GLib / Soup), so it can be
// exercised with plain `gjs -m` (see test/unit-sender.js). Everything is asynchronous: nothing
// here ever blocks the shell main loop, except the explicitly bounded nested loop used by
// flushBlocking() while the shell itself is shutting down.
//
// Every delivery attempt (and every control request) is reported through `onResult` so the panel
// indicator can show whether the daemon is reachable, rejecting the token, or paused.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Soup from 'gi://Soup?version=3.0';

/** Maximum number of samples kept while the daemon is unreachable (oldest dropped first). */
export const MAX_QUEUE = 120;
/**
 * Queued samples older than this (seconds, by their `ts`) are dropped instead of sent: the daemon refuses a sample
 * more than 600 s old (400 bad_ts, docs/CONTRACT-ingest.md), so after a longer outage replaying them would only
 * collect refusals and keep the indicator red. Same margin as the Chrome extension (lib/config.js).
 */
export const MAX_SAMPLE_AGE_S = 570;
/** The daemon's answers are a few dozen bytes; never buffer more than this from a responder. */
export const MAX_RESPONSE_BYTES = 16 * 1024;

const INGEST_PATH = '/api/ingest/window';
const PAUSE_PATH = '/api/ingest/pause';
const SCREENSHOT_PATH = '/api/ingest/screenshot';
// A screenshot request names itself with 24 hex characters and a window with its Meta id (docs/CONTRACT-ingest.md).
const SCREENSHOT_ID = /^[0-9a-f]{24}$/;
const WINDOW_ID = /^[0-9]{1,20}$/;
const USER_AGENT = 'kiply-gnome-extension/1';
const REQUEST_TIMEOUT_S = 5;
const FINAL_TIMEOUT_S = 2;
// Retry back-off after a failed delivery; the last value is repeated.
const RETRY_DELAYS_MS = [1000, 2000, 4000, 5000];
const WARN_INTERVAL_MS = 60000;
// docs/CONTRACT-ingest.md: exactly http://127.0.0.1[:port] or http://localhost[:port].
const LOOPBACK_URL = /^http:\/\/(127\.0\.0\.1|localhost)(?::(\d{1,5}))?\/?$/;

/**
 * Drop the samples at the head of `queue` (oldest first) that are more than `maxAgeS` seconds older than `nowS`,
 * in place, like the Chrome extension's pruneStale (lib/queue.js). A sample without a numeric `ts` is never judged.
 *
 * @param {object[]} queue
 * @param {number} nowS - the current time, seconds since the epoch
 * @param {number} [maxAgeS] - default MAX_SAMPLE_AGE_S
 * @returns {number} how many samples were dropped
 */
export function pruneStale(queue, nowS, maxAgeS = MAX_SAMPLE_AGE_S) {
    let cut = 0;
    while (cut < queue.length && typeof queue[cut]?.ts === 'number' && nowS - queue[cut].ts > maxAgeS)
        cut++;
    if (cut)
        queue.splice(0, cut);
    return cut;
}

/**
 * Directory holding extension.json: KIPLY_CONFIG_DIR if set, else <XDG config>/kiply
 * (~/.config/kiply). Mirrors the daemon's own resolution.
 *
 * @returns {string}
 */
export function configDir() {
    const env = GLib.getenv('KIPLY_CONFIG_DIR');
    if (env) {
        if (env === '~')
            return GLib.get_home_dir();
        if (env.startsWith('~/'))
            return GLib.build_filenamev([GLib.get_home_dir(), env.slice(2)]);
        return env;
    }
    return GLib.build_filenamev([GLib.get_user_config_dir(), 'kiply']);
}

/**
 * Loopback pinning. Window titles are private and extension.json is user-writable, so a pasted or
 * phished remote URL must never receive a sample. The check is a strict whole-string match on the
 * form the daemon writes (no userinfo, path, query or fragment, no IPv6 or https): URL parsers
 * disagree about hostile inputs such as `http://127.0.0.1@evil.example` or `http://localhost#@evil`,
 * and the target URL is rebuilt from the validated parts instead of trusting the parser.
 *
 * @param {unknown} url - the `url` field of extension.json
 * @returns {string|null} normalised origin such as `http://127.0.0.1:8731`, or null if refused
 */
export function parseBaseUrl(url) {
    if (typeof url !== 'string')
        return null;
    const m = LOOPBACK_URL.exec(url);
    if (!m)
        return null;
    if (m[2] === undefined)
        return `http://${m[1]}`;
    const port = Number(m[2]);
    if (!(port >= 1 && port <= 65535))
        return null;
    return `http://${m[1]}:${port}`;
}

/**
 * Validate extension.json.
 *
 * @param {object} cfg - parsed extension.json
 * @returns {{uri: GLib.Uri, pauseUri: GLib.Uri, screenshotUri: GLib.Uri, token: string}|null} null if unusable
 */
export function parseConfig(cfg) {
    if (!cfg || typeof cfg.token !== 'string' || !cfg.token)
        return null;
    const base = parseBaseUrl(cfg.url);
    if (!base)
        return null;
    try {
        return {
            uri: GLib.Uri.parse(base + INGEST_PATH, GLib.UriFlags.NONE),
            pauseUri: GLib.Uri.parse(base + PAUSE_PATH, GLib.UriFlags.NONE),
            screenshotUri: GLib.Uri.parse(base + SCREENSHOT_PATH, GLib.UriFlags.NONE),
            token: cfg.token,
        };
    } catch {
        return null;
    }
}

function readFileAsync(path, cancellable) {
    return new Promise((resolve, reject) => {
        Gio.File.new_for_path(path).load_contents_async(cancellable, (file, res) => {
            try {
                const [ok, contents] = file.load_contents_finish(res);
                resolve(ok ? contents : null);
            } catch (e) {
                reject(e);
            }
        });
    });
}

/**
 * Read and validate <config dir>/extension.json (fresh on every call: a daemon restart or token
 * rotation is picked up without reloading the extension).
 *
 * @param {Gio.Cancellable} cancellable
 * @returns {Promise<{uri: GLib.Uri, pauseUri: GLib.Uri, token: string}|null>} null if missing or invalid
 */
export async function loadConfig(cancellable) {
    let contents;
    try {
        contents = await readFileAsync(
            GLib.build_filenamev([configDir(), 'extension.json']), cancellable);
    } catch (e) {
        if (e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
            throw e;
        return null;
    }
    if (!contents)
        return null;
    try {
        return parseConfig(JSON.parse(new TextDecoder().decode(contents)));
    } catch {
        return null;
    }
}

/**
 * Build a Soup session for talking to the local daemon.
 *
 * @param {number} timeoutS - socket I/O timeout in seconds
 * @returns {Soup.Session}
 */
function newSession(timeoutS) {
    return new Soup.Session({
        user_agent: USER_AGENT,
        timeout: timeoutS,
        // Heartbeats are 5 s apart: do not keep a connection around that a restarted daemon
        // would leave stale.
        idle_timeout: 2,
        // The daemon is on loopback; never route it through a (corporate) proxy.
        proxy_resolver: null,
    });
}

function isCancelled(e) {
    return !!e?.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED);
}

/**
 * Read at most MAX_RESPONSE_BYTES of a response body. A body that cannot be read is not an error
 * for the caller: the status line already says whether the daemon accepted the request.
 */
async function readBounded(stream, cancellable) {
    const chunks = [];
    let total = 0;
    try {
        while (total < MAX_RESPONSE_BYTES) {
            const bytes = await new Promise((resolve, reject) => {
                stream.read_bytes_async(Math.min(4096, MAX_RESPONSE_BYTES - total),
                    GLib.PRIORITY_DEFAULT, cancellable, (s, res) => {
                        try {
                            resolve(s.read_bytes_finish(res));
                        } catch (e) {
                            reject(e);
                        }
                    });
            });
            if (bytes.get_size() === 0)
                break;
            chunks.push(bytes.toArray());
            total += bytes.get_size();
        }
    } catch (e) {
        if (isCancelled(e))
            throw e;
    } finally {
        // Not reading to the end (oversized body) makes libsoup drop the connection, as wanted.
        stream.close_async(GLib.PRIORITY_DEFAULT, null, (s, res) => {
            try {
                s.close_finish(res);
            } catch {
                // nothing left to release
            }
        });
    }
    const out = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
        out.set(chunk, offset);
        offset += chunk.length;
    }
    return out;
}

/**
 * POST a JSON document. Redirects are never followed: a responder must not be able to forward
 * the token and the window titles to another host.
 *
 * @param {Soup.Session} session
 * @param {GLib.Uri} uri
 * @param {string} token
 * @param {object} payload
 * @param {Gio.Cancellable} cancellable
 * @returns {Promise<{status: number, body: Uint8Array}>} rejects on network errors / cancellation
 */
async function postJson(session, uri, token, payload, cancellable) {
    const msg = Soup.Message.new_from_uri('POST', uri);
    msg.add_flags(Soup.MessageFlags.NO_REDIRECT);
    msg.get_request_headers().append('X-Kiply-Token', token);
    const body = new GLib.Bytes(new TextEncoder().encode(JSON.stringify(payload)));
    msg.set_request_body_from_bytes('application/json', body);
    const stream = await new Promise((resolve, reject) => {
        session.send_async(msg, GLib.PRIORITY_DEFAULT, cancellable, (s, res) => {
            try {
                resolve(s.send_finish(res));
            } catch (e) {
                reject(e);
            }
        });
    });
    // msg.get_status() throws for every code missing from the Soup.Status enum (429, 418, 451,
    // any unlisted 4xx/5xx), which would look like a network failure; the property is a plain int.
    return {status: msg.status_code, body: await readBounded(stream, cancellable)};
}

/**
 * The daemon reports its pause state in every ingest answer.
 *
 * @param {Uint8Array} bytes - response body
 * @returns {number|null|undefined} unix seconds while paused, null when not paused, undefined
 *     when the answer carries no usable `paused_until` (the caller then keeps what it knew)
 */
export function parsePausedUntil(bytes) {
    try {
        const doc = JSON.parse(new TextDecoder().decode(bytes));
        if (doc && typeof doc === 'object' && Object.hasOwn(doc, 'paused_until')) {
            const value = doc.paused_until;
            if (value === null)
                return null;
            if (typeof value === 'number' && Number.isFinite(value) && value >= 0)
                return value > 0 ? value : null;
        }
    } catch {
        // not JSON: unusable
    }
    return undefined;
}

/**
 * Why the daemon records nothing (`pause_reason`, next to `paused_until`): 'schedule' outside the user's tracking schedule,
 * 'manual' for a pause somebody asked for.
 *
 * @param {Uint8Array} bytes - response body
 * @returns {'manual'|'schedule'|null|undefined} null when not paused, undefined when the answer does not say (an older
 *     daemon: every pause it reports is a manual one)
 */
export function parsePauseReason(bytes) {
    try {
        const doc = JSON.parse(new TextDecoder().decode(bytes));
        if (doc && typeof doc === 'object' && Object.hasOwn(doc, 'pause_reason')) {
            const value = doc.pause_reason;
            if (value === null)
                return null;
            if (value === 'manual' || value === 'schedule')
                return value;
        }
    } catch {
        // not JSON: unusable
    }
    return undefined;
}

/**
 * The screenshot the daemon asks for in an ingest answer (`screenshot`, only while the user turned screenshots on).
 * Every number is clamped, so a confused answer cannot ask for a huge image.
 *
 * @param {Uint8Array} bytes - response body
 * @returns {{id: string, windowId: string, maxWidth: number, quality: number, thumbWidth: number,
 *     thumbQuality: number}|null} null when the answer asks for none (or is unusable)
 */
export function parseScreenshotRequest(bytes) {
    let req;
    try {
        req = JSON.parse(new TextDecoder().decode(bytes))?.screenshot;
    } catch {
        return null;
    }
    if (!req || typeof req !== 'object' || typeof req.id !== 'string' || !SCREENSHOT_ID.test(req.id) ||
        typeof req.window_id !== 'string' || !WINDOW_ID.test(req.window_id))
        return null;
    const num = (value, fallback, lo, hi) =>
        Math.round(Math.min(hi, Math.max(lo, Number.isFinite(value) ? value : fallback)));
    return {
        id: req.id,
        windowId: req.window_id,
        maxWidth: num(req.max_width, 1280, 64, 1920),
        quality: num(req.quality, 70, 10, 95),
        thumbWidth: num(req.thumb_width, 320, 32, 640),
        thumbQuality: num(req.thumb_quality, 60, 10, 95),
    };
}

/**
 * Classify an HTTP status per the ingest contract.
 *
 * @param {number} status
 * @returns {'ok'|'retry'|'drop'}
 */
export function classifyStatus(status) {
    if (status >= 200 && status < 300)
        return 'ok';
    // 4xx means the payload is wrong: do not retry. 401 is the exception: the token in
    // extension.json may have been rotated, and it is re-read before the next attempt.
    if (status === 401 || status === 408 || status === 429)
        return 'retry';
    if (status >= 400 && status < 500)
        return 'drop';
    return status >= 500 ? 'retry' : 'drop';
}

/**
 * What the user should be told about a non-2xx answer (never contains window titles).
 *
 * @param {number} status
 * @returns {{kind: 'auth'|'server'|'rejected', message: string}}
 */
export function describeStatus(status) {
    if (status === 401)
        return {kind: 'auth', message: 'the daemon rejected the token (HTTP 401)'};
    if (status === 408 || status === 429 || status >= 500)
        return {kind: 'server', message: `the daemon answered HTTP ${status}`};
    return {kind: 'rejected', message: `the daemon rejected the request (HTTP ${status})`};
}

/**
 * @typedef {object} Result
 * @property {boolean} ok
 * @property {'sample'|'control'} source
 * @property {number|null|undefined} [pausedUntil] ok: the daemon's paused_until (see parsePausedUntil)
 * @property {'manual'|'schedule'|null|undefined} [pauseReason] ok: the daemon's pause_reason (see parsePauseReason)
 * @property {'config'|'network'|'auth'|'server'|'rejected'} [kind] failure: what went wrong
 * @property {number|null} [status] failure: HTTP status if the daemon answered
 * @property {string} [message] failure: short English text for the panel menu
 */

/**
 * Ordered, bounded, single-flight delivery of samples to the daemon.
 */
export class Sender {
    /**
     * @param {object} [opts]
     * @param {number} [opts.maxQueue] - queue bound (default MAX_QUEUE)
     * @param {Function} [opts.log] - log(level, message); level is 'log', 'warn' or 'error'
     * @param {Function} [opts.onRecover] - called after the daemon became reachable again
     *     (the extension uses it to include the full window list in the next sample)
     * @param {Function} [opts.onResult] - called with a Result after every HTTP attempt
     * @param {Function} [opts.onScreenshotRequest] - called with (request, sample) when the answer to a delivered
     *     sample asks for a screenshot (see parseScreenshotRequest)
     * @param {number} [opts.maxAgeS] - queued samples older than this are dropped (default MAX_SAMPLE_AGE_S)
     * @param {Function} [opts.now] - the current time in seconds since the epoch (tests)
     */
    constructor({maxQueue = MAX_QUEUE, log = () => {}, onRecover = () => {}, onResult = () => {},
        onScreenshotRequest = () => {}, maxAgeS = MAX_SAMPLE_AGE_S, now = () => GLib.get_real_time() / 1e6} = {}) {
        this._maxQueue = maxQueue;
        this._maxAgeS = maxAgeS;
        this._now = now;
        this._log = log;
        this._onRecover = onRecover;
        this._onResult = onResult;
        this._onScreenshotRequest = onScreenshotRequest;
        this._queue = [];
        this._busy = false;
        this._destroyed = false;
        this._session = newSession(REQUEST_TIMEOUT_S);
        this._cancellable = new Gio.Cancellable();
        this._retryId = 0;
        this._failures = 0;
        this._state = 'unknown'; // unknown | up | down
        this._lastWarn = new Map();

        this.stats = {sent: 0, dropped: 0, rejected: 0, failed: 0, stale: 0};
    }

    /** Drop the queued samples the daemon would refuse as too old (see MAX_SAMPLE_AGE_S). */
    _dropStale() {
        if (this._destroyed)
            return;
        const n = pruneStale(this._queue, this._now(), this._maxAgeS);
        if (n) {
            this.stats.stale += n;
            this._warnRateLimited('stale', `dropped ${n} queued sample(s) older than ${this._maxAgeS} s (the daemon refuses them)`);
        }
    }

    get queueLength() {
        return this._queue.length;
    }

    /**
     * Queue a sample and try to deliver it (and anything queued before it) right away.
     *
     * @param {object} sample
     */
    enqueue(sample) {
        if (this._destroyed)
            return;
        this._queue.push(sample);
        while (this._queue.length > this._maxQueue) {
            this._queue.shift();
            this.stats.dropped++;
        }
        this._dropStale();
        // While waiting for a scheduled retry, let the timer drive delivery.
        if (this._retryId)
            return;
        this._drain().catch(e => this._log('error', `unexpected delivery error: ${e.message}`));
    }

    /**
     * A one-off control request (pause / resume). It is user-driven, so it is neither queued nor
     * retried: the answer (or the failure) is returned and also reported through onResult.
     *
     * @param {object} payload - the JSON body for POST /api/ingest/pause
     * @returns {Promise<Result>}
     */
    async control(payload) {
        if (this._destroyed)
            return this._failureResult('control', 'config', null, 'the collector is stopped');
        let target;
        try {
            target = await loadConfig(this._cancellable);
        } catch {
            return this._failureResult('control', 'config', null, 'the collector is stopped');
        }
        if (this._destroyed)
            return this._failureResult('control', 'config', null, 'the collector is stopped');
        if (!target)
            return this._report(this._configFailure('control'));

        let response;
        try {
            response = await postJson(this._session, target.pauseUri, target.token, payload,
                this._cancellable);
        } catch (e) {
            if (isCancelled(e) || this._destroyed)
                return this._failureResult('control', 'config', null, 'the collector is stopped');
            return this._report(this._networkFailure('control', e));
        }
        if (classifyStatus(response.status) === 'ok') {
            return this._report({
                ok: true, source: 'control', pausedUntil: parsePausedUntil(response.body),
                pauseReason: parsePauseReason(response.body),
            });
        }
        return this._report(this._statusFailure('control', response.status));
    }

    async _drain() {
        if (this._busy || this._destroyed)
            return;
        this._busy = true;
        try {
            while (!this._destroyed && this._queue.length > 0) {
                this._dropStale(); // a retry after a long outage must not replay what the daemon refuses
                if (this._queue.length === 0)
                    break;
                const sample = this._queue[0];
                const outcome = await this._deliver(sample);
                if (this._destroyed)
                    return;
                if (outcome === 'retry') {
                    this._scheduleRetry();
                    return;
                }
                // The head may already have been evicted while the request was in flight.
                if (this._queue[0] === sample)
                    this._queue.shift();
            }
        } finally {
            this._busy = false;
        }
    }

    /**
     * Try to deliver one sample.
     *
     * @param {object} sample
     * @returns {Promise<'ok'|'retry'|'drop'>}
     */
    async _deliver(sample) {
        let target;
        try {
            target = await loadConfig(this._cancellable);
        } catch {
            return 'retry'; // cancelled: we are being destroyed
        }
        if (this._destroyed)
            return 'retry';
        if (!target) {
            this._failure('extension.json is missing or invalid (is the Kiply daemon installed and has it run?)');
            this._report(this._configFailure('sample'));
            return 'retry';
        }

        let response;
        try {
            response = await postJson(this._session, target.uri, target.token, sample,
                this._cancellable);
        } catch (e) {
            if (isCancelled(e) || this._destroyed)
                return 'retry';
            this._failure(`daemon unreachable (${e.message})`);
            this._report(this._networkFailure('sample', e));
            return 'retry';
        }

        const status = response.status;
        const kind = classifyStatus(status);
        if (kind === 'ok') {
            this.stats.sent++;
            this._success();
            this._report({
                ok: true, source: 'sample', pausedUntil: parsePausedUntil(response.body),
                pauseReason: parsePauseReason(response.body),
            });
            const shot = parseScreenshotRequest(response.body);
            if (shot) {
                try {
                    this._onScreenshotRequest(shot, sample);
                } catch (e) {
                    this._log('error', `screenshot callback failed: ${e.message}`);
                }
            }
            return 'ok';
        }
        if (kind === 'drop') {
            this.stats.rejected++;
            this._warnRateLimited(`status-${status}`,
                `daemon rejected a sample with HTTP ${status}; dropping it`);
            // The daemon is alive and answering, so this is not a connectivity failure.
            this._success();
            this._report(this._statusFailure('sample', status));
            return 'drop';
        }
        this._failure(`daemon answered HTTP ${status}`);
        this._report(this._statusFailure('sample', status));
        return 'retry';
    }

    /**
     * Send a screenshot the daemon asked for (POST /api/ingest/screenshot). One attempt, never queued or
     * retried: a lost screenshot is simply not kept, and the indicator does not report on it.
     *
     * @param {object} payload - {id, window_id, full, thumb} (the images base64-encoded)
     * @returns {Promise<number|null>} the HTTP status, or null when nothing could be sent
     */
    async upload(payload) {
        if (this._destroyed)
            return null;
        try {
            const target = await loadConfig(this._cancellable);
            if (!target || this._destroyed)
                return null;
            const response = await postJson(this._session, target.screenshotUri, target.token, payload,
                this._cancellable);
            if (classifyStatus(response.status) !== 'ok')
                this._warnRateLimited('screenshot', `the daemon refused a screenshot with HTTP ${response.status}`);
            return response.status;
        } catch (e) {
            if (!isCancelled(e) && !this._destroyed)
                this._warnRateLimited('screenshot', `could not send a screenshot (${e.message})`);
            return null;
        }
    }

    _configFailure(source) {
        return this._failureResult(source, 'config', null,
            'extension.json is missing or invalid (has the Kiply daemon run?)');
    }

    _networkFailure(source, e) {
        return this._failureResult(source, 'network', null, `daemon unreachable (${e.message})`);
    }

    _statusFailure(source, status) {
        const {kind, message} = describeStatus(status);
        return this._failureResult(source, kind, status, message);
    }

    _failureResult(source, kind, status, message) {
        return {ok: false, source, kind, status, message};
    }

    _report(result) {
        try {
            this._onResult(result);
        } catch (e) {
            this._log('error', `result callback failed: ${e.message}`);
        }
        return result;
    }

    _success() {
        if (this._state === 'down') {
            this._log('log', `daemon reachable again; ${this._queue.length} queued sample(s) to flush`);
            try {
                this._onRecover();
            } catch (e) {
                this._log('error', `recover callback failed: ${e.message}`);
            }
        }
        this._state = 'up';
        this._failures = 0;
    }

    _failure(reason) {
        this.stats.failed++;
        this._failures++;
        if (this._state !== 'down') {
            this._log('warn', `${reason}; queueing up to ${this._maxQueue} samples and retrying`);
            this._state = 'down';
        }
    }

    _warnRateLimited(key, message) {
        const now = GLib.get_monotonic_time() / 1000;
        const last = this._lastWarn.get(key);
        if (last !== undefined && now - last < WARN_INTERVAL_MS)
            return;
        this._lastWarn.set(key, now);
        this._log('warn', message);
    }

    _scheduleRetry() {
        if (this._retryId || this._destroyed)
            return;
        const delay = RETRY_DELAYS_MS[Math.min(this._failures - 1, RETRY_DELAYS_MS.length - 1)];
        this._retryId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, Math.max(delay, 250), () => {
            this._retryId = 0;
            this._drain().catch(e => this._log('error', `unexpected delivery error: ${e.message}`));
            return GLib.SOURCE_REMOVE;
        });
        GLib.Source.set_name_by_id(this._retryId, '[kiply] retry delivery');
    }

    /**
     * Take everything that is queued (oldest first), leaving the sender empty. Used to hand the
     * pending samples to a final best-effort flush.
     *
     * @returns {object[]}
     */
    takeQueue() {
        this._dropStale();
        const items = this._queue;
        this._queue = [];
        return items;
    }

    /** Cancel in-flight work, remove the retry source and release the session. */
    destroy() {
        if (this._destroyed)
            return;
        this._destroyed = true;
        if (this._retryId) {
            GLib.Source.remove(this._retryId);
            this._retryId = 0;
        }
        this._cancellable.cancel();
        this._session.abort();
        this._session = null;
        this._cancellable = null;
        this._queue = [];
        this._lastWarn = null;
        this._log = () => {};
        this._onRecover = () => {};
        this._onResult = () => {};
        this._onScreenshotRequest = () => {};
    }
}

/**
 * Best-effort, detached delivery of the remaining samples (oldest first) plus the final
 * 'shutdown' sample. It owns its own Soup session and gives up at the first failure, so it
 * outlives neither the Sender nor the extension by more than FINAL_TIMEOUT_S.
 *
 * @param {object[]} samples
 * @param {Function} log - log(level, message)
 * @returns {Promise<number>} number of samples delivered
 */
export async function flushFinal(samples, log) {
    const cancellable = new Gio.Cancellable();
    const session = newSession(FINAL_TIMEOUT_S);
    let delivered = 0;
    try {
        const target = await loadConfig(cancellable);
        if (!target)
            return 0;
        for (const sample of samples) {
            const {status} = await postJson(session, target.uri, target.token, sample, cancellable);
            if (classifyStatus(status) === 'retry')
                break;
            delivered++;
        }
    } catch (e) {
        if (!isCancelled(e))
            log('warn', `final flush failed (${e.message})`);
    } finally {
        cancellable.cancel();
        session.abort();
    }
    return delivered;
}

/**
 * Run flushFinal() inside a nested main loop, bounded by `timeoutMs`. Only for the moment the
 * shell is shutting down, when nothing would otherwise get to run the asynchronous version.
 * (gnome-shell itself uses the same pattern in its own 'shutdown' handler.)
 *
 * @param {object[]} samples
 * @param {Function} log
 * @param {number} timeoutMs
 */
export function flushBlocking(samples, log, timeoutMs) {
    const loop = new GLib.MainLoop(null, false);
    const timeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
        loop.quit();
        return GLib.SOURCE_REMOVE;
    });
    let timedOut = true;
    flushFinal(samples, log).catch(() => {}).finally(() => {
        timedOut = false;
        loop.quit();
    });
    loop.run();
    if (!timedOut)
        GLib.Source.remove(timeoutId);
}
