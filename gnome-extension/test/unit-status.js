// Unit tests for kiply@kiply.com/status.js and launch.js, run with plain gjs
// (test/run-unit.sh). No shell and no network involved.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import System from 'system';

import {findKiply, openKiply} from '../kiply@kiply.com/launch.js';
import {MAX_TITLE_CHARS, MAX_WINDOWS, clipTitle, cropBox, limitWindows, pngSize, scalePlan} from '../kiply@kiply.com/payload.js';
import {StatusModel, formatClock} from '../kiply@kiply.com/status.js';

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
        await sleep(20);
    }
    check(false, `timeout waiting for ${what}`);
    return false;
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

const ok = (pausedUntil, pauseReason) => ({ok: true, source: 'sample', pausedUntil, pauseReason});
const fail = (kind, status, message = `m-${kind}`) => ({ok: false, source: 'sample', kind, status, message});

// ---------------------------------------------------------------------- status model

test('StatusModel: unknown -> ok -> paused -> ok, driven by paused_until', async () => {
    let now = 1_000_000;
    const model = new StatusModel({now: () => now});
    eq(model.level, 'unknown', 'nothing heard yet');
    eq(model.snapshot().headline, 'Waiting for the daemon', 'unknown headline');
    eq(model.snapshot().lastError, null, 'no error yet');

    model.apply(ok(null));
    eq(model.level, 'ok', 'first answer: green');
    eq(model.snapshot().paused, false, 'not paused');

    model.apply(ok(now + 1800));
    eq(model.level, 'paused', 'paused_until in the future: amber');
    check(model.snapshot().headline.startsWith('Paused until '), 'headline says until when');
    eq(model.snapshot().paused, true, 'resume is offered');

    model.apply(ok(undefined));
    eq(model.level, 'paused', 'an answer without paused_until keeps the pause state');

    now += 1801;
    eq(model.level, 'ok', 'the pause expired by itself');
    eq(model.snapshot().paused, false, 'no resume offered once expired');

    model.apply(ok(now + 60));
    eq(model.level, 'paused', 'paused again');
    model.apply(ok(null));
    eq(model.level, 'ok', 'resume: paused_until null -> green');
});

test('StatusModel: outside the tracking schedule is amber, says so, and offers no Resume', async () => {
    const now = 1_000_000;
    const model = new StatusModel({now: () => now});
    model.apply(ok(now + 3600, 'schedule'));
    eq(model.level, 'paused', 'amber like a pause');
    check(model.snapshot().headline.startsWith('Outside schedule until '), `headline: ${model.snapshot().headline}`);
    eq(model.snapshot().paused, false, 'Resume cannot start recording outside the schedule');

    model.apply(ok(now + 1800, 'manual'));
    check(model.snapshot().headline.startsWith('Paused until '), 'a pause the user asked for');
    eq(model.snapshot().paused, true, 'resume is offered');

    model.apply(ok(now + 1800));
    eq(model.snapshot().paused, true, 'an older daemon (no pause_reason): a manual pause');

    model.apply(ok(now + 3600, 'schedule'));
    model.apply(ok(null, null));
    eq(model.level, 'ok', 'inside the schedule again: green');
});

test('StatusModel: failures are red with a specific headline and the last error persists', async () => {
    let now = 1_700_000_000;
    const model = new StatusModel({now: () => now});
    model.apply(ok(null));
    const cases = [
        [fail('network', null, 'daemon unreachable (Connection refused)'), 'Daemon unreachable'],
        [fail('auth', 401, 'the daemon rejected the token (HTTP 401)'), 'Token rejected (HTTP 401)'],
        [fail('config', null, 'extension.json is missing or invalid'), 'No daemon configuration'],
        [fail('server', 503, 'the daemon answered HTTP 503'), 'Daemon error'],
        [fail('rejected', 400, 'the daemon rejected the request (HTTP 400)'), 'Request rejected'],
    ];
    for (const [result, headline] of cases) {
        model.apply(result);
        eq(model.level, 'error', `${result.kind}: red`);
        eq(model.snapshot().headline, headline, `${result.kind}: headline`);
        check(model.snapshot().lastError.includes(result.message), `${result.kind}: last error shows the message`);
    }
    model.apply(ok(null));
    eq(model.level, 'ok', 'a success clears the error state');
    check(model.snapshot().lastError?.includes('the daemon rejected the request'), 'the last error stays visible after recovery');
});

test('StatusModel: error wins over paused, and the pause is remembered', async () => {
    const now = 5_000;
    const model = new StatusModel({now: () => now});
    model.apply(ok(now + 600));
    model.apply(fail('network', null));
    eq(model.level, 'error', 'unreachable while paused is red');
    model.apply(ok(undefined));
    eq(model.level, 'paused', 'back and still paused');
});

test('StatusModel: snapshot().key changes exactly when something visible changes', async () => {
    const model = new StatusModel({now: () => 9_000});
    model.apply(ok(null));
    const k1 = model.snapshot().key;
    model.apply(ok(null));
    eq(model.snapshot().key, k1, 'repeated success: same key (no widget churn on every heartbeat)');
    model.apply(fail('network', null, 'down'));
    check(model.snapshot().key !== k1, 'failure: new key');
});

test('formatClock: today, tomorrow and later days', async () => {
    const now = GLib.DateTime.new_local(2026, 12, 3, 22, 30, 0).to_unix();
    const at = (d, h, m) => GLib.DateTime.new_local(2026, 12, d, h, m, 0).to_unix();
    eq(formatClock(at(3, 23, 5), now), '23:05', 'same day: clock only');
    eq(formatClock(at(4, 0, 0), now), 'tomorrow 00:00', 'next day');
    check(/^[A-Za-z]{3,} 09:00$/.test(formatClock(at(6, 9, 0), now)), 'later: weekday and clock');
});

// ---------------------------------------------------------------------- contract bounds

test('clipTitle keeps titles within the contract and never splits a surrogate pair', async () => {
    eq([MAX_TITLE_CHARS, MAX_WINDOWS], [512, 300], 'the contract bounds');
    eq(clipTitle('short'), 'short', 'short title unchanged');
    eq(clipTitle('x'.repeat(512)).length, 512, 'exactly at the bound unchanged');
    eq(clipTitle('x'.repeat(900)).length, 512, 'long title clipped');
    const boundary = clipTitle('a'.repeat(511) + '\u{1F600}tail');
    eq(boundary.length, 511, 'a pair straddling the bound is dropped whole');
    check(!/[\uD800-\uDBFF]$/.test(boundary), 'no lone high surrogate left');
    eq(clipTitle('a'.repeat(510) + '\u{1F600}tail').length, 512, 'a pair that fits is kept');
});

test('limitWindows caps the list at 300 and always keeps the focused window', async () => {
    const mk = n => Array.from({length: n}, (_, i) => ({id: i + 1}));
    eq(limitWindows(mk(3), {id: 2}).map(w => w.id), [1, 2, 3], 'small list unchanged');
    eq(limitWindows(mk(5), {id: 4}, 3).map(w => w.id), [1, 2, 4], 'cap with the focus kept (appended after the others)');
    eq(limitWindows(mk(5), null, 3).map(w => w.id), [1, 2, 3], 'no focus: first entries');
    const big = mk(1000);
    const capped = limitWindows(big, {id: 999});
    eq(capped.length, 300, 'default cap is the contract limit');
    check(capped.some(w => w.id === 999), 'the focused window is in the list even if it sorts last');
    eq(new Set(capped.map(w => w.id)).size, 300, 'no duplicates');
    const input = mk(2);
    check(limitWindows(input, null) !== input, 'a copy is returned');
});

// ---------------------------------------------------------------------- launcher

function fakeBin(dir, name, body) {
    GLib.mkdir_with_parents(dir, 0o700);
    const path = GLib.build_filenamev([dir, name]);
    GLib.file_set_contents(path, `#!/bin/sh\n${body}\n`);
    GLib.chmod(path, 0o755);
    return path;
}

test('pngSize reads the IHDR chunk and refuses what is not a PNG', async () => {
    const png = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 13, 0x49, 0x48, 0x44, 0x52,
        0, 0, 0x0a, 0x00, 0, 0, 0x05, 0xa0, 8, 6, 0, 0, 0]);
    eq(pngSize(png), {width: 2560, height: 1440}, 'a 2560x1440 PNG');
    eq(pngSize(png.slice(0, 20)), null, 'too short');
    eq(pngSize(new Uint8Array([0xff, 0xd8, 0xff, ...png.slice(3)])), null, 'not a PNG signature');
});

test('cropBox: the visible window inside the rendered buffer, in image pixels', async () => {
    const buffer = {x: 86, y: 86, width: 428, height: 329};
    eq(cropBox(428, 329, buffer, {x: 100, y: 100, width: 400, height: 300}), {x: 14, y: 14, width: 400, height: 300},
        'a client-side shadow margin of 14 px');
    eq(cropBox(856, 658, buffer, {x: 100, y: 100, width: 400, height: 300}), {x: 28, y: 28, width: 800, height: 600},
        'a scale-2 monitor: device pixels');
    eq(cropBox(428, 329, buffer, {x: 86, y: 86, width: 428, height: 329}), null, 'nothing to crop');
    eq(cropBox(428, 329, buffer, {x: 50, y: 100, width: 400, height: 300}), null, 'outside the image: not cropped');
    eq(cropBox(428, 329, null, {x: 1, y: 1, width: 1, height: 1}), null, 'no buffer rectangle');
});

test('scalePlan decodes so that the box is at most maxWidth wide and never enlarges', async () => {
    eq(scalePlan(2560, 1440, null, 1280), {decodeWidth: 1280, decodeHeight: 720, x: 0, y: 0, width: 1280, height: 720},
        'halved');
    eq(scalePlan(800, 600, null, 1280), {decodeWidth: 800, decodeHeight: 600, x: 0, y: 0, width: 800, height: 600},
        'smaller than the bound: unchanged');
    const p = scalePlan(2620, 1500, {x: 30, y: 30, width: 2560, height: 1440}, 1280);
    eq([p.decodeWidth, p.decodeHeight, p.x, p.y, p.width, p.height], [1310, 750, 15, 15, 1280, 720], 'cropped and halved');
    check(scalePlan(5000, 3, null, 320).height >= 1, 'never zero');
});

test('findKiply: PATH first, then ~/.local/bin, else null', async ctx => {
    // g_get_home_dir() is cached per process: the home is whatever run-unit.sh exported (a /tmp dir).
    const home = GLib.get_home_dir();
    const bin = GLib.build_filenamev([ctx.tmp, 'bin1']);
    GLib.setenv('PATH', '/usr/bin:/bin', true);
    // a distro-provided "kiply" must not exist for this test to mean anything
    if (GLib.find_program_in_path('kiply')) {
        print('  (skipped: a real kiply is on PATH)');
        return;
    }
    check(home.startsWith('/tmp/'), 'the test never touches the real home');
    eq(findKiply(), null, 'not installed anywhere');
    const local = fakeBin(GLib.build_filenamev([home, '.local', 'bin']), 'kiply', 'exit 0');
    eq(findKiply(), local, '~/.local/bin fallback');
    GLib.chmod(local, 0o644);
    eq(findKiply(), null, 'a non-executable file is ignored');
    GLib.chmod(local, 0o755);
    const onPath = fakeBin(bin, 'kiply', 'exit 0');
    GLib.setenv('PATH', `${bin}:/usr/bin:/bin`, true);
    eq(findKiply(), onPath, 'PATH wins over ~/.local/bin');
    Gio.File.new_for_path(local).delete(null);
});

test('openKiply runs `kiply open` with an explicit argv (no shell) and reaps it', async ctx => {
    const bin = GLib.build_filenamev([ctx.tmp, 'bin2']);
    const out = GLib.build_filenamev([ctx.tmp, 'argv.txt']);
    // Record argv one per line, and a value that a shell would expand if it were involved.
    fakeBin(bin, 'kiply', `for a in "$@"; do echo "$a" >> '${out}'; done\necho "$KIPLY_PROBE" >> '${out}'`);
    GLib.setenv('PATH', `${bin}:/usr/bin:/bin`, true);
    GLib.setenv('KIPLY_PROBE', '$(touch /tmp/ttx-should-not-exist); `id`', true);
    let finished;
    const logs = [];
    const started = openKiply((l, m) => logs.push(`${l}: ${m}`), err => {
        finished = err;
    });
    check(started, 'started');
    await until(() => finished !== undefined, 5000, 'the command to exit');
    eq(finished, null, 'clean exit reported as null');
    const [, contents] = GLib.file_get_contents(out);
    eq(new TextDecoder().decode(contents), 'open\n$(touch /tmp/ttx-should-not-exist); `id`\n',
        'argv is exactly [open]; the environment is passed through untouched');
    check(!GLib.file_test('/tmp/ttx-should-not-exist', GLib.FileTest.EXISTS), 'nothing was evaluated by a shell');
    eq(logs, [], 'quiet on success');
    GLib.unsetenv('KIPLY_PROBE');
});

test('openKiply reports a failing or missing command', async ctx => {
    const bin = GLib.build_filenamev([ctx.tmp, 'bin3']);
    fakeBin(bin, 'kiply', 'exit 3');
    GLib.setenv('PATH', `${bin}:/usr/bin:/bin`, true);
    let finished;
    openKiply(() => {}, err => {
        finished = err;
    });
    await until(() => finished !== undefined, 5000, 'the failing command to exit');
    check(typeof finished === 'string' && finished.includes("'kiply open' failed"), `failure reported (${finished})`);

    GLib.setenv('PATH', '/usr/bin:/bin', true);
    if (!GLib.find_program_in_path('kiply')) {
        let msg;
        const started = openKiply(() => {}, err => {
            msg = err;
        });
        check(!started && typeof msg === 'string' && msg.includes('not found'), `missing command reported (${msg})`);
    }
});

// ---------------------------------------------------------------------- runner

const tmp = GLib.getenv('KIPLY_UNIT_TMP');
if (!tmp || !tmp.startsWith('/tmp/')) {
    printerr('refusing to run: use test/run-unit.sh (KIPLY_UNIT_TMP must be a throw-away /tmp directory)');
    System.exit(2);
}

const only = System.programArgs[0] ?? '';
for (const [name, fn] of tests) {
    if (!name.includes(only))
        continue;
    const before = failures;
    try {
        await fn({tmp});
    } catch (e) {
        failures++;
        printerr(`  EXCEPTION: ${e.message}\n${e.stack}`);
    }
    print(`${failures === before ? 'ok  ' : 'FAIL'} ${name}`);
}

print(`\n${checks} checks, ${failures} failure(s)`);
System.exit(failures ? 1 : 0);
