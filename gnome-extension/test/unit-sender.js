// Unit tests for kiply@kiply.com/sender.js, run with plain gjs (no shell needed):
//
//   KIPLY_CONFIG_DIR=<tmp> gjs -m test/unit-sender.js        (see run-unit.sh)
//
// A throw-away Soup.Server on 127.0.0.1 plays the daemon. Covers: config resolution and
// validation, status classification, ordered delivery, outage queueing and flush in order,
// drop-oldest overflow, 4xx drop vs 401/5xx retry, token rotation, missing/invalid config,
// recovery callback, destroy() and flushFinal().

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Soup from 'gi://Soup?version=3.0';
import System from 'system';

import {
    MAX_QUEUE, MAX_RESPONSE_BYTES, MAX_SAMPLE_AGE_S, Sender, classifyStatus, configDir, describeStatus, flushFinal,
    loadConfig, parseBaseUrl, parseConfig, parsePauseReason, parsePausedUntil, parseScreenshotRequest, pruneStale,
} from '../kiply@kiply.com/sender.js';

const TOKEN = 'a'.repeat(64);
let failures = 0;
let checks = 0;

function check(cond, message) {
    checks++;
    if (!cond) {
        failures++;
        printerr(`  FAIL: ${message}`);
    }
}

function eq(actual, expected, message) {
    const a = JSON.stringify(actual);
    const e = JSON.stringify(expected);
    check(a === e, `${message} (expected ${e}, got ${a})`);
}

function sleep(ms) {
    return new Promise(resolve => {
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            resolve();
            return GLib.SOURCE_REMOVE;
        });
    });
}

async function until(predicate, timeoutMs, what) {
    const deadline = GLib.get_monotonic_time() / 1000 + timeoutMs;
    while (GLib.get_monotonic_time() / 1000 < deadline) {
        if (predicate())
            return true;
        await sleep(25);
    }
    check(false, `timeout waiting for ${what}`);
    return false;
}

// ---------------------------------------------------------------------- mock daemon

class MockDaemon {
    constructor() {
        this.token = TOKEN;
        this.forceStatus = null;
        this.pausedUntil = null;   // reported in every answer; undefined = omit the field
        this.redirectTo = null;    // answer 307 with this Location
        this.bigBody = 0;          // answer with this many bytes of junk
        this.screenshot = null;    // a `screenshot` request to put in the window answers
        this.received = [];        // {path, token, body, status}
        this.port = 0;
        this._server = null;
    }

    _handler(path) {
        return (server, msg) => {
            const token = msg.get_request_headers().get_one('X-Kiply-Token');
            const bytes = msg.get_request_body().flatten();
            let body = null;
            try {
                body = JSON.parse(new TextDecoder().decode(bytes.get_data()));
            } catch {
                body = null;
            }
            let status = 200;
            if (this.forceStatus !== null)
                status = this.forceStatus;
            else if (token !== this.token)
                status = 401;
            else if (body === null)
                status = 400;
            if (this.redirectTo) {
                status = 307;
                msg.get_response_headers().append('Location', this.redirectTo);
            }
            this.received.push({path, token, body, status});
            msg.set_status(status, null);
            let payload;
            if (this.bigBody)
                payload = new TextEncoder().encode('x'.repeat(this.bigBody));
            else {
                const doc = {ok: status === 200};
                if (this.pausedUntil !== undefined)
                    doc.paused_until = this.pausedUntil;
                if (this.screenshot && path === 'window')
                    doc.screenshot = this.screenshot;
                payload = new TextEncoder().encode(JSON.stringify(doc));
            }
            msg.set_response('application/json', Soup.MemoryUse.COPY, payload);
        };
    }

    start() {
        this._server = new Soup.Server();
        this._server.add_handler('/api/ingest/window', this._handler('window'));
        this._server.add_handler('/api/ingest/pause', this._handler('pause'));
        this._server.add_handler('/api/ingest/screenshot', this._handler('screenshot'));
        this._server.listen_local(this.port, Soup.ServerListenOptions.IPV4_ONLY);
        this.port = this._server.get_uris()[0].get_port();
    }

    stop() {
        this._server?.disconnect();
        this._server = null;
    }

    get url() {
        return `http://127.0.0.1:${this.port}`;
    }

    accepted() {
        return this.received.filter(r => r.path === 'window' && r.status === 200).map(r => r.body);
    }
}

function writeConfig(dir, cfg) {
    GLib.mkdir_with_parents(dir, 0o700);
    const path = GLib.build_filenamev([dir, 'extension.json']);
    GLib.file_set_contents(path, typeof cfg === 'string' ? cfg : JSON.stringify(cfg));
}

function deleteConfig(dir) {
    Gio.File.new_for_path(GLib.build_filenamev([dir, 'extension.json'])).delete(null);
}

function newSender(extra = {}) {
    const logs = [];
    const sender = new Sender({log: (level, msg) => logs.push(`${level}: ${msg}`), ...extra});
    return {sender, logs};
}

// Samples carry a recent ts: the sender drops queued samples older than MAX_SAMPLE_AGE_S.
const T0 = Math.floor(GLib.get_real_time() / 1e6);
const sample = n => ({v: 1, ts: T0 + n, reason: 'heartbeat', locked: false, idle_ms: n, focus: null, windows: null});

// ---------------------------------------------------------------------- tests

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test('configDir honours KIPLY_CONFIG_DIR, ~ and the XDG default', async () => {
    const saved = GLib.getenv('KIPLY_CONFIG_DIR');
    GLib.setenv('KIPLY_CONFIG_DIR', '/tmp/x-kiply-cfg', true);
    eq(configDir(), '/tmp/x-kiply-cfg', 'explicit dir');
    GLib.setenv('KIPLY_CONFIG_DIR', '~/kiply-cfg', true);
    eq(configDir(), `${GLib.get_home_dir()}/kiply-cfg`, 'tilde expansion');
    GLib.unsetenv('KIPLY_CONFIG_DIR');
    eq(configDir(), `${GLib.get_user_config_dir()}/kiply`, 'default is <XDG config>/kiply');
    if (saved !== null)
        GLib.setenv('KIPLY_CONFIG_DIR', saved, true);
});

test('parseConfig accepts exactly http://127.0.0.1[:port] and http://localhost[:port] with a token', async () => {
    check(parseConfig({url: 'http://127.0.0.1:8731', token: TOKEN}) !== null, 'loopback accepted');
    check(parseConfig({url: 'http://127.0.0.1', token: TOKEN}) !== null, 'no port accepted');
    check(parseConfig({url: 'http://localhost:8731/', token: TOKEN}) !== null, 'localhost with trailing slash accepted');
    eq(parseConfig({url: 'http://127.0.0.1:8731', token: TOKEN}).uri.to_string(),
        'http://127.0.0.1:8731/api/ingest/window', 'ingest path appended');
    eq(parseConfig({url: 'http://localhost:9/', token: TOKEN}).pauseUri.to_string(),
        'http://localhost:9/api/ingest/pause', 'pause path appended');
    eq(parseConfig({url: 'http://127.0.0.1:8731', token: ''}), null, 'empty token rejected');
    eq(parseConfig({url: 'http://127.0.0.1:8731'}), null, 'missing token rejected');
    eq(parseConfig({url: 'http://127.0.0.1:8731', token: 5}), null, 'non-string token rejected');
    eq(parseConfig(null), null, 'null rejected');
    eq(parseConfig({token: TOKEN}), null, 'missing url rejected');
});

test('loopback pinning refuses every URL that is not exactly the daemon address', async () => {
    const refused = [
        'http://example.com:8731', 'http://10.0.0.5:8731', 'http://192.0.2.1:8731', 'http://0.0.0.0:8731',
        'http://127.0.0.2:8731', 'http://127.0.0.1.evil.example:8731', 'http://evil-127.0.0.1:8731',
        'http://localhost.evil.example', 'http://notlocalhost:8731',
        'http://127.0.0.1@evil.example', 'http://127.0.0.1:8731@evil.example', 'http://user:pw@127.0.0.1:8731',
        'http://evil.example#@127.0.0.1', 'http://evil.example?@127.0.0.1', 'http://evil.example\\@127.0.0.1',
        'http://127.0.0.1:8731/base', 'http://127.0.0.1:8731/?x=1', 'http://127.0.0.1:8731#frag',
        'http://127.0.0.1:8731//evil.example', 'http://127.0.0.1:8731/../x',
        'https://127.0.0.1:8731', 'ftp://127.0.0.1', 'HTTP://127.0.0.1:8731', 'http://LOCALHOST:8731',
        'http://[::1]:8731', 'http://[::ffff:127.0.0.1]:8731', 'http://2130706433:8731', 'http://0x7f.1:8731',
        'http://127.1:8731', 'http://127.0.0.1:0', 'http://127.0.0.1:65536', 'http://127.0.0.1:99999999',
        'http://127.0.0.1:', 'http://127.0.0.1:80a', ' http://127.0.0.1:8731', 'http://127.0.0.1:8731 ',
        'http://127.0.0.1:8731\n', 'http://127.0.0.1:8731\r\n', '//127.0.0.1:8731', '127.0.0.1:8731', '',
        'not a url', 'http://', 'http:///127.0.0.1',
    ];
    for (const url of refused) {
        eq(parseBaseUrl(url), null, `refused: ${JSON.stringify(url)}`);
        eq(parseConfig({url, token: TOKEN}), null, `parseConfig refuses ${JSON.stringify(url)}`);
    }
    for (const bad of [null, undefined, 5, {}, ['http://127.0.0.1']])
        eq(parseBaseUrl(bad), null, `non-string refused: ${JSON.stringify(bad)}`);
    eq(parseBaseUrl('http://127.0.0.1:8731'), 'http://127.0.0.1:8731', 'canonical form accepted');
    eq(parseBaseUrl('http://localhost:65535/'), 'http://localhost:65535', 'highest port accepted');
    eq(parseBaseUrl('http://127.0.0.1:0080'), 'http://127.0.0.1:80', 'port is normalised');
});

test('a refused URL in extension.json sends nothing anywhere', async ctx => {
    ctx.daemon.received = [];
    const {sender, logs} = newSender();
    for (const url of ['http://evil.example', 'http://127.0.0.1.evil.example', 'http://user@127.0.0.1:1', 'https://127.0.0.1:1']) {
        writeConfig(ctx.cfg, {url, token: TOKEN});
        sender.enqueue(sample(1));
        await sleep(150);
    }
    eq(ctx.daemon.received.length, 0, 'the daemon (and so any 127.0.0.1 port) saw nothing');
    check(sender.queueLength >= 1, 'samples stay queued');
    check(logs.filter(l => l.startsWith('warn')).length === 1, 'one warning only');
    const r = await sender.control({v: 1, action: 'resume'});
    check(!r.ok && r.kind === 'config', `control refuses too (got ${JSON.stringify(r)})`);
    sender.destroy();
});

test('classifyStatus follows the contract', async () => {
    eq(['ok', 'ok'], [classifyStatus(200), classifyStatus(204)], '2xx ok');
    eq(classifyStatus(400), 'drop', '400 drop');
    eq(classifyStatus(404), 'drop', '404 drop');
    eq(classifyStatus(413), 'drop', '413 drop');
    eq(classifyStatus(401), 'retry', '401 retried (token may be rotated)');
    eq(classifyStatus(408), 'retry', '408 retry');
    eq(classifyStatus(429), 'retry', '429 retry');
    eq(classifyStatus(403), 'drop', '403 drop');
    eq(classifyStatus(307), 'drop', '3xx is never followed nor retried');
    eq(classifyStatus(500), 'retry', '500 retry');
    eq(classifyStatus(503), 'retry', '503 retry');
});

test('loadConfig reads fresh, rejects invalid files', async ctx => {
    const c = new Gio.Cancellable();
    deleteIfExists(ctx.cfg);
    eq(await loadConfig(c), null, 'missing file -> null');
    writeConfig(ctx.cfg, '{not json');
    eq(await loadConfig(c), null, 'invalid JSON -> null');
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    check((await loadConfig(c))?.token === TOKEN, 'valid file parsed');
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: 'rotated'});
    check((await loadConfig(c))?.token === 'rotated', 'a rewritten file is picked up immediately');
});

test('samples are delivered in order, one at a time', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const {sender, logs} = newSender();
    for (let i = 0; i < 20; i++)
        sender.enqueue(sample(i));
    await until(() => ctx.daemon.accepted().length === 20, 5000, '20 samples');
    eq(ctx.daemon.accepted().map(s => s.idle_ms), [...Array(20).keys()], 'order preserved');
    eq(sender.queueLength, 0, 'queue empty');
    eq(logs, [], 'no log output on the happy path');
    sender.destroy();
});

test('outage: samples are queued, flushed in order after the daemon returns, recovery callback fires once', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    let recovered = 0;
    const {sender, logs} = newSender({onRecover: () => recovered++});
    sender.enqueue(sample(0));
    await until(() => ctx.daemon.accepted().length === 1, 3000, 'first sample');
    ctx.daemon.stop();
    for (let i = 1; i <= 6; i++) {
        sender.enqueue(sample(i));
        await sleep(30);
    }
    await sleep(1500); // let a few retries fail
    check(sender.queueLength === 6, `6 samples queued while down (got ${sender.queueLength})`);
    ctx.daemon.start();
    await until(() => ctx.daemon.accepted().length === 7, 8000, 'flush after restart');
    eq(ctx.daemon.accepted().map(s => s.idle_ms), [0, 1, 2, 3, 4, 5, 6], 'ordered, no loss, no duplicates');
    eq(recovered, 1, 'onRecover called exactly once');
    check(logs.filter(l => l.startsWith('warn')).length === 1, `one warning for the whole outage (got ${logs.length}: ${logs})`);
    check(logs.some(l => l.includes('reachable again')), 'recovery logged');
    sender.destroy();
});

test('queue is bounded at 120 and drops the oldest samples first', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    eq(MAX_QUEUE, 120, 'default bound is 120');
    const {sender} = newSender();
    ctx.daemon.stop();
    for (let i = 0; i < 150; i++)
        sender.enqueue(sample(i));
    await sleep(300);
    check(sender.queueLength <= 120, `queue bounded (got ${sender.queueLength})`);
    ctx.daemon.start();
    await until(() => sender.queueLength === 0, 8000, 'flush');
    await sleep(100);
    const got = ctx.daemon.accepted().map(s => s.idle_ms);
    check(got.length >= 119 && got.length <= 121, `about 120 samples delivered (got ${got.length})`);
    eq(got[got.length - 1], 149, 'newest sample retained');
    check(got[0] >= 29 && got[0] <= 31, `oldest samples dropped (first idle_ms ${got[0]})`);
    check(got.every((v, i) => i === 0 || v === got[i - 1] + 1), 'retained samples are contiguous and ordered');
    sender.destroy();
});

test('pruneStale drops the head samples older than the limit, in place', async () => {
    eq(MAX_SAMPLE_AGE_S, 570, 'a margin under the 600 s the daemon accepts');
    const q = [{ts: 100}, {ts: 429}, {ts: 430}, {ts: 431}, {ts: 10}];
    eq(pruneStale(q, 1000), 2, 'two samples more than 570 s old');
    eq(q.map(x => x.ts), [430, 431, 10], 'from the head only, like the Chrome extension');
    eq(pruneStale(q, 1000), 0, 'nothing left at the head to drop');
    const odd = [{ts: 'x'}, {ts: 1}];
    eq(pruneStale(odd, 1e9), 0, 'a sample without a numeric ts is never judged');
    eq(pruneStale([], 1e9), 0, 'empty queue');
});

test('after a long outage the samples the daemon would refuse are dropped, not replayed', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    let clock = T0;
    const results = [];
    const {sender, logs} = newSender({now: () => clock, onResult: r => results.push(r)});
    ctx.daemon.stop();
    for (let i = 0; i < 5; i++)
        sender.enqueue(sample(i));
    await sleep(1200); // a few retries fail
    eq(sender.queueLength, 5, 'everything queued while the daemon is down');
    clock = T0 + 573; // samples 0, 1 and 2 are now more than 570 s old, 3 and 4 are not
    ctx.daemon.start();
    await until(() => sender.queueLength === 0, 8000, 'flush after the outage');
    await sleep(100);
    eq(ctx.daemon.accepted().map(s => s.idle_ms), [3, 4], 'only the samples the daemon still accepts were sent');
    eq(ctx.daemon.received.filter(r => r.status !== 200).length, 0, 'no refusal (400 bad_ts) was collected');
    eq(sender.stats.stale, 3, 'counted as stale');
    check(results.length > 0 && results[results.length - 1].ok === true, 'the indicator ends green');
    check(logs.some(l => l.includes('older than 570 s')), 'the drop is logged');
    // the final flush gets no stale sample either
    ctx.daemon.stop();
    sender.enqueue(sample(10));
    sender.enqueue(sample(600));
    clock = T0 + 590;
    eq(sender.takeQueue().map(s => s.idle_ms), [600], 'takeQueue leaves the stale ones out');
    sender.destroy();
    ctx.daemon.start();
});

test('4xx drops the sample without retrying; 5xx keeps and retries it', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const {sender, logs} = newSender();
    ctx.daemon.forceStatus = 400;
    sender.enqueue(sample(1));
    await until(() => sender.queueLength === 0, 3000, 'drop on 400');
    await sleep(1500);
    eq(ctx.daemon.received.filter(r => r.status === 400).length, 1, '400: exactly one attempt');
    check(logs.some(l => l.includes('HTTP 400')), '400 logged');

    ctx.daemon.forceStatus = 500;
    sender.enqueue(sample(2));
    await until(() => ctx.daemon.received.filter(r => r.status === 500).length >= 2, 6000, 'retries on 500');
    check(sender.queueLength === 1, 'sample kept while the daemon answers 500');
    ctx.daemon.forceStatus = null;
    await until(() => ctx.daemon.accepted().length === 1, 8000, 'delivered after 500 clears');
    eq(ctx.daemon.accepted()[0].idle_ms, 2, 'the kept sample was delivered');
    sender.destroy();
});

test('token rotation: 401 is retried with the freshly re-read token', async ctx => {
    ctx.daemon.received = [];
    ctx.daemon.token = TOKEN;
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: 'stale-token'});
    const {sender} = newSender();
    sender.enqueue(sample(1));
    await until(() => ctx.daemon.received.some(r => r.status === 401), 3000, 'a 401');
    check(sender.queueLength === 1, 'sample kept after 401');
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    await until(() => ctx.daemon.accepted().length === 1, 8000, 'delivery with the new token');
    sender.destroy();
});

test('missing or invalid extension.json queues, then flushes when it appears', async ctx => {
    ctx.daemon.received = [];
    deleteIfExists(ctx.cfg);
    const {sender, logs} = newSender();
    sender.enqueue(sample(1));
    sender.enqueue(sample(2));
    await sleep(1500);
    eq(sender.queueLength, 2, 'queued while the config is missing');
    check(logs.filter(l => l.includes('extension.json')).length === 1, 'one warning only');
    writeConfig(ctx.cfg, {url: 'http://evil.example.com', token: TOKEN});
    await sleep(2500);
    eq(ctx.daemon.received.length, 0, 'nothing sent to a non-loopback target');
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    await until(() => ctx.daemon.accepted().length === 2, 8000, 'flush once the config is valid');
    eq(ctx.daemon.accepted().map(s => s.idle_ms), [1, 2], 'ordered');
    sender.destroy();
});

test('destroy() stops delivery and clears everything', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    ctx.daemon.stop();
    const {sender} = newSender();
    sender.enqueue(sample(1));
    await sleep(200); // failure -> retry timer armed
    sender.destroy();
    sender.enqueue(sample(2));
    eq(sender.queueLength, 0, 'enqueue after destroy is ignored');
    ctx.daemon.start();
    await sleep(2500);
    eq(ctx.daemon.received.length, 0, 'no delivery after destroy (retry source removed)');
    sender.destroy(); // idempotent
});

test('flushFinal delivers everything in order, gives up at the first failure', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const n = await flushFinal([sample(1), sample(2), sample(3)], () => {});
    eq(n, 3, 'three delivered');
    eq(ctx.daemon.accepted().map(s => s.idle_ms), [1, 2, 3], 'ordered');
    ctx.daemon.stop();
    const t0 = GLib.get_monotonic_time();
    const m = await flushFinal([sample(4), sample(5)], () => {});
    eq(m, 0, 'nothing delivered while the daemon is down');
    check((GLib.get_monotonic_time() - t0) / 1e6 < 3, 'returns quickly when the daemon is down');
    ctx.daemon.start();
});

test('408 and 429 are retried like 401 and 5xx', async ctx => {
    for (const status of [408, 429]) {
        ctx.daemon.received = [];
        writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
        const {sender} = newSender();
        ctx.daemon.forceStatus = status;
        sender.enqueue(sample(status));
        await until(() => ctx.daemon.received.filter(r => r.status === status).length >= 2, 6000, `retries on ${status}`);
        check(sender.queueLength === 1, `${status}: sample kept`);
        ctx.daemon.forceStatus = null;
        await until(() => ctx.daemon.accepted().length === 1, 8000, `delivered after ${status} clears`);
        sender.destroy();
    }
});

test('statuses missing from the Soup.Status enum (418, 451, 599) are handled by number', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const results = [];
    const {sender} = newSender({onResult: r => results.push(r)});
    ctx.daemon.forceStatus = 418;
    sender.enqueue(sample(1));
    await until(() => results.length >= 1, 3000, 'result for 418');
    eq([results[0].kind, results[0].status], ['rejected', 418], '418 is a payload problem: dropped');
    eq(sender.queueLength, 0, '418 sample dropped');
    ctx.daemon.forceStatus = 599;
    sender.enqueue(sample(2));
    await until(() => results.some(r => r.status === 599), 3000, 'result for 599');
    eq(results.find(r => r.status === 599).kind, 'server', '599 is a server error (retried, not a network error)');
    check(sender.queueLength === 1, '599 sample kept for retry');
    ctx.daemon.forceStatus = null;
    await until(() => sender.queueLength === 0, 8000, 'delivered after 599 clears');
    sender.destroy();
});

test('a redirect is never followed (the token and titles cannot be forwarded elsewhere)', async ctx => {
    const other = new MockDaemon();
    other.start();
    ctx.daemon.received = [];
    ctx.daemon.redirectTo = `${other.url}/api/ingest/window`;
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const {sender} = newSender();
    sender.enqueue(sample(1));
    await until(() => sender.queueLength === 0, 4000, 'redirected sample dropped');
    await sleep(300);
    eq(other.received.length, 0, 'the redirect target received nothing');
    eq(ctx.daemon.received.length, 1, 'exactly one attempt: a 307 is dropped, not retried');
    const r = await sender.control({v: 1, action: 'resume'});
    check(!r.ok && r.kind === 'rejected' && r.status === 307, `control: 307 reported as rejected (got ${JSON.stringify(r)})`);
    eq(other.received.length, 0, 'still nothing at the redirect target');
    ctx.daemon.redirectTo = null;
    sender.destroy();
    other.stop();
});

test('parsePausedUntil reads the daemon answer defensively', async () => {
    const parse = text => parsePausedUntil(new TextEncoder().encode(text));
    eq(parse('{"ok":true,"paused_until":1764770000.5}'), 1764770000.5, 'a number');
    eq(parse('{"ok":true,"paused_until":null}'), null, 'null = not paused');
    eq(parse('{"ok":true,"paused_until":0}'), null, '0 = not paused');
    eq(parse('{"ok":true}'), undefined, 'absent -> unknown');
    eq(parse('{"paused_until":"soon"}'), undefined, 'string -> unknown');
    eq(parse('{"paused_until":-5}'), undefined, 'negative -> unknown');
    eq(parse('{"paused_until":1e999}'), undefined, 'infinite -> unknown');
    eq(parse('not json'), undefined, 'garbage -> unknown');
    eq(parse(''), undefined, 'empty -> unknown');
    eq(parse('[1]'), undefined, 'array -> unknown');
    eq(parse('null'), undefined, 'JSON null -> unknown');
});

test('parsePauseReason tells the tracking schedule from a pause', async () => {
    const parse = text => parsePauseReason(new TextEncoder().encode(text));
    eq(parse('{"ok":true,"paused_until":1764770000.5,"pause_reason":"schedule"}'), 'schedule', 'the schedule');
    eq(parse('{"ok":true,"paused_until":1764770000.5,"pause_reason":"manual"}'), 'manual', 'a pause');
    eq(parse('{"ok":true,"paused_until":null,"pause_reason":null}'), null, 'recording');
    eq(parse('{"ok":true,"paused_until":null}'), undefined, 'an older daemon');
    eq(parse('{"pause_reason":"holiday"}'), undefined, 'unknown value -> unknown');
    eq(parse('{"pause_reason":1}'), undefined, 'number -> unknown');
    eq(parse('not json'), undefined, 'garbage -> unknown');
});

test('describeStatus gives the user an actionable, title-free message', async () => {
    eq(describeStatus(401).kind, 'auth', '401 -> auth');
    check(describeStatus(401).message.includes('401'), '401 message names the status');
    eq(describeStatus(503).kind, 'server', '503 -> server');
    eq(describeStatus(429).kind, 'server', '429 -> server');
    eq(describeStatus(408).kind, 'server', '408 -> server');
    eq(describeStatus(400).kind, 'rejected', '400 -> rejected');
    eq(describeStatus(307).kind, 'rejected', '307 -> rejected');
});

test('onResult reports every attempt: ok with paused_until, then each failure kind', async ctx => {
    ctx.daemon.received = [];
    ctx.daemon.token = TOKEN;
    ctx.daemon.pausedUntil = null;
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const results = [];
    const {sender} = newSender({onResult: r => results.push(r)});
    sender.enqueue(sample(1));
    await until(() => results.length >= 1, 3000, 'first result');
    eq(results[0], {ok: true, source: 'sample', pausedUntil: null}, 'ok, not paused');

    ctx.daemon.pausedUntil = 1764770000.5;
    sender.enqueue(sample(2));
    await until(() => results.length >= 2, 3000, 'second result');
    eq(results[1], {ok: true, source: 'sample', pausedUntil: 1764770000.5}, 'ok, paused_until read from the answer');

    ctx.daemon.pausedUntil = undefined;
    sender.enqueue(sample(3));
    await until(() => results.length >= 3, 3000, 'third result');
    eq(results[2].pausedUntil, undefined, 'an answer without the field leaves the pause state unknown');
    ctx.daemon.pausedUntil = null;

    ctx.daemon.forceStatus = 401;
    sender.enqueue(sample(4));
    await until(() => results.some(r => r.kind === 'auth'), 3000, 'auth failure');
    const auth = results.find(r => r.kind === 'auth');
    eq([auth.ok, auth.status, auth.source], [false, 401, 'sample'], '401 -> kind auth, status 401');
    check(auth.message.includes('401'), 'message mentions 401');

    ctx.daemon.forceStatus = 503;
    await until(() => results.some(r => r.kind === 'server'), 6000, 'server failure');
    eq(results.find(r => r.kind === 'server').status, 503, '503 -> kind server');

    ctx.daemon.forceStatus = 400;
    await until(() => results.some(r => r.kind === 'rejected'), 8000, 'rejected');
    eq(results.find(r => r.kind === 'rejected').status, 400, '400 -> kind rejected');

    ctx.daemon.forceStatus = null;
    ctx.daemon.stop();
    sender.enqueue(sample(5));
    await until(() => results.some(r => r.kind === 'network'), 6000, 'network failure');
    const net = results.find(r => r.kind === 'network');
    eq([net.ok, net.status], [false, null], 'network failure has no status');
    check(/unreachable/.test(net.message), `message says unreachable (${net.message})`);

    ctx.daemon.start();
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    deleteIfExists(ctx.cfg);
    await until(() => results.some(r => r.kind === 'config'), 6000, 'config failure');
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    await until(() => sender.queueLength === 0, 10000, 'queue drained after recovery');
    check(results[results.length - 1].ok, 'the last result is ok again');
    sender.destroy();
});

test('a throwing onResult callback cannot break delivery', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const {sender, logs} = newSender({onResult: () => {
        throw new Error('boom');
    }});
    sender.enqueue(sample(1));
    sender.enqueue(sample(2));
    await until(() => ctx.daemon.accepted().length === 2, 4000, 'both delivered');
    check(logs.some(l => l.startsWith('error') && l.includes('boom')), 'the failure is logged');
    sender.destroy();
});

test('control(): pause / resume bodies, token header, paused_until, no retry, no queueing', async ctx => {
    ctx.daemon.received = [];
    ctx.daemon.pausedUntil = 1764770000.5;
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const results = [];
    const {sender} = newSender({onResult: r => results.push(r)});

    let r = await sender.control({v: 1, action: 'pause', minutes: 30});
    eq(r, {ok: true, source: 'control', pausedUntil: 1764770000.5}, 'pause answered with paused_until');
    eq(ctx.daemon.received[0].path, 'pause', 'POST /api/ingest/pause');
    eq(ctx.daemon.received[0].body, {v: 1, action: 'pause', minutes: 30}, 'body as in the contract');
    eq(ctx.daemon.received[0].token, TOKEN, 'X-Kiply-Token sent');
    eq(results.length, 1, 'the result was also reported through onResult');

    ctx.daemon.pausedUntil = null;
    r = await sender.control({v: 1, action: 'resume'});
    eq(r, {ok: true, source: 'control', pausedUntil: null}, 'resume answered with paused_until null');

    ctx.daemon.forceStatus = 401;
    r = await sender.control({v: 1, action: 'pause', until: 'tomorrow'});
    check(!r.ok && r.kind === 'auth' && r.status === 401, `401 reported (got ${JSON.stringify(r)})`);
    await sleep(1500);
    eq(ctx.daemon.received.filter(x => x.path === 'pause').length, 3, 'a failed control request is not retried');
    eq(sender.queueLength, 0, 'and never queued');

    ctx.daemon.forceStatus = 503;
    r = await sender.control({v: 1, action: 'resume'});
    check(!r.ok && r.kind === 'server', 'a 503 is reported as a server error');
    ctx.daemon.forceStatus = null;

    ctx.daemon.stop();
    r = await sender.control({v: 1, action: 'resume'});
    check(!r.ok && r.kind === 'network', 'an unreachable daemon is reported');
    ctx.daemon.start();
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});

    deleteIfExists(ctx.cfg);
    r = await sender.control({v: 1, action: 'resume'});
    check(!r.ok && r.kind === 'config', 'a missing extension.json is reported');
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});

    sender.destroy();
    r = await sender.control({v: 1, action: 'resume'});
    check(!r.ok, 'control after destroy() fails cleanly');
});

test('control(): a rotated token is re-read for every request', async ctx => {
    ctx.daemon.received = [];
    ctx.daemon.token = 'rotated-token';
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const {sender} = newSender();
    let r = await sender.control({v: 1, action: 'resume'});
    check(!r.ok && r.kind === 'auth', 'stale token -> auth');
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: 'rotated-token'});
    r = await sender.control({v: 1, action: 'resume'});
    check(r.ok, 'fresh token accepted');
    ctx.daemon.token = TOKEN;
    sender.destroy();
});

test('an oversized or non-JSON answer body is bounded and harmless', async ctx => {
    ctx.daemon.received = [];
    ctx.daemon.bigBody = 5 * 1024 * 1024;
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    check(MAX_RESPONSE_BYTES <= 64 * 1024, 'the read cap is small');
    const results = [];
    const {sender} = newSender({onResult: r => results.push(r)});
    sender.enqueue(sample(1));
    await until(() => results.length >= 1, 5000, 'result for a 5 MiB answer');
    eq(results[0], {ok: true, source: 'sample', pausedUntil: undefined}, 'status honoured, body ignored');
    eq(sender.queueLength, 0, 'sample counted as delivered');
    ctx.daemon.bigBody = 0;
    sender.enqueue(sample(2));
    await until(() => results.length >= 2, 3000, 'next sample still works');
    eq(sender.stats.sent, 2, 'two delivered');
    sender.destroy();
});

test('parseScreenshotRequest reads a request defensively and clamps its numbers', async () => {
    const enc = doc => new TextEncoder().encode(JSON.stringify(doc));
    const id = 'ab'.repeat(12);
    eq(parseScreenshotRequest(enc({ok: true, screenshot: {id, window_id: '42', max_width: 1280, quality: 70,
        thumb_width: 320, thumb_quality: 60}})),
    {id, windowId: '42', maxWidth: 1280, quality: 70, thumbWidth: 320, thumbQuality: 60}, 'a request');
    eq(parseScreenshotRequest(enc({ok: true})), null, 'no request');
    eq(parseScreenshotRequest(new TextEncoder().encode('not json')), null, 'not JSON');
    for (const bad of [{id: 'x', window_id: '1'}, {id, window_id: 'a1'}, {id: id.toUpperCase(), window_id: '1'},
        {id, window_id: 42}, {id, window_id: '1'.repeat(21)}, null, 'yes'])
        eq(parseScreenshotRequest(enc({screenshot: bad})), null, `refused: ${JSON.stringify(bad)}`);
    const huge = parseScreenshotRequest(enc({screenshot: {id, window_id: '1', max_width: 1e9, quality: -5,
        thumb_width: 'big'}}));
    eq([huge.maxWidth, huge.quality, huge.thumbWidth, huge.thumbQuality], [1920, 10, 320, 60], 'clamped');
});

test('a screenshot request reaches its callback with the sample it answered; upload() posts once', async ctx => {
    ctx.daemon.received = [];
    writeConfig(ctx.cfg, {url: ctx.daemon.url, token: TOKEN});
    const id = '0f'.repeat(12);
    ctx.daemon.screenshot = {id, window_id: '7'};
    const asked = [];
    const {sender} = newSender({onScreenshotRequest: (req, s) => asked.push([req.id, req.windowId, s.ts])});
    sender.enqueue(sample(3));
    await until(() => asked.length === 1, 3000, 'the screenshot callback');
    eq(asked[0], [id, '7', T0 + 3], 'the request and the sample it answered');
    ctx.daemon.screenshot = null;
    const status = await sender.upload({id, window_id: '7', full: 'AAAA', thumb: 'AAAA'});
    eq(status, 200, 'posted');
    const posted = ctx.daemon.received.filter(r => r.path === 'screenshot');
    eq(posted.map(r => [r.body.id, r.token]), [[id, TOKEN]], 'one request to /api/ingest/screenshot with the token');
    ctx.daemon.forceStatus = 500;
    eq(await sender.upload({id, window_id: '7', full: 'AAAA', thumb: 'AAAA'}), 500, 'a failure is reported');
    ctx.daemon.forceStatus = null;
    await sleep(300);
    eq(ctx.daemon.received.filter(r => r.path === 'screenshot').length, 2, 'never retried');
    eq(sender.queueLength, 0, 'nothing queued');
    sender.destroy();
    eq(await sender.upload({id}), null, 'nothing after destroy()');
});

function deleteIfExists(dir) {
    try {
        deleteConfig(dir);
    } catch {
        // already absent
    }
}

// ---------------------------------------------------------------------- runner

const cfg = GLib.getenv('KIPLY_CONFIG_DIR');
if (!cfg || !cfg.startsWith('/tmp/')) {
    printerr('refusing to run: set KIPLY_CONFIG_DIR to a throw-away directory under /tmp');
    System.exit(2);
}

const daemon = new MockDaemon();
daemon.start();
const ctx = {cfg, daemon};

// Optional argument: run only the tests whose name contains it (run-unit.sh <substring>).
const only = System.programArgs[0] ?? '';
for (const [name, fn] of tests) {
    if (!name.includes(only))
        continue;
    const before = failures;
    try {
        await fn(ctx);
    } catch (e) {
        failures++;
        printerr(`  EXCEPTION: ${e.message}\n${e.stack}`);
    }
    print(`${failures === before ? 'ok  ' : 'FAIL'} ${name}`);
}

daemon.stop();
print(`\n${checks} checks, ${failures} failure(s)`);
System.exit(failures ? 1 : 0);
