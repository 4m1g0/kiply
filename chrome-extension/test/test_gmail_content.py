"""content/gmail.js against real DOM (headless Chrome): what it reads from a Gmail page, and above all what it never reads.

Gmail's markup is not documented. The fixtures copy the hooks that long-lived open-source Gmail tools rely on (gmail.js, InboxSDK):
the subject heading `h2.hP` of an open conversation, the sender `span.gD` in the heading `h3.iw`, the recipients line `.hb` of each
expanded message with `span[email]` people, the body `div.ii > div.a3s`. They pin the behaviour and the privacy limits (only addresses
of the recipients line, nothing of the body, the sender or a hidden view); they do not prove the hooks match the live site.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_gmail_content.py'
"""
import json
import os
import unittest

from cdp import CHROME, Chrome

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "..", "content", "gmail.js"), encoding="utf-8") as _f:
    SCRIPT = _f.read()


def message(to=("jane.doe@example.net",), sender="robin.lee@example.net", body="<p>Hello</p>"):
    people = ", ".join(f'<span email="{a}" name="{a.split("@")[0]}" class="g2">{a.split("@")[0]}</span>' for a in to)
    return (
        '<div class="adn">'
        f'<table><tr><td class="gF"><h3 class="iw"><span email="{sender}" name="Robin Lee" class="gD">Robin Lee</span></h3></td></tr></table>'
        f'<div class="hb">to {people}</div>'
        f'<div class="ii gt"><div class="a3s">{body}</div></div>'
        "</div>"
    )


def conversation(*messages, subject="Re: APEX-17 review", style=""):
    return f'<div role="main" style="{style}"><h2 class="hP">{subject}</h2>' + "".join(messages) + "</div>"


@unittest.skipUnless(os.path.exists(CHROME), "Chrome is not installed")
class GmailContentScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chrome = Chrome(headless=True).start()
        cls.addClassCleanup(cls.chrome.stop)
        target = cls.chrome.wait_target(type_="page")
        cls.session = cls.chrome.attach(target["targetId"])
        cls.chrome.evaluate(cls.session, "(0, eval)(%s); typeof globalThis.__kiplyGmail.readMessage" % json.dumps(SCRIPT))

    def read(self, html):
        expr = "document.body.innerHTML = %s; JSON.stringify(globalThis.__kiplyGmail.readMessage(document))" % json.dumps(html)
        return json.loads(self.chrome.evaluate(self.session, expr))

    def test_the_recipients_of_the_open_message(self):
        out = self.read(conversation(message(to=("Jane.Doe@Example.net", "ops@example.net"))))
        self.assertEqual(out["mail"], {"subject": None, "to": ["jane.doe@example.net", "ops@example.net"]})
        self.assertEqual(out["how"], {"subject": None, "to": "gmail-hb"})

    def test_the_subject_is_left_to_the_page_title_and_the_sender_is_never_a_recipient(self):
        out = self.read(conversation(message()))
        text = json.dumps(out)
        self.assertNotIn("APEX-17", text)
        self.assertNotIn("robin.lee@example.net", text)

    def test_a_sender_marked_inside_the_recipients_line_is_left_out(self):
        line = '<div class="adn"><div class="hb">to <span email="jane.doe@example.net" class="g2">Jane</span> <span email="robin.lee@example.net" class="gD">Robin</span></div></div>'
        self.assertEqual(self.read(conversation(line))["mail"]["to"], ["jane.doe@example.net"])

    def test_the_last_expanded_message_of_the_conversation_is_the_one_read(self):
        out = self.read(conversation(message(to=("first@example.net",)), message(to=("latest@example.net",))))
        self.assertEqual(out["mail"]["to"], ["latest@example.net"])

    def test_nothing_from_the_body_even_when_it_copies_gmail_markup(self):
        body = '<div class="hb">to <span email="planted@example.net">x</span></div><p>write to other@example.net</p>'
        out = self.read(conversation(message(body=body)))
        self.assertEqual(out["mail"]["to"], ["jane.doe@example.net"])
        self.assertNotIn("planted", json.dumps(out))
        self.assertNotIn("other@", json.dumps(out))

    def test_no_open_conversation_reports_nothing(self):
        inbox = '<div role="main"><table role="grid"><tr><td><span email="someone@example.net">Someone</span></td><td>Weekly report</td></tr></table></div>'
        self.assertIsNone(self.read(inbox)["mail"])
        # a recipients line without the subject heading of an open conversation is not trusted
        self.assertIsNone(self.read('<div class="hb">to <span email="jane.doe@example.net">Jane</span></div>')["mail"])

    def test_a_hidden_conversation_left_in_the_page_reports_nothing(self):
        self.assertIsNone(self.read(conversation(message(), style="display:none"))["mail"])

    def test_malformed_addresses_fail_closed(self):
        line = ('<div class="adn"><div class="hb">to <span email="Jane Doe <jane.doe@example.net>">Jane</span>'
                '<span email="not-an-address">x</span><span email="">y</span><span name="Bob">Bob</span></div></div>')
        self.assertIsNone(self.read(conversation(line))["mail"], "no recipients rather than wrong ones")

    def test_a_broken_page_never_throws(self):
        out = json.loads(self.chrome.evaluate(self.session, "JSON.stringify(globalThis.__kiplyGmail.readMessage({querySelectorAll() { throw new Error('x'); }}))"))
        self.assertEqual(out, {"mail": None, "how": {"subject": None, "to": None}})


if __name__ == "__main__":
    unittest.main()
