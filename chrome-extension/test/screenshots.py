#!/usr/bin/env python3
"""Render the options page in its main states, light and dark, to PNG files (for a visual review).

Real headless Chrome with a throw-away profile, the staged extension (never the source tree) and a mock
daemon; the colour scheme is switched with CDP Emulation.setEmulatedMedia. Nothing outside the temp dir and
the output directory is written, and the Chrome process group is checked at the end.

Usage:  python3 chrome-extension/test/screenshots.py [--out /tmp/kiply-shots]
"""
import argparse
import base64
import os
import secrets
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_e2e as T  # noqa: E402
from cdp import Chrome  # noqa: E402
from mock_ingest_server import MockDaemon, MockSite  # noqa: E402


def shoot(chrome, opts, path, width=900, scheme="light"):
    chrome.send("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": scheme}]}, session=opts.session)
    chrome.send("Emulation.setDeviceMetricsOverride", {"width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False}, session=opts.session)
    time.sleep(0.4)
    height = chrome.send("Page.getLayoutMetrics", session=opts.session)["cssContentSize"]["height"]
    chrome.send("Emulation.setDeviceMetricsOverride", {"width": width, "height": int(height) + 8, "deviceScaleFactor": 1, "mobile": False}, session=opts.session)
    time.sleep(0.3)
    data = chrome.send("Page.captureScreenshot", {"format": "png"}, session=opts.session)["data"]
    with open(path, "wb") as f:
        f.write(base64.b64decode(data))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default="/tmp/kiply-shots")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    token = secrets.token_hex(32)
    d = MockDaemon(token).start()
    site = MockSite().start()
    ext_path = T.stage_extension(pairing=(d.url, token))
    c = Chrome(extra_args=["--enable-logging=stderr", "--v=0"], log_path=os.path.join(tempfile.gettempdir(), "kiply-shots-chrome.log"))
    c.start()
    written = []
    try:
        time.sleep(1.5)
        extid = c.load_extension(ext_path)
        d.wait_for(lambda ss: [x for x in ss if x["status"] == 200], timeout=15)
        opts = T.Options(c, extid).open(new_window=True)
        T.wait_status(opts, lambda st: st.get("state") == "ok")
        d.paused_until = time.time() + 1800
        tab = c.create_tab(site.url("/shots/one"))
        time.sleep(2.5)
        c.close_target(tab)
        time.sleep(1.5)
        opts.js("location.reload(); true")
        time.sleep(1.5)
        opts.session = c.attach(opts.target)

        def both(name, width=900):
            for scheme in ("light", "dark"):
                path = os.path.join(args.out, "%s-%s.png" % (name, scheme))
                shoot(c, opts, path, width=width, scheme=scheme)
                written.append(path)

        both("1-paired-ok")
        both("1-paired-ok-narrow", width=420)
        d.paused_until = None

        # no pairing file at all
        os.unlink(os.path.join(ext_path, "pairing.json"))
        t0 = time.time()
        tab = c.create_tab(site.url("/shots/two"))
        T.wait_status(opts, lambda st: st.get("state") == "unconfigured" and st.get("updatedTs", 0) > t0)
        c.close_target(tab)
        opts.js("location.reload(); true")
        time.sleep(1.5)
        opts.session = c.attach(opts.target)
        opts.set_form(url="http://example.com:8731", token="0" * 64)
        opts.click("save")
        both("2-no-pairing-bad-url")

        # manual override, daemon up: the "Test connection" success message
        opts.set_form(url=d.url, token=token, label="Work")
        opts.click("save")
        T.wait_status(opts, lambda st: st.get("state") == "ok" and st.get("source") == "manual")
        opts.click("test")
        both("3-manual-ok-test")

        # manual override, daemon down: queued state and a connection error
        port = d.port
        d.stop()
        tab = c.create_tab(site.url("/shots/three"))
        T.wait_status(opts, lambda st: st.get("state") == "queued")
        opts.click("test")
        time.sleep(0.5)
        both("4-manual-daemon-down")
        c.close_target(tab)
        d.port = port
    finally:
        try:
            c.stop()
        finally:
            d.stop()
            site.stop()
            shutil.rmtree(ext_path, ignore_errors=True)
    left = c.alive_pids()
    print("\n".join(written))
    print("Chrome processes left in our group: %s" % (left or "none"))
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
