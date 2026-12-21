"""The Outlook message end to end, in a real Chrome: extension + content script + service worker + a mock daemon.

An "Outlook" is served over HTTPS from a throw-away certificate and Chrome is told that outlook.cloud.microsoft is this
local server (--host-resolver-rules), so the manifest's content script runs for real on a page of that host. The page is
built like the fixtures of test_outlook_content.py: it proves the glue (flag from the daemon's answer -> content script ->
message to the service worker -> `tabs[].mail` in the next sample), not that Outlook's real markup is recognised.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_outlook_e2e.py'
"""
import http.server
import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import pack_extension  # noqa: E402
from cdp import CHROME, Chrome  # noqa: E402
from mock_ingest_server import MockDaemon, write_pairing  # noqa: E402
from test_outlook_content import TO_LINE, reading_pane  # noqa: E402

EXT_DIR = os.path.dirname(HERE)
HOST = "outlook.cloud.microsoft"
PATH = "/mail/inbox/id/AAMkABC"


def page(heading="Re: Quarterly numbers"):
    return (
        "<!doctype html><html><head><title>Mail - me@x.org - Outlook</title></head><body>"
        + reading_pane(heading=heading, header_extra=TO_LINE)
        + "</body></html>"
    ).encode()


class FakeOutlook:
    """HTTPS server (self-signed) that answers every path with `body`."""

    def __init__(self, tmp):
        self.body = page()
        cert, key = os.path.join(tmp, "cert.pem"), os.path.join(tmp, "key.pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=" + HOST],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                data = outer.body
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

        self.httpd = Server(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def stage_extension(dst, daemon_url, token):
    for rel in pack_extension.runtime_files(EXT_DIR):
        target = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(os.path.join(EXT_DIR, rel), target)
    write_pairing(dst, daemon_url, token)


@unittest.skipUnless(os.path.exists(CHROME) and shutil.which("openssl"), "needs Chrome and openssl")
class OutlookEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kiply-outlook-e2e.")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.token = secrets.token_hex(32)
        self.daemon = MockDaemon(self.token).start()
        self.addCleanup(self.daemon.stop)
        self.outlook = FakeOutlook(self.tmp)
        self.addCleanup(self.outlook.stop)
        stage_extension(os.path.join(self.tmp, "ext"), self.daemon.url, self.token)
        self.chrome = Chrome(
            extra_args=["--host-resolver-rules=MAP %s 127.0.0.1:%d" % (HOST, self.outlook.port), "--ignore-certificate-errors"],
            profile_parent=self.tmp,
        ).start()
        self.addCleanup(self.chrome.stop)
        time.sleep(1.5)
        self.extid = self.chrome.load_extension(os.path.join(self.tmp, "ext"))

    def url(self):
        return "https://%s%s" % (HOST, PATH)

    def open_outlook(self):
        self.chrome.create_tab(self.url(), new_window=True)

    def mail_samples(self):
        out = []
        for body in self.daemon.good_bodies():
            for w in body["windows"]:
                for t in w["tabs"]:
                    if t["url"] == self.url() and "mail" in t:
                        out.append((body["reason"], t["mail"]))
        return out

    def wait_mail(self, timeout=25):
        return self.daemon.wait_for(lambda ss: self.mail_samples() or None, timeout)

    def test_the_message_reaches_the_daemon_when_it_asks_for_it(self):
        self.daemon.mail_details = True
        self.open_outlook()
        got = self.wait_mail()
        self.assertTrue(got, "no sample carried the message; samples: %r" % [
            (b["reason"], [(t["url"], t.get("mail")) for w in b["windows"] for t in w["tabs"]]) for b in self.daemon.good_bodies()][-3:])
        self.assertEqual(self.mail_samples()[-1][1], {"subject": "Re: Quarterly numbers", "to": ["bob@example.net", "carol@example.net"]})

    def test_nothing_is_read_or_sent_while_the_daemon_does_not_ask(self):
        for value in (None, False):
            with self.subTest(mail_details=value):
                self.daemon.mail_details = value
                self.open_outlook()
                self.assertIsNone(self.wait_mail(timeout=8), "a sample carried the message although the daemon did not ask for it")

    def test_a_message_that_changes_is_sent_again(self):
        self.daemon.mail_details = True
        self.open_outlook()
        self.assertTrue(self.wait_mail())
        target = self.chrome.wait_target(type_="page", url_prefix=self.url())
        session = self.chrome.attach(target["targetId"])
        self.chrome.evaluate(session, "document.querySelector('[role=heading]').textContent = 'Second message'; "
                                       "document.querySelector('[role=option][aria-selected=true] span:nth-child(2)').textContent = 'Second message'")
        got = self.daemon.wait_for(lambda ss: [m for _r, m in self.mail_samples() if m["subject"] == "Second message"] or None, 20)
        self.assertTrue(got, "the changed subject never reached the daemon")

    def test_a_message_opened_by_a_single_page_navigation_is_attached(self):
        """Outlook opens a message with history.pushState: the tab's URL moves on while the content script's `sender.url` keeps the
        URL the page was loaded on, so the message must be tied to the path the page itself reports (found with the real Outlook)."""
        self.daemon.mail_details = True
        self.outlook.body = b'<!doctype html><html><head><title>Mail - me@x.org - Outlook</title></head><body><div role="main"><p>list</p></div></body></html>'
        self.chrome.create_tab("https://%s/mail/" % HOST, new_window=True)
        target = self.chrome.wait_target(type_="page", url_prefix="https://%s" % HOST)
        session = self.chrome.attach(target["targetId"])
        body = page().decode().split("<body>")[1].split("</body>")[0]
        time.sleep(3)  # the content script has started and read the empty page
        self.chrome.evaluate(session, "history.pushState(null, '', '/mail/inbox/id/AAMk%%2BABC%%3D%%3D'); document.body.innerHTML = %s; 1" % json.dumps(body))
        got = self.daemon.wait_for(
            lambda ss: [t["mail"] for b in self.daemon.good_bodies() for w in b["windows"] for t in w["tabs"] if "mail" in t and "%2B" in t["url"]] or None, 25)
        self.assertTrue(got, "the message never reached the daemon after a single-page navigation")
        self.assertEqual(got[-1], {"subject": "Re: Quarterly numbers", "to": ["bob@example.net", "carol@example.net"]})

    # ---- the text-free outline kept for adjusting the strategies when the page shows no message

    def stored_outline(self):
        # read through an extension page of its own: the options page has the same storage as the service worker
        tab = self.chrome.create_tab("chrome-extension://%s/options.html" % self.extid, background=True)
        session = self.chrome.attach(tab)
        try:
            for _ in range(40):  # the page is still about:blank for a moment
                if self.chrome.evaluate(session, "typeof chrome !== 'undefined' && !!chrome.storage && location.protocol === 'chrome-extension:'"):
                    break
                time.sleep(0.1)
            return self.chrome.evaluate(session, "chrome.storage.local.get('outlookOutline').then((got) => got.outlookOutline || null)")
        finally:
            self.chrome.detach(session)
            self.chrome.close_target(tab)

    def wait_outline(self, present=True, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = self.stored_outline()
            if bool(got) == present:
                return got
            time.sleep(0.5)
        return self.stored_outline()

    def test_a_page_without_a_message_leaves_an_outline_that_goes_when_a_message_shows(self):
        self.daemon.mail_details = True
        self.outlook.body = b'<!doctype html><html><body><div role="main"><div role="listbox" aria-label="Message list"></div><p>Nothing open</p></div></body></html>'
        self.open_outlook()
        got = self.wait_outline(True)
        self.assertTrue(got, "no outline was kept for a page that shows no message")
        self.assertEqual(got["outline"]["v"], 1)
        self.assertEqual(got["outline"]["page"], "https://%s/mail" % HOST, "only the first path segment: the rest can name a message")
        self.assertNotIn("Nothing open", str(got), "the outline holds no text of the page")
        target = self.chrome.wait_target(type_="page", url_prefix=self.url())
        session = self.chrome.attach(target["targetId"])
        self.chrome.evaluate(session, "document.body.innerHTML = %r" % page().decode().split("<body>")[1].split("</body>")[0])
        self.assertIsNone(self.wait_outline(False, timeout=20), "the outline stays although a message is read now")

    def test_no_outline_is_kept_while_the_daemon_does_not_ask(self):
        self.daemon.mail_details = False
        self.outlook.body = b"<!doctype html><html><body><div role=main>Nothing open</div></body></html>"
        self.open_outlook()
        self.assertIsNone(self.wait_outline(True, timeout=8))


if __name__ == "__main__":
    unittest.main()
