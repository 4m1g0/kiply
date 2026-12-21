// Kiply window collector: what the panel indicator shows, derived from POST results.
//
// Pure logic with no shell imports (only GLib for local time formatting), so it is unit-tested with
// plain gjs (test/unit-sender.js). The indicator only renders what snapshot() says.

import GLib from 'gi://GLib';

const nowS = () => GLib.get_real_time() / 1e6;

/** "18:30", or "tomorrow 00:00" / "Sat 09:00" when the day differs from today's. */
export function formatClock(unixS, now = nowS()) {
    const when = GLib.DateTime.new_from_unix_local(Math.floor(unixS));
    const today = GLib.DateTime.new_from_unix_local(Math.floor(now));
    if (!when || !today)
        return '?';
    const clock = when.format('%H:%M');
    const day = when.format('%F');
    if (day === today.format('%F'))
        return clock;
    if (day === today.add_days(1).format('%F'))
        return `tomorrow ${clock}`;
    return `${when.format('%a')} ${clock}`;
}

function formatSeconds(unixS) {
    return GLib.DateTime.new_from_unix_local(Math.floor(unixS))?.format('%H:%M:%S') ?? '?';
}

const HEADLINES = {
    config: 'No daemon configuration',
    network: 'Daemon unreachable',
    auth: 'Token rejected (HTTP 401)',
    server: 'Daemon error',
    rejected: 'Request rejected',
};

/**
 * Tracks the outcome of the latest POSTs. 'unknown' until the first answer, 'error' while the
 * latest attempt failed, 'paused' while the daemon reports an active pause (a pause the user asked
 * for, or the time outside the user's tracking schedule: `pause_reason` "schedule"), else 'ok'.
 */
export class StatusModel {
    /** @param {object} [opts] @param {Function} [opts.now] - unix seconds, injectable for tests */
    constructor({now = nowS} = {}) {
        this._now = now;
        this._heard = false;       // the daemon answered at least once
        this._error = null;        // failure of the latest attempt, cleared by the next success
        this._lastError = null;    // {message, kind, status, at}: kept after recovery
        this._pausedUntil = null;
        this._pauseReason = null;  // 'schedule' while the daemon is outside the tracking schedule
    }

    /** @param {import('./sender.js').Result} result */
    apply(result) {
        if (result.ok) {
            this._heard = true;
            this._error = null;
            // undefined: the answer carried no pause information; keep what we knew.
            if (result.pausedUntil !== undefined) {
                this._pausedUntil = result.pausedUntil;
                this._pauseReason = result.pauseReason ?? null;
            }
            return;
        }
        this._error = {
            kind: result.kind, status: result.status ?? null, message: result.message, at: this._now(),
        };
        this._lastError = this._error;
    }

    get level() {
        if (this._error)
            return 'error';
        if (this._isPaused())
            return 'paused';
        return this._heard ? 'ok' : 'unknown';
    }

    _isPaused() {
        return this._pausedUntil !== null && this._pausedUntil > this._now();
    }

    _isScheduled() {
        return this._isPaused() && this._pauseReason === 'schedule';
    }

    /**
     * @returns {{level: string, headline: string, lastError: string|null, paused: boolean, key: string}}
     *     `paused`: a pause that Resume ends (not the tracking schedule, which only Settings changes);
     *     `key` changes whenever anything displayed changes (the indicator skips redundant updates)
     */
    snapshot() {
        const level = this.level;
        const now = this._now();
        let headline;
        if (level === 'error')
            headline = HEADLINES[this._error.kind] ?? 'Daemon problem';
        else if (level === 'paused' && this._isScheduled())
            headline = `Outside schedule until ${formatClock(this._pausedUntil, now)}`;
        else if (level === 'paused')
            headline = `Paused until ${formatClock(this._pausedUntil, now)}`;
        else if (level === 'ok')
            headline = 'Connected, tracking';
        else
            headline = 'Waiting for the daemon';

        const last = this._lastError;
        const lastError = last ? `Last error: ${last.message} (${formatSeconds(last.at)})` : null;
        return {
            level,
            headline,
            lastError,
            paused: this._isPaused() && !this._isScheduled(),
            key: JSON.stringify([level, headline, lastError, this._isScheduled()]),
        };
    }
}
