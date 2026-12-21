"""content/outlook.js against real DOM (headless Chrome): what it reads from an Outlook page, and above all what it never reads.

Outlook's markup is not documented. The fixtures are small pages built the way the strategies assume (a heading in the
reading pane, a "To" line, a compose form with a labelled subject box, ...); the recipient chips and `real_pane()` copy the shape
of a real new-Outlook page (outlook.cloud.microsoft, December 2026) with the people and texts replaced. They pin the behaviour of
each strategy and the privacy limits (nothing from the body, nothing hidden, nothing from the message list); they do not prove the
strategies match the live site, which changes without notice. The options page shows which strategy matched.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_outlook_content.py'
"""
import json
import os
import unittest

from cdp import CHROME, Chrome

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "..", "content", "outlook.js"), encoding="utf-8") as _f:
    SCRIPT = _f.read()


def reading_pane(heading="Re: Quarterly numbers", header_extra="", body="<p>Hello</p>", listed=True, sender=True):
    """A message list with the selected message and a reading pane with its header and body."""
    selected = (
        '<div role="listbox" aria-label="Message list">'
        '<div role="option" aria-selected="false"><span>Someone</span><span>Other subject</span></div>'
        f'<div role="option" aria-selected="true"><span>Alice</span><span>{heading}</span><span>preview text</span></div>'
        "</div>"
        if listed
        else ""
    )
    return (
        '<div role="main">'
        + selected
        + '<div id="ReadingPaneContainerId">'
        f'<div class="header"><div role="heading" aria-level="2">{heading}</div>'
        + ('<div class="sender"><span title="alice@corp.example">Alice</span></div>' if sender else "")
        + f"{header_extra}</div>"
        f'<div role="document" aria-label="Message body">{body}</div>'
        "</div></div>"
    )


def chip(name):
    """A recipient as the real Outlook reading pane builds it: a persona hover target whose accessible name (aria-label) is the
    person, around a visual copy of it that is aria-hidden (presence badge with an icon, then "Name;")."""
    return (
        f'<span class="lpcWrapper lpcCommonWeb-hoverTarget lpc-hover-target-container" aria-label="{name}" role="button" aria-haspopup="dialog" tabindex="0">'
        '<span class="vis" aria-hidden="true"><div aria-label="away" role="img" class="fui-PresenceBadge"><span><i data-fui-icon="" aria-hidden="true">\ue001</i></span></div>'
        f'<span class="nm">{name};</span></span></span>'
    )


def bare_chip(name):
    """The same chip without an accessible name: only the visual copy is left to read."""
    return (
        '<span class="lpcWrapper lpcCommonWeb-hoverTarget"><span aria-hidden="true"><div role="img" class="fui-PresenceBadge"><span><i aria-hidden="true">\ue001</i></span></div>'
        f'<span class="nm">{name};</span></span></span>'
    )


def names_line(label="Para:", *names):
    return f'<div class="recips"><span class="_Entity"><label>{label}</label></span><div class="EditorClass">' + "".join(chip(n) for n in names) + "</div></div>"


TO_LINE = '<div class="recips"><span>To:</span><span title="bob@example.net">Bob</span><span title="Carol@Example.net">Carol</span></div>'


@unittest.skipUnless(os.path.exists(CHROME), "Chrome is not installed")
class OutlookContentScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chrome = Chrome(headless=True).start()
        cls.addClassCleanup(cls.chrome.stop)
        target = cls.chrome.wait_target(type_="page")
        cls.session = cls.chrome.attach(target["targetId"])
        cls.chrome.evaluate(cls.session, "(0, eval)(%s); typeof globalThis.__kiplyOutlook.readMessage" % json.dumps(SCRIPT))

    def read(self, html):
        expr = "document.body.innerHTML = %s; JSON.stringify(globalThis.__kiplyOutlook.readMessage(document))" % json.dumps(html)
        return json.loads(self.chrome.evaluate(self.session, expr))

    # ---- reading pane
    def test_subject_and_the_to_line(self):
        out = self.read(reading_pane(header_extra=TO_LINE))
        self.assertEqual(out["mail"], {"subject": "Re: Quarterly numbers", "to": ["bob@example.net", "carol@example.net"]})
        self.assertEqual(out["how"], {"subject": "heading+list", "to": "to-line"})

    def test_the_sender_is_never_a_recipient(self):
        out = self.read(reading_pane(header_extra=TO_LINE))
        self.assertNotIn("alice@corp.example", json.dumps(out))

    # ---- recipients shown by name only (the real Outlook: the address appears on hover)
    def test_recipients_shown_by_name_come_from_the_persona_chips_after_the_to_label(self):
        extra = names_line("Para:", "Bob Builder", "Carol Ann")
        out = self.read(reading_pane(header_extra=extra, sender=False))
        self.assertEqual(out["mail"], {"subject": "Re: Quarterly numbers", "to": ["Bob Builder", "Carol Ann"]})
        self.assertEqual(out["how"], {"subject": "heading+list", "to": "to-line-names"})

    def test_a_to_line_far_from_the_subject_in_a_big_header_is_still_found(self):
        """The real header has hundreds of elements (toolbar, presence badges) between the subject and the "To" line."""
        padding = "".join('<div class="tool"><span><i aria-hidden="true">x</i></span></div>' for _ in range(900))
        extra = '<div class="toolbar">' + padding + "</div>" + names_line("Para:", "Bob Builder")
        out = self.read(reading_pane(header_extra=extra, sender=False))
        self.assertEqual(out["mail"]["to"], ["Bob Builder"])

    def test_the_real_reading_pane_shape_gives_the_names_of_the_to_line_only(self):
        """The shape of a real page: the subject and the From / To / Cc / date lines are all `role=heading`, the To well has the
        recipients in its accessible name and as chips whose visible copy is aria-hidden, the sender carries an address in
        its text, a collapsed message of the conversation follows and the body quotes an older header."""
        to = (
            '<div id="MSG_a_TO" role="heading" aria-level="3"><div role="presentation" aria-readonly="true" aria-label="Para: Bob Builder, Carol Ann" class="EditorClass">'
            '<span class="_Entity _EType_LABEL_ENTITY"><label>Para:</label></span>'
            + "".join(f'<span class="_Entity _EType_RECIPIENT_ENTITY">{chip(n)}</span>' for n in ("Bob Builder", "Carol Ann"))
            + "</div></div>"
        )
        cc = (
            '<div id="MSG_a_CC" role="heading" aria-level="3"><div role="presentation" aria-label="CC: dave@corp.example, erin@corp.example" class="EditorClass">'
            '<span class="_Entity _EType_LABEL_ENTITY"><label>CC:</label></span>'
            + "".join(f'<span class="_Entity">{chip(n)}</span>' for n in ("dave@corp.example", "erin@corp.example"))
            + "</div></div>"
        )
        message = (
            '<div data-rp-focused-item="true"><span id="MSG_a_FROM" role="heading" aria-level="3"><span aria-label="De: Alice Sender">'
            '<span>Alice Sender&lt;alice@corp.example&gt;</span></span></span>'
            f'<div class="toolbar" role="toolbar">{"<button aria-label=x></button>" * 40}</div>'
            f'{to}{cc}<div id="MSG_a_DATETIME" role="heading" aria-level="3">Mié 09/12/2026 14:36</div></div>'
            '<div><span id="MSG_b_FROM" role="heading" aria-level="3"><span aria-label="De: Alice Sender"><span>Alice Sender</span></span></span></div>'
        )
        body = "<p><b>To:</b> Mallory Quoted &lt;mallory@corp.example&gt;; Trent Quoted &lt;trent@corp.example&gt;</p>"
        html = (
            '<div role="main"><div role="listbox"><div role="option" aria-selected="true"><span>Alice Sender</span><span>Re: Quarterly numbers</span><span>14:36</span></div></div>'
            '<div id="ReadingPaneContainerId"><span role="heading" aria-level="3" id="CONV_x_SUBJECT">Re: Quarterly numbers</span>'
            f'{message}<div role="document" aria-label="Cuerpo del mensaje">{body}</div></div></div>'
        )
        out = self.read(html)
        self.assertEqual(out["mail"], {"subject": "Re: Quarterly numbers", "to": ["Bob Builder", "Carol Ann"]})
        self.assertEqual(out["how"], {"subject": "heading+list", "to": "to-line-names"})
        blob = json.dumps(out)
        for text in ("alice@corp", "dave@", "erin@", "Mallory", "Trent", "", "away"):
            self.assertNotIn(text, blob)

    def test_a_chip_without_an_accessible_name_gives_its_visible_text_even_when_that_is_aria_hidden(self):
        out = self.read(reading_pane(header_extra=names_line("Para:", "Bob Builder").replace(chip("Bob Builder"), bare_chip("Bob Builder")), sender=False))
        self.assertEqual(out["mail"]["to"], ["Bob Builder"])
        blob = json.dumps(out)
        self.assertNotIn("", blob)
        self.assertNotIn(";", blob)

    def test_recipients_without_a_name_are_their_address(self):
        out = self.read(reading_pane(header_extra=names_line("To:", "bob@example.net", "Carol Ann"), sender=False))
        self.assertEqual(out["mail"]["to"], ["bob@example.net", "Carol Ann"])

    def test_the_sender_and_the_cc_line_are_not_recipients_and_neither_are_icons(self):
        sender = '<div class="from"><span><label>De:</label></span>' + chip("Alice Sender") + "</div>"
        extra = sender + names_line("To:", "Bob Builder") + names_line("Cc:", "Dave Copied")
        out = self.read(reading_pane(header_extra=extra, sender=False))
        self.assertEqual(out["mail"]["to"], ["Bob Builder"])
        blob = json.dumps(out)
        for text in ("Alice Sender", "Dave Copied", "\ue001"):
            self.assertNotIn(text, blob)

    def test_names_need_the_to_label_and_the_persona_chips(self):
        # chips without a "To" label, a label without chips, plain names in a "To" line that are no chips: nothing is reported
        self.assertEqual(self.read(reading_pane(header_extra=chip("Bob Builder"), sender=False))["mail"]["to"], [])
        self.assertEqual(self.read(reading_pane(header_extra=names_line("Para:"), sender=False))["mail"]["to"], [])
        plain = '<div class="recips"><span>To:</span><span>Bob Builder</span></div>'
        self.assertEqual(self.read(reading_pane(header_extra=plain, sender=False))["mail"]["to"], [])

    def test_names_are_not_taken_from_the_body_or_from_the_message_list(self):
        body = "<p>" + names_line("To:", "Mallory Body") + "</p>"
        out = self.read(reading_pane(body=body, sender=False))
        self.assertEqual(out["mail"]["to"], [])
        self.assertNotIn("Mallory", json.dumps(out))

    def test_the_names_of_the_nearest_message_win_in_a_conversation(self):
        first = f'<div class="msg"><div role="heading" aria-level="3">Re: Quarterly numbers</div>{names_line("To:", "Bob Builder")}</div>'
        later = f'<div class="msg"><div role="heading" aria-level="3">Earlier</div>{names_line("To:", "Zed Earlier")}</div>'
        out = self.read('<div role="main"><div role="listbox"><div role="option" aria-selected="true"><span>x</span><span>Re: Quarterly numbers</span></div></div>' + first + later + "</div>")
        self.assertEqual(out["mail"]["to"], ["Bob Builder"])

    def test_without_a_to_line_the_first_address_of_the_header_is_taken_as_the_sender(self):
        extra = '<div class="r"><span title="bob@example.net">Bob</span></div>'
        out = self.read(reading_pane(header_extra=extra))
        self.assertEqual(out["mail"]["to"], ["bob@example.net"])
        self.assertEqual(out["how"]["to"], "header-minus-sender")

    def test_a_single_address_cannot_be_told_from_the_sender_so_no_recipient_is_reported(self):
        out = self.read(reading_pane())
        self.assertEqual(out["mail"], {"subject": "Re: Quarterly numbers", "to": []})
        self.assertIsNone(out["how"]["to"])

    def test_without_the_message_list_the_heading_is_still_the_subject_but_unconfirmed(self):
        out = self.read(reading_pane(listed=False, header_extra=TO_LINE))
        self.assertEqual(out["mail"]["subject"], "Re: Quarterly numbers")
        self.assertEqual(out["how"]["subject"], "heading")

    def test_folder_and_app_headings_are_not_subjects(self):
        html = '<div role="main"><div role="heading">Inbox</div><div role="heading">Mail</div></div>'
        self.assertIsNone(self.read(html)["mail"])
        html = '<div role="main"><h2>Favorites</h2><div role="heading">Real subject</div></div>'
        self.assertEqual(self.read(html)["mail"]["subject"], "Real subject")

    def test_the_selected_list_item_picks_the_subject_among_several_headings(self):
        html = (
            '<div role="main"><div role="option" aria-selected="true"><span>Quarterly numbers</span></div>'
            '<div role="heading">Some pane title</div><div role="heading">Quarterly numbers</div></div>'
        )
        out = self.read(html)
        self.assertEqual((out["mail"]["subject"], out["how"]["subject"]), ("Quarterly numbers", "heading+list"))

    # ---- no role="heading" anywhere: the subject is found by matching the selected list line
    def plain_pane(self, subject="Quarterly numbers", sender="Alice", body="<p>Hello</p>", subject_style="font-size:22px", extra_header=""):
        return (
            '<div role="main"><div role="listbox"><div role="option" aria-selected="true">'
            f"<span>{sender}</span><span>{subject}</span><span>preview of the text</span><span>10:12</span></div>"
            '<div role="option" aria-selected="false"><span>Bob</span><span>Other</span></div></div>'
            f'<div class="pane"><div class="hdr"><span style="{subject_style}">{subject}</span>'
            f'<span style="font-size:14px">{sender}</span>{extra_header}</div>'
            f'<div role="document">{body}</div></div></div>'
        )

    def test_the_subject_is_found_by_matching_the_selected_list_line(self):
        out = self.read(self.plain_pane())
        self.assertEqual(out["mail"]["subject"], "Quarterly numbers")
        self.assertEqual(out["how"]["subject"], "list-match")

    def test_the_sender_is_not_taken_for_the_subject_because_its_type_is_smaller(self):
        out = self.read(self.plain_pane())
        self.assertNotEqual(out["mail"]["subject"], "Alice")

    def test_a_subject_equal_to_the_body_text_or_hidden_is_not_matched(self):
        out = self.read(self.plain_pane(subject_style="display:none", body="<p>Quarterly numbers</p>"))
        self.assertIsNone(out["mail"])

    def test_without_a_selected_line_and_without_headings_nothing_is_found(self):
        html = '<div role="main"><div class="hdr"><span style="font-size:22px">Quarterly numbers</span></div></div>'
        self.assertIsNone(self.read(html)["mail"])

    def test_list_match_gives_the_recipients_of_its_header_too(self):
        extra = '<div class="recips"><span>To:</span><span title="bob@example.net">Bob</span></div>'
        out = self.read(self.plain_pane(extra_header=extra))
        self.assertEqual(out["mail"], {"subject": "Quarterly numbers", "to": ["bob@example.net"]})
        self.assertEqual(out["how"], {"subject": "list-match", "to": "to-line"})

    def test_a_calendar_page_reports_nothing(self):
        out = self.read('<div role="main"><div role="heading">Calendar</div><div>Mon Tue Wed</div></div>')
        self.assertEqual(out, {"mail": None, "how": {"subject": None, "to": None}})

    # ---- what is never read
    def test_nothing_inside_the_message_body_is_read(self):
        body = '<h1>Big sale</h1><p>write to boss@secret.example</p><a href="mailto:ceo@secret.example">ceo</a><span title="cfo@secret.example">cfo</span>'
        out = self.read(reading_pane(header_extra=TO_LINE, body=body))
        blob = json.dumps(out)
        self.assertNotIn("secret.example", blob)
        self.assertNotIn("Big sale", blob)
        self.assertEqual(out["mail"]["subject"], "Re: Quarterly numbers")

    def test_the_body_is_not_scanned_even_when_the_header_names_nobody(self):
        # no address in the header: the search for one climbs to the pane, which also holds the body
        body = '<a href="mailto:ceo@secret.example">ceo</a><span title="cfo@secret.example">cfo</span><span data-email="coo@secret.example">coo</span>'
        out = self.read(reading_pane(sender=False, body=body))
        self.assertNotIn("secret.example", json.dumps(out))
        self.assertEqual(out["mail"], {"subject": "Re: Quarterly numbers", "to": []})
        # ... and the same body is not a recipients line either
        out = self.read(reading_pane(sender=False, body="<div><span>To:</span><span title=\"boss@secret.example\">Boss</span></div>"))
        self.assertNotIn("secret.example", json.dumps(out))

    def test_a_body_heading_is_not_the_subject_even_when_it_is_the_only_heading(self):
        html = '<div role="main"><div role="document"><h1>Newsletter title</h1></div></div>'
        self.assertIsNone(self.read(html)["mail"])
        html = '<div role="main"><div id="UniqueMessageBody_1"><h2>Newsletter title</h2></div></div>'
        self.assertIsNone(self.read(html)["mail"])

    def test_text_addresses_outside_a_recipients_line_are_ignored(self):
        extra = '<div class="note">Contact: someone@elsewhere.example</div><div class="r"><span title="bob@example.net">Bob</span></div>'
        out = self.read(reading_pane(header_extra=extra))
        self.assertNotIn("elsewhere.example", json.dumps(out))

    def test_a_heading_that_is_only_for_screen_readers_is_not_a_subject(self):
        """The real Outlook has a visually hidden level-2 heading on every mail page: it is no message's subject."""
        sr_only = '<span role="heading" aria-level="2" style="position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0,0,0,0)">Reading pane</span>'
        self.assertIsNone(self.read('<div role="main">' + sr_only + "</div>")["mail"])
        out = self.read('<div role="main">' + sr_only + '<div role="heading" aria-level="2">Real subject</div></div>')
        self.assertEqual(out["mail"]["subject"], "Real subject")

    def test_hidden_headings_are_ignored(self):
        html = '<div role="main"><div role="heading" style="display:none">Hidden subject</div></div>'
        self.assertIsNone(self.read(html)["mail"])

    def test_the_message_list_alone_is_not_enough(self):
        html = '<div role="main"><div role="option" aria-selected="true"><span>Alice</span><span>A subject</span></div></div>'
        self.assertIsNone(self.read(html)["mail"])

    # ---- compose
    def compose(self, subject_label="Add a subject", to_label="To", subject="Plan B", chips=None, body=""):
        chips = chips if chips is not None else ['<span title="bob@example.net">Bob</span>', '<span title="dave@example.net">Dave</span>']
        return (
            '<form class="compose">'
            f'<div aria-label="{to_label}" role="group">{"".join(chips)}<input type="text" aria-label="Add recipients"></div>'
            f'<input type="text" aria-label="{subject_label}" value="{subject}">'
            f'<div role="textbox" aria-label="Message body">{body}</div></form>'
        )

    def test_compose_in_english(self):
        out = self.read(self.compose())
        self.assertEqual(out["mail"], {"subject": "Plan B", "to": ["bob@example.net", "dave@example.net"]})
        self.assertEqual(out["how"], {"subject": "compose-box", "to": "compose-well"})

    def test_compose_in_other_languages(self):
        for subject_label, to_label in (("Agregar un asunto", "Para"), ("Betreff hinzufügen", "An"), ("Ajouter un objet", "À"), ("Aggiungi un oggetto", "A")):
            with self.subTest(subject_label):
                out = self.read(self.compose(subject_label, to_label))
                self.assertEqual(out["mail"]["subject"], "Plan B")
                if to_label != "A":  # a lone "A" (Italian) is too ambiguous to be treated as a label
                    self.assertEqual(out["mail"]["to"], ["bob@example.net", "dave@example.net"])

    def test_compose_text_chips_count_in_the_well(self):
        out = self.read(self.compose(chips=["<span>erin@example.net;</span>", "<span>frank@example.net</span>"]))
        self.assertEqual(out["mail"]["to"], ["erin@example.net", "frank@example.net"])

    def test_compose_with_no_subject_yet_reports_the_recipients(self):
        out = self.read(self.compose(subject=""))
        self.assertEqual(out["mail"], {"subject": None, "to": ["bob@example.net", "dave@example.net"]})

    def test_an_empty_compose_form_reports_nothing(self):
        out = self.read(self.compose(subject="", chips=[]))
        self.assertIsNone(out["mail"])

    def test_the_compose_body_is_never_read(self):
        out = self.read(self.compose(body="<p>secret plan for boss@secret.example</p>"))
        self.assertNotIn("secret", json.dumps(out))

    def test_compose_wins_over_the_message_being_replied_to(self):
        out = self.read(self.compose(subject="Re: Quarterly numbers", chips=['<span title="alice@corp.example">Alice</span>']) + reading_pane())
        self.assertEqual(out["how"]["subject"], "compose-box")

    def test_a_search_box_is_not_a_subject_box(self):
        html = '<input type="text" aria-label="Search" value="invoice"><input type="password" aria-label="Subject" value="x">'
        self.assertIsNone(self.read(html)["mail"])

    # ---- tools/outlook_probe.js: structure only, never the text
    def probe(self, html, subject, who):
        with open(os.path.join(HERE, "..", "tools", "outlook_probe.js"), encoding="utf-8") as f:
            source = f.read()
        expr = (
            "(() => { document.title = %s; document.body.innerHTML = %s; const answers = [%s, %s]; window.prompt = () => answers.shift(); "
            "window.copy = (t) => { window.__copied = t; }; (0, eval)(%s); return window.__copied; })()"
        ) % (json.dumps("Mail - " + subject + " - me@x.org - Outlook"), json.dumps(html), json.dumps(subject), json.dumps(who), json.dumps(source))
        return self.chrome.evaluate(self.session, expr)

    def test_the_probe_reports_structure_and_masks_the_subject_and_the_recipient(self):
        subject = "Salary review for Dana Quux"
        html = reading_pane(heading=subject, header_extra='<div class="r"><span>To:</span><span title="dana.quux@secret.example">Dana Quux</span></div>', body="<p>Dana Quux, your salary is...</p>")
        out = self.probe(html, subject, "Dana Quux")
        report = json.loads(out)
        for leaked in (subject, "Dana", "Quux", "dana.quux", "secret.example", "me@x.org", "salary", "Salary"):
            self.assertNotIn(leaked, out, leaked)
        self.assertIn("<SUBJECT>", out)
        self.assertIn("<RECIPIENT>", out)
        self.assertGreaterEqual(report["counts"]["subject_matches"], 1)
        self.assertIn('role=\\"heading\\"', out, "the structure that locates the subject is there")
        self.assertEqual(report["title_shape"], "Mail - <SUBJECT> - <address> - Outlook")

    def test_the_probe_runs_when_the_user_answers_nothing(self):
        out = self.probe("<div role='main'></div>", "", "")
        self.assertEqual(json.loads(out)["counts"]["subject_matches"], 0)

    # ---- the outline kept when nothing is found: structure only, never the text

    def outline(self, html):
        expr = "document.body.innerHTML = %s; JSON.stringify(globalThis.__kiplyOutlook.outline(document))" % json.dumps(html)
        return json.loads(self.chrome.evaluate(self.session, expr))

    def test_the_outline_describes_the_structure_and_none_of_the_text(self):
        canaries = ["Quarterly numbers", "Alice", "alice@corp.example", "bob@example.net", "Bob", "preview text", "Secret body words", "Someone", "Other subject"]
        html = reading_pane(heading="Quarterly numbers", header_extra=TO_LINE, body="<p>Secret body words</p><h1>Secret body words</h1>")
        raw = self.chrome.evaluate(self.session, "document.body.innerHTML = %s; JSON.stringify(globalThis.__kiplyOutlook.outline(document))" % json.dumps(html))
        for text in canaries:
            self.assertNotIn(text, raw, text)
            self.assertNotIn(text.lower(), raw.lower(), text)
        out = json.loads(raw)
        self.assertEqual(out["v"], 1)
        self.assertEqual((out["counts"]["options"], out["counts"]["selected"], out["counts"]["listboxes"], out["counts"]["documents"]), (2, 1, 1, 1))
        # where addresses live is counted: two recipient chips and the sender, all in a title attribute
        self.assertEqual(out["counts"]["atAttrs"], {"title": 3})
        self.assertEqual(out["counts"]["atTexts"], 0)
        # the selected line: its texts are lengths, and the one repeated in the reading pane says so
        leaves = out["selectedRow"]["leaves"]
        self.assertEqual([leaf["n"] for leaf in leaves], [5, 17, 12])
        self.assertEqual([leaf["outside"] for leaf in leaves], [1, 1, 0], "the sender and the subject are repeated in the reading pane, the preview is not")
        # the heading and the "To" line are found with their place in the markup
        heading = next(h for h in out["headings"] if h["r"] == "heading")
        self.assertEqual((heading["lvl"], heading["n"], heading["list"]), ("2", 17, 0))
        self.assertEqual(len(out["toLines"]), 1)
        self.assertEqual(out["toLines"][0]["addressesBelowParent"], 2)
        # the line of recipients: what it holds as shapes and attribute NAMES, never a value
        parts = out["toLines"][0]["line"]["parts"]
        self.assertEqual([(p["t"], p["n"], p["attrs"]) for p in parts], [("span", 3, ["title"]), ("span", 5, ["title"])])
        self.assertEqual({entry["l"] for entry in out["landmarks"] if entry.get("l")}, {"Message list"})

    def test_the_outline_of_a_to_line_with_names_only_shows_where_they_are_and_never_what_they_say(self):
        html = (
            '<div role="main"><div class="line"><span class="ent label"><label>Para:</label></span>'
            '<span class="ent person"><span class="nm" data-x="Mallory Names">Mallory Names</span></span>'
            '<span class="ent person"><span class="nm">Trent Others</span></span></div></div>'
        )
        raw = json.dumps(self.outline(html))
        for text in ("Mallory", "Trent", "Names", "Others"):
            self.assertNotIn(text, raw, text)
        line = json.loads(raw)["toLines"][0]["line"]
        self.assertEqual([(p["c"], p["n"], p["attrs"]) for p in line["parts"]], [("nm", 13, ["data-x"]), ("nm", 12, [])])
        self.assertEqual(line["parts"][0]["up"], ["span.ent person", "div.line"])

    def test_the_outline_traces_the_search_for_recipient_names_with_counts_only(self):
        html = reading_pane(header_extra=names_line("Para:", "Bob Builder", "Carol Ann"), sender=False)
        expr = ("document.body.innerHTML = %s; globalThis.__kiplyOutlook.readMessage(document); "
                "JSON.stringify(globalThis.__kiplyOutlook.outline(document, document.querySelector('[role=heading]')))") % json.dumps(html)
        raw = self.chrome.evaluate(self.session, expr)
        trace = json.loads(raw)["names"]
        self.assertEqual((trace["label"], trace["found"]), (1, 2))
        self.assertTrue(any(level["chips"] == 2 and level["named"] == 2 for level in trace["levels"]), trace)
        for text in ("Bob", "Carol"):
            self.assertNotIn(text, raw)
        # no heading given: no trace
        self.assertIsNone(self.outline(html)["names"])

    def test_a_chip_whose_ancestor_above_it_is_aria_hidden_still_gives_its_name(self):
        """Only what is hidden inside the chip counts: a hidden container around the line is not the chip's business."""
        html = reading_pane(header_extra='<div aria-hidden="true">' + names_line("Para:", "Bob Builder") + "</div>", sender=False)
        self.assertEqual(self.read(html)["mail"]["to"], ["Bob Builder"])

    def test_the_outline_never_looks_in_the_body_and_hides_ids_and_labels_that_are_not_plain_words(self):
        html = (
            '<div role="main"><div id="AAQkADk2Zj-9f3" role="region" aria-label="Alice Jones, Quarterly numbers"><span>ok text</span></div>'
            '<div id="Reading-Pane" role="region" aria-label="Reading pane"></div>'
            '<div role="document" id="UniqueMessageBody_1"><a href="mailto:x@y.example">x@y.example</a><span>Secret body words</span></div></div>'
        )
        raw = json.dumps(self.outline(html))
        for text in ("AAQkADk2Zj", "Alice Jones", "Quarterly", "x@y.example", "Secret body words", "ok text"):
            self.assertNotIn(text, raw, text)
        self.assertIn('"Reading-Pane"', raw)
        self.assertIn('"Reading pane"', raw)
        self.assertIn("<%d>" % len("AAQkADk2Zj-9f3"), raw, "the id that is not a plain word is its length")
        self.assertIn("<%d>" % len("Alice Jones, Quarterly numbers"), raw, "so is a label that is not a generic interface name")

    def test_the_outline_ranks_the_large_texts_outside_the_list_and_marks_the_ones_the_selected_line_repeats(self):
        html = (
            '<div role="listbox"><div role="option" aria-selected="true"><span>Alice</span><span>Quarterly numbers</span></div></div>'
            '<div class="pane"><span class="small" style="font-size:12px">Alice</span>'
            '<span class="subj" style="font-size:22px">Quarterly numbers</span>'
            '<span class="other" style="font-size:18px">Unrelated headline</span></div>'
        )
        big = self.outline(html)["big"]
        self.assertEqual([b["c"] for b in big], ["subj", "other"], "largest first; the 12 px sender is not a candidate")
        self.assertEqual([b["inSelectedRow"] for b in big], [1, 0])
        self.assertEqual(big[0]["f"], 22)

    def test_the_outline_of_an_empty_or_odd_page_never_throws(self):
        self.assertIsNone(json.loads(self.chrome.evaluate(self.session, "JSON.stringify(globalThis.__kiplyOutlook.outline({}))")))
        self.assertIsNone(json.loads(self.chrome.evaluate(self.session, "JSON.stringify(globalThis.__kiplyOutlook.outline(null))")))
        out = self.outline("")
        self.assertEqual(out["counts"]["elements"], 0)
        self.assertIsNone(out["selectedRow"])

    def test_a_huge_page_gives_a_bounded_outline(self):
        html = "".join('<div role="listbox" class="c%d"><span style="font-size:20px">text %d</span></div>' % (i, i) for i in range(3000))
        out = self.outline(html)
        self.assertLessEqual(len(out["landmarks"]), 40)
        self.assertLessEqual(len(out["big"]), 25)
        self.assertLess(len(json.dumps(out)), 40_000)

    # ---- robustness
    def test_an_empty_or_odd_page_never_throws(self):
        for html in ("", "<div></div>", "<svg><g/></svg>", "<table><tr><td>x</td></tr></table>", '<div role="main"></div>'):
            with self.subTest(html):
                self.assertEqual(self.read(html)["mail"], None)

    def test_a_huge_page_is_bounded(self):
        html = '<div role="main">' + "<div><span>x</span></div>" * 20000 + "</div>"
        out = self.chrome.evaluate(self.session, "document.body.innerHTML = %s; const t = performance.now(); globalThis.__kiplyOutlook.readMessage(document); performance.now() - t" % json.dumps(html))
        self.assertLess(out, 500, "one read of a 20000-element page stays cheap")

    def test_the_script_alone_defines_one_global_and_starts_nothing_outside_the_extension(self):
        # loaded as a plain page script (no chrome.runtime): it only exposes the reader
        self.assertEqual(self.chrome.evaluate(self.session, "typeof globalThis.__kiplyOutlook.readMessage"), "function")


if __name__ == "__main__":
    unittest.main()
