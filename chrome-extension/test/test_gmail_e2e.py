"""The Gmail recipients end to end, in a real Chrome: extension + content script + service worker + a mock daemon.

Like test_outlook_e2e.py: a page served over HTTPS from a throw-away certificate, Chrome told that mail.google.com is this local
server, so the manifest's content script runs for real. It proves the glue for Gmail: the recipients reach the daemon on the tab of
the conversation they were read in, the conversation's fragment never leaves the extension, and nothing is attached once the tab
shows another view (Gmail changes views through the fragment, without a navigation).

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_gmail_e2e.py'
"""
import os
import secrets
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from cdp import CHROME, Chrome  # noqa: E402
from mock_ingest_server import MockDaemon  # noqa: E402
from test_gmail_content import conversation, message  # noqa: E402
from test_outlook_e2e import FakeOutlook, stage_extension  # noqa: E402

HOST = "mail.google.com"
PAGE = "/mail/u/0/"
CONVERSATION = "#inbox/FMfcgzQXJWcqkvGn"


def page():
    return (
        "<!doctype html><html><head><title>Re: APEX-17 review - robin.lee@example.net - Gmail</title></head><body>"
        + conversation(message(to=("jane.doe@example.net", "ops@example.net")))
        + "</body></html>"
    ).encode()


@unittest.skipUnless(os.path.exists(CHROME) and shutil.which("openssl"), "needs Chrome and openssl")
class GmailEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kiply-gmail-e2e.")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.token = secrets.token_hex(32)
        self.daemon = MockDaemon(self.token).start()
        self.addCleanup(self.daemon.stop)
        self.gmail = FakeOutlook(self.tmp)  # any HTTPS page server will do
        self.gmail.body = page()
        self.addCleanup(self.gmail.stop)
        stage_extension(os.path.join(self.tmp, "ext"), self.daemon.url, self.token)
        self.chrome = Chrome(
            extra_args=["--host-resolver-rules=MAP %s 127.0.0.1:%d" % (HOST, self.gmail.port), "--ignore-certificate-errors"],
            profile_parent=self.tmp,
        ).start()
        self.addCleanup(self.chrome.stop)
        time.sleep(1.5)
        self.extid = self.chrome.load_extension(os.path.join(self.tmp, "ext"))

    def mail_tabs(self):
        return [t for b in self.daemon.good_bodies() for w in b["windows"] for t in w["tabs"]
                if (t.get("url") or "").startswith("https://%s/" % HOST)]

    def test_recipients_reach_the_daemon_on_their_conversation_only(self):
        self.daemon.mail_details = True
        self.chrome.create_tab("https://%s%s%s" % (HOST, PAGE, CONVERSATION), new_window=True)
        got = self.daemon.wait_for(lambda ss: [t for t in self.mail_tabs() if "mail" in t] or None, 25)
        self.assertTrue(got, "no sample carried the recipients; tabs: %r" % self.mail_tabs()[-3:])
        self.assertEqual(got[-1]["mail"], {"subject": None, "to": ["jane.doe@example.net", "ops@example.net"]})
        self.assertEqual(got[-1]["url"], "https://%s%s" % (HOST, PAGE), "the fragment that names the conversation is not sent")
        # back to the inbox: Gmail changes the fragment and the view, there is no navigation
        target = self.chrome.wait_target(type_="page", url_prefix="https://%s" % HOST)
        session = self.chrome.attach(target["targetId"])
        self.chrome.evaluate(session, "document.body.innerHTML = '<div role=main><p>Inbox</p></div>'; location.hash = '#inbox'; 1")
        before = len(self.mail_tabs())
        later = self.daemon.wait_for(lambda ss: [t for t in self.mail_tabs()[before:]] or None, 40)
        self.assertTrue(later, "no sample after the view changed")
        time.sleep(3)
        self.assertNotIn("mail", self.mail_tabs()[-1], "the inbox carries no recipients")

    def test_nothing_is_read_or_sent_while_the_daemon_does_not_ask(self):
        self.daemon.mail_details = False
        self.chrome.create_tab("https://%s%s%s" % (HOST, PAGE, CONVERSATION), new_window=True)
        time.sleep(8)
        self.assertTrue(self.mail_tabs(), "the Gmail tab was reported")
        self.assertFalse([t for t in self.mail_tabs() if "mail" in t])


if __name__ == "__main__":
    unittest.main()
