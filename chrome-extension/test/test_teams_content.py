"""content/teams.js against real DOM (headless Chrome): what it reads from a Teams page, and above all what it never reads.

Teams' markup is not documented. The call fixture copies the shape of a real new-Teams page in a call (teams.cloud.microsoft, December
2026, Spanish interface): the call toolbar with its hang-up button, and the meeting chat's system messages, each in a
`[data-tid="control-message-renderer"]` whose `[data-message-content]` holds a person chip (`[data-person-mri]`) and plain text; the
message that names the meeting has a plain highlighted span after the chip. People and texts are replaced. The tests pin what the
script reads (the call state, the one meeting name) and what it never reads (chat messages, roster, people); they do not prove the
strategies match the live site, which changes without notice.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_teams_content.py'
"""
import json
import os
import time
import unittest

from cdp import CHROME, Chrome

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "..", "content", "teams.js"), encoding="utf-8") as _f:
    SCRIPT = _f.read()

PERSON = "Alex Example"


def chip(name=PERSON):
    """A person as the meeting chat shows them in a system message: a hover target with the person's id around the name."""
    return (
        '<div class="hoverTarget" data-person-mri="8:orgid:00000000-0000-4000-8000-000000000000" data-mention-type="person" tabindex="-1" '
        f'role="button" aria-haspopup="dialog" aria-label="{name}"><span dir="auto" role="button" class="fui-StyledText">{name}</span></div>'
    )


def system_message(inner, mid=1):
    """One system message of the meeting chat, as the page builds it (the heading repeats the text for screen readers)."""
    return (
        '<div data-tid="chat-pane-item" class="fui-ChatControlMessageItem">'
        f'<div dir="auto" role="heading" id="control-message-{mid}" aria-level="6"></div>'
        f'<div tabindex="0" role="group" aria-labelledby="control-message-{mid}" data-tid="control-message-renderer" id="message-body-{mid}">'
        f'<div id="content-control-message-{mid}" data-message-content="">{inner}</div></div></div>'
    )


def named(name, sentence="{who} nombró la reunión {name}.", mid=1):
    """The system message that names the meeting: person chip, text, one plain highlighted span."""
    before, after = sentence.format(who="\x00", name="\x01").split("\x01")
    _, middle = before.split("\x00")
    return system_message(f'<div>{chip()}{middle}<span dir="auto" class="fui-StyledText">{name}</span>{after}</div>', mid)


JOINED = system_message(f"<div>{chip()} se ha unido a la conversación.</div>", 2)
CHAT_ON = system_message('<span dir="auto" class="fui-StyledText">El chat se ha activado para esta reunión.</span>', 3)
STARTED = system_message('<div><span>22:49</span><span> </span><span>Reunión iniciada:</span></div>', 4)

TOOLBAR = (
    '<div data-tid="ubar-toolbar-wrapper"><div data-tid="ubar-indicators" role="toolbar" aria-label="Indicadores de llamada">'
    '<div tabindex="0" role="time" id="call-duration-custom"><div><span dir="auto" data-tid="call-duration">01:15</span></div></div>'
    '<button type="button" id="microphone-button" aria-label="Micrófono"></button>'
    '<button type="button" data-tid="hangup-main-btn" id="hangup-button" aria-label="Salir"></button></div></div>'
)


def call_page(chat="", toolbar=TOOLBAR, extra=""):
    """The Teams window in a call: the calendar the user was in, the call screen with its toolbar and the meeting chat panel."""
    return (
        '<div role="main"><iframe title="Calendar"></iframe></div>'
        '<div data-cid="call-screen-wrapper"><div role="main" aria-label="Vista de contenido compartido" data-tid="modern-stage-wrapper"></div>'
        f"{toolbar}</div>"
        '<div data-tid="message-pane-layout"><h3 data-tid="right-side-panel-header-title">Chat de la reunión</h3>'
        f'<div data-tid="message-pane-list-viewport">{chat}</div></div>{extra}'
    )


@unittest.skipUnless(os.path.exists(CHROME), "Chrome is not installed")
class TeamsContentScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chrome = Chrome(headless=True).start()
        cls.addClassCleanup(cls.chrome.stop)
        target = cls.chrome.wait_target(type_="page")
        cls.session = cls.chrome.attach(target["targetId"])
        cls.chrome.evaluate(cls.session, "(0, eval)(%s); typeof globalThis.__kiplyTeams.readCall" % json.dumps(SCRIPT))

    def read(self, html):
        expr = "document.body.innerHTML = %s; JSON.stringify(globalThis.__kiplyTeams.readCall(document))" % json.dumps(html)
        return json.loads(self.chrome.evaluate(self.session, expr))

    # ---- in a call
    def test_a_call_with_the_meeting_chat_open_gives_the_name_the_chat_announces(self):
        out = self.read(call_page(JOINED + CHAT_ON + named("test", mid=5) + STARTED))
        self.assertEqual(out, {"name": "test"})

    def test_the_name_is_found_whatever_the_language_of_the_sentence(self):
        for sentence in ("{who} named the meeting {name}.", "{who} hat die Besprechung {name} benannt.", "{who} a nommé la réunion {name}.",
                         "{who} ha nominato la riunione {name}.", "{who}が会議の名前を {name} にしました。"):
            with self.subTest(sentence=sentence):
                self.assertEqual(self.read(call_page(named("Weekly sync", sentence))), {"name": "Weekly sync"})

    def test_a_call_whose_chat_is_closed_is_a_call_without_a_name(self):
        self.assertEqual(self.read(call_page("")), {"name": None})

    def test_the_other_system_messages_name_nothing(self):
        self.assertEqual(self.read(call_page(JOINED + CHAT_ON + STARTED)), {"name": None})

    def test_a_renamed_meeting_gives_the_newest_name(self):
        out = self.read(call_page(named("first", mid=5) + JOINED + named("second", mid=6)))
        self.assertEqual(out, {"name": "second"})

    def test_a_chat_message_somebody_wrote_is_never_a_name(self):
        """Somebody's message has the same inner shape (a mention chip, text, a highlighted span) but is no system message."""
        message = (
            '<div data-tid="chat-pane-item"><div data-tid="chat-pane-message" id="message-body-9"><div id="content-9" data-message-content="">'
            f'<div>{chip("Mallory Writer")} please look at <span class="fui-StyledText">SECRET-CHAT-TEXT</span>.</div></div></div></div>'
        )
        out = self.read(call_page(message + named("test", mid=5)))
        self.assertEqual(out, {"name": "test"})
        self.assertNotIn("SECRET", json.dumps(self.read(call_page(message))))

    def test_nothing_but_the_name_is_reported_whatever_else_the_page_shows(self):
        roster = '<ul data-tid="roster-list"><li aria-label="Mallory Roster">Mallory Roster</li></ul>'
        out = self.read(call_page(named("test") + roster, extra="<p>SECRET-SHARED-SCREEN-TEXT</p>"))
        self.assertEqual(out, {"name": "test"})
        for text in ("Mallory", "SECRET", PERSON, "01:15"):
            self.assertNotIn(text, json.dumps(out))

    def test_a_long_name_is_bounded_to_one_line(self):
        out = self.read(call_page(named("x" * 1000)))
        self.assertEqual(len(out["name"]), 200)

    # ---- not in a call
    def test_the_chat_of_a_meeting_that_is_over_is_not_a_call(self):
        """The same chat, no hang-up button: the call is over (or this is the chat, the calendar, the join screen)."""
        self.assertIsNone(self.read(call_page(named("test"), toolbar="")))

    def test_the_join_screen_and_the_calendar_are_not_a_call(self):
        join = '<div data-tid="prejoin-display-name-input"></div><button data-tid="prejoin-join-button">Unirse ahora</button>'
        self.assertIsNone(self.read(join))
        self.assertIsNone(self.read('<div role="main"><iframe title="Calendar"></iframe></div>'))
        self.assertIsNone(self.read(""))

    def test_a_call_duration_alone_is_not_a_call(self):
        """A call log in a chat shows durations too; only the hang-up button means "you are in a call"."""
        self.assertIsNone(self.read('<div><span data-tid="call-duration">05:12</span></div>'))

    def test_the_hang_up_button_is_found_by_either_of_its_identifiers(self):
        for button in ('<button data-tid="hangup-main-btn"></button>', '<button id="hangup-button"></button>'):
            with self.subTest(button=button):
                self.assertEqual(self.read(button), {"name": None})


@unittest.skipUnless(os.path.exists(CHROME), "Chrome is not installed")
class TeamsLiveScriptTests(unittest.TestCase):
    """The live part with a fake ``chrome``: it reports only while the service worker wants it, only changes, remembers the name for
    the rest of the call, repeats a running call and says when the call is over."""

    @classmethod
    def setUpClass(cls):
        cls.chrome = Chrome(headless=True).start()
        cls.addClassCleanup(cls.chrome.stop)

    def setUp(self):
        # a page of its own per test: the script's observer and timers live as long as the page does
        self.target = self.chrome.create_tab("about:blank")
        self.addCleanup(self.chrome.close_target, self.target)
        self.session = self.chrome.attach(self.target)

    def ev(self, expr):
        return self.chrome.evaluate(self.session, expr)

    def sent(self):
        return json.loads(self.ev("JSON.stringify(window.__sent.map((m) => [m.type, m.call, m.page]))"))

    def wait_for(self, count, seconds=6):
        end = time.time() + seconds
        while time.time() < end:
            if len(self.sent()) >= count:
                return
            time.sleep(0.1)
        self.fail("expected %d reports, got %s" % (count, self.sent()))

    def test_reports_the_changes_of_the_call_and_nothing_else(self):
        fake = (
            "window.__sent = []; window.__flag = null;"
            "globalThis.chrome = {runtime: {id: 'x', onMessage: {addListener: () => {}}, sendMessage: (m) => { window.__sent.push(m); return Promise.resolve(); }},"
            " storage: {local: {get: () => Promise.resolve({teamsCall: true}), onChanged: {addListener: (f) => { window.__flag = f; }}}}};"
        )
        self.ev("document.title = 'Chat | Ana Lopez | Microsoft Teams'; document.body.innerHTML = %s" % json.dumps(call_page(named("test"))))
        self.ev(fake + "(0, eval)(%s); 1" % json.dumps(SCRIPT))
        self.wait_for(1)
        (kind, first, origin), = self.sent()
        self.assertEqual((kind, origin), ("kiply-call", self.ev("location.origin")))
        self.assertEqual((first["name"], first["title"]), ("test", "Chat | Ana Lopez | Microsoft Teams"), "the page title when the call started")
        self.assertRegex(first["key"], r"^[a-z0-9]{1,40}:1$")
        # the chat panel is closed and the user moves to another chat: the call goes on with its name, start title and key
        self.ev("document.title = 'Chat | Somebody Else | Microsoft Teams'; document.body.innerHTML = %s" % json.dumps(call_page("")))
        time.sleep(2.5)
        self.assertEqual(len(self.sent()), 1, "the same call is not news")
        # the call ends
        self.ev("document.body.innerHTML = %s" % json.dumps(call_page("", toolbar="")))
        self.wait_for(2)
        self.assertEqual(self.sent()[1][1], None)
        # the next call starts without a name on the page: it must not inherit the last one's name, title or key
        self.ev("document.title = 'Calendar | Microsoft Teams'; document.body.innerHTML = %s" % json.dumps(call_page("")))
        self.wait_for(3)
        second = self.sent()[2][1]
        self.assertEqual((second["name"], second["title"]), (None, "Calendar | Microsoft Teams"))
        self.assertEqual(second["key"], first["key"][:-1] + "2", "the same page, the next call")

    def test_answers_the_options_page_ping_whether_or_not_it_is_switched_on(self):
        fake = (
            "window.__pong = null; window.__sent = [];"
            "globalThis.chrome = {runtime: {id: 'z', sendMessage: () => Promise.resolve(), onMessage: {addListener: (f) => { window.__ping = f; }}},"
            " storage: {local: {get: () => Promise.resolve({teamsCall: true}), onChanged: {addListener: () => {}}}}};"
        )
        self.ev("document.body.innerHTML = %s" % json.dumps(call_page("")))
        self.ev(fake + "(0, eval)(%s); 1" % json.dumps(SCRIPT))
        time.sleep(2.5)
        self.assertEqual(self.ev("(() => { let out; window.__ping({type: 'kiply-ping'}, {}, (r) => { out = r; }); return out; })()"),
                         {"ok": True, "enabled": True, "inCall": True})
        self.assertIsNone(self.ev("(() => { let out = null; window.__ping({type: 'other'}, {}, (r) => { out = r; }); return out; })()"))

    def test_an_injected_copy_does_not_double_a_live_one_and_an_orphan_stops(self):
        fake = (
            "window.__sent = [];"
            "globalThis.chrome = {runtime: {id: 'w', onMessage: {addListener: () => {}}, sendMessage: (m) => { window.__sent.push(m); return Promise.resolve(); }},"
            " storage: {local: {get: () => Promise.resolve({teamsCall: true}), onChanged: {addListener: () => {}}}}};"
        )
        self.ev("document.body.innerHTML = %s" % json.dumps(call_page(named("test"))))
        self.ev(fake + "(0, eval)(%s); (0, eval)(%s); 1" % (json.dumps(SCRIPT), json.dumps(SCRIPT)))
        self.wait_for(1)
        time.sleep(1)
        self.assertEqual(len(self.sent()), 1, "one live copy per page")
        # the extension is updated: this copy is an orphan (no runtime id) and stops instead of talking to nobody
        self.ev("chrome.runtime.id = undefined; document.body.innerHTML = %s; 1" % json.dumps(call_page("", toolbar="")))
        time.sleep(2.5)
        self.assertEqual(len(self.sent()), 1)

    def test_stays_silent_until_the_service_worker_wants_it(self):
        fake = (
            "window.__sent = [];"
            "globalThis.chrome = {runtime: {id: 'y', onMessage: {addListener: () => {}}, sendMessage: (m) => { window.__sent.push(m); return Promise.resolve(); }},"
            " storage: {local: {get: () => Promise.resolve({}), onChanged: {addListener: (f) => { window.__flag = f; }}}}};"
        )
        self.ev("document.body.innerHTML = %s" % json.dumps(call_page(named("SECRET-NAME"))))
        self.ev(fake + "(0, eval)(%s); 1" % json.dumps(SCRIPT))
        time.sleep(2.5)
        self.assertEqual(self.sent(), [], "nothing is read, let alone sent, while it is off")
        self.ev("window.__flag({teamsCall: {newValue: true}}); 1")
        self.wait_for(1)
        self.assertEqual(self.sent()[0][1]["name"], "SECRET-NAME")
        self.ev("window.__flag({teamsCall: {newValue: false}}); 1")
        before = len(self.sent())
        self.ev("document.body.innerHTML = %s" % json.dumps(call_page("", toolbar="")))
        time.sleep(2.5)
        self.assertEqual(len(self.sent()), before, "switched off: not even the end of the call is reported")


if __name__ == "__main__":
    unittest.main()
