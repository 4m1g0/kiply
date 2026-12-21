"""The Teams call end to end, in a real Chrome: extension + content script + service worker + a mock daemon.

A "Teams" is served over HTTPS from a throw-away certificate and Chrome is told that teams.cloud.microsoft is this local server
(--host-resolver-rules), so the manifest's content script runs for real on a page of that host. The page is built like the fixtures of
test_teams_content.py: it proves the glue (flag from the daemon's answer -> content script -> message to the service worker ->
`tabs[].call` in the next sample, and the end of the call), not that Teams' real markup is recognised.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_teams_e2e.py'
"""
import json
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
from test_outlook_e2e import FakeOutlook, stage_extension  # noqa: E402
from test_teams_content import call_page, named  # noqa: E402

HOST = "teams.cloud.microsoft"
URL = "https://%s/v2/" % HOST


def page(body):
    return ("<!doctype html><html><head><title>Calendar | Microsoft Teams</title></head><body>" + body + "</body></html>").encode()


@unittest.skipUnless(os.path.exists(CHROME) and shutil.which("openssl"), "needs Chrome and openssl")
class TeamsEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kiply-teams-e2e.")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.token = secrets.token_hex(32)
        self.daemon = MockDaemon(self.token).start()
        self.addCleanup(self.daemon.stop)
        self.teams = FakeOutlook(self.tmp)
        self.addCleanup(self.teams.stop)
        self.teams.body = page(call_page(named("test")))
        stage_extension(os.path.join(self.tmp, "ext"), self.daemon.url, self.token)
        self.chrome = Chrome(
            extra_args=["--host-resolver-rules=MAP %s 127.0.0.1:%d" % (HOST, self.teams.port), "--ignore-certificate-errors"],
            profile_parent=self.tmp,
        ).start()
        self.addCleanup(self.chrome.stop)
        time.sleep(1.5)
        self.extid = self.chrome.load_extension(os.path.join(self.tmp, "ext"))

    def calls(self):
        out = []
        for body in self.daemon.good_bodies():
            for w in body["windows"]:
                for t in w["tabs"]:
                    if t["url"] == URL:
                        out.append(t.get("call"))
        return out

    def wait_call(self, predicate, timeout=25):
        return self.daemon.wait_for(lambda ss: next((c for c in reversed(self.calls()) if predicate(c)), None) or None, timeout)

    def test_the_call_and_its_name_reach_the_daemon_when_it_asks_for_it(self):
        self.daemon.teams_call = True
        self.chrome.create_tab(URL, new_window=True)
        got = self.wait_call(lambda c: c is not None)
        self.assertEqual(got["name"], "test", "samples: %r" % self.calls()[-3:])
        self.assertRegex(got["key"], r"^[a-z0-9]+:1$")
        self.assertEqual(got["title"], "Calendar | Microsoft Teams", "the page title when the call started")

    def test_nothing_is_read_or_sent_while_the_daemon_does_not_ask(self):
        for value in (None, False):
            with self.subTest(teams_call=value):
                self.daemon.teams_call = value
                self.chrome.create_tab(URL, new_window=True)
                self.assertIsNone(self.wait_call(lambda c: c is not None, timeout=8), "a sample carried the call although the daemon did not ask for it")

    def test_the_end_of_the_call_is_sent(self):
        self.daemon.teams_call = True
        self.chrome.create_tab(URL, new_window=True)
        self.assertTrue(self.wait_call(lambda c: c is not None))
        target = self.chrome.wait_target(type_="page", url_prefix=URL)
        session = self.chrome.attach(target["targetId"])
        self.chrome.evaluate(session, "document.body.innerHTML = %s; 1" % json.dumps(call_page("", toolbar="")))
        # the newest sample of the tab no longer carries the call
        got = self.daemon.wait_for(lambda ss: (self.calls() and self.calls()[-1] is None) or None, 20)
        self.assertTrue(got, "the call never ended for the daemon; samples: %r" % self.calls()[-3:])


    # ---- the retry queue (titles, URLs, subjects, meeting names) never reaches a content script's world

    def content_script_world(self, session):
        """The execution context Chrome gives this extension's content script in the page (its isolated world)."""
        mark = self.chrome.total_events
        self.chrome.send("Runtime.enable", session=session)
        deadline = time.time() + 10
        while time.time() < deadline:
            for ev in self.chrome.events_since(mark):
                ctx = ev.get("params", {}).get("context", {})
                if (ev.get("method") == "Runtime.executionContextCreated" and ev.get("sessionId") == session
                        and ctx.get("auxData", {}).get("type") == "isolated" and ctx.get("origin", "").startswith("chrome-extension://%s" % self.extid)):
                    return ctx["id"]
            time.sleep(0.1)
        self.fail("no isolated world of the extension in the Teams page")

    def in_world(self, session, context, expression):
        res = self.chrome.send("Runtime.evaluate", {"expression": expression, "contextId": context, "awaitPromise": True, "returnByValue": True}, session=session)
        self.assertNotIn("exceptionDetails", res, res)
        return res["result"].get("value")

    def queued(self):
        tab = self.chrome.create_tab("chrome-extension://%s/options.html" % self.extid, background=True)
        session = self.chrome.attach(tab)
        try:
            for _ in range(40):  # the page is still about:blank for a moment
                if self.chrome.evaluate(session, "typeof chrome !== 'undefined' && !!chrome.storage && location.protocol === 'chrome-extension:'"):
                    break
                time.sleep(0.1)
            # the queue length as the service worker reports it, wherever the queue is kept, and everything in chrome.storage.local
            return self.chrome.evaluate(session, "Promise.all([chrome.storage.session.get('status'), chrome.storage.local.get(null)])"
                                                 ".then(([s, l]) => [(s.status || {}).queueLength || 0, JSON.stringify(l)])")
        finally:
            self.chrome.detach(session)
            self.chrome.close_target(tab)

    def test_a_content_script_never_receives_the_retry_queue(self):
        self.daemon.teams_call = True
        self.chrome.create_tab(URL, new_window=True)
        self.assertTrue(self.wait_call(lambda c: c is not None))
        target = self.chrome.wait_target(type_="page", url_prefix=URL)
        session = self.chrome.attach(target["targetId"])
        world = self.content_script_world(session)
        # listen there to every storage area, as a script of the page's renderer could
        self.in_world(session, world, "globalThis.__heard = []; chrome.storage.onChanged.addListener((c, area) => __heard.push([area, Object.keys(c), JSON.stringify(c)])); true")
        denied = self.in_world(session, world, "chrome.storage.session.get(null).then(() => 'read', (e) => 'denied: ' + e.message)")
        self.assertTrue(denied.startswith("denied"), "a content script can read chrome.storage.session: %s" % denied)
        # the daemon fails: the samples of a call that changes its name wait in the queue
        self.daemon.force_status = 503
        self.chrome.evaluate(session, "document.title = 'SECRET-TITLE | Microsoft Teams'; document.body.innerHTML = %s; 1" % json.dumps(call_page(named("SECRET-MEETING"))))
        deadline = time.time() + 20
        length, local = 0, ""
        while time.time() < deadline:
            length, local = self.queued()
            if length >= 1:
                break
            time.sleep(0.5)
        self.assertGreaterEqual(length, 1, "nothing was queued while the daemon failed")
        self.assertNotIn("SECRET-MEETING", local, "the queue is in chrome.storage.local")
        time.sleep(1)
        heard = self.in_world(session, world, "__heard")
        self.assertEqual([h for h in heard if h[0] != "local" or "queue" in h[1] or "SECRET" in h[2]], [], "the page's renderer received: %r" % heard)


    def test_a_page_open_before_the_extension_is_updated_keeps_reporting(self):
        """A page left open across an update of the extension (Outlook open all day, say) must keep reporting: on install
        and update the service worker puts the content scripts into the pages already open."""
        self.daemon.teams_call = True
        self.chrome.create_tab(URL, new_window=True)
        self.assertTrue(self.wait_call(lambda c: c is not None and c["name"] == "test"))
        # load the same unpacked extension again: Chrome reloads it as an update (chrome.runtime.reload() would unload an
        # extension loaded over DevTools for good)
        self.assertEqual(self.chrome.load_extension(os.path.join(self.tmp, "ext")), self.extid)
        time.sleep(3)
        # the page was not reloaded: only a fresh copy of the script can report what it shows now
        target = self.chrome.wait_target(type_="page", url_prefix=URL)
        page_session = self.chrome.attach(target["targetId"])
        self.chrome.evaluate(page_session, "document.body.innerHTML = %s; 1" % json.dumps(call_page(named("after the update"))))
        got = self.wait_call(lambda c: c is not None and c["name"] == "after the update", timeout=30)
        self.assertTrue(got, "the open page stopped reporting after the update; samples: %r" % self.calls()[-3:])


if __name__ == "__main__":
    unittest.main()
