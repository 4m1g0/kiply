// The mail message (subject and recipients) in the extension, Outlook on the web and Gmail: the pure helpers (lib/mail.js), how the
// payload builder attaches it (lib/privacy.js) and the line the options page shows. No browser needed:  node --test chrome-extension/test/
import test from 'node:test';
import assert from 'node:assert/strict';

import { cleanMail, isGmailUrl, isMailUrl, isOutlookUrl, mailFor, mailLine, pageKey, GMAIL_HOSTS, MAIL_HOSTS, OUTLOOK_HOSTS } from '../lib/mail.js';
import { TEAMS_HOSTS } from '../lib/call.js';
import { buildPayload, sanitizeTab, fitPayload } from '../lib/privacy.js';
import { signatureOf } from '../lib/queue.js';
import { readFileSync } from 'node:fs';

const S = { sendQueryStrings: false, trackIncognito: false, label: '' };
const OWA = 'https://outlook.office.com/mail/inbox/id/AAMkAD';
const entry = (o = {}) => ({ subject: 'Re: Quarterly numbers', to: ['bob@example.net'], href: pageKey(OWA), ...o });
const tab = (o = {}) => ({ id: 3, index: 0, active: true, pinned: false, audible: false, url: OWA, title: 'Mail - me@x.org - Outlook', ...o });

test('isOutlookUrl: https pages on the Outlook hosts and their subdomains only', () => {
  for (const host of OUTLOOK_HOSTS) assert.equal(isOutlookUrl(`https://${host}/mail/`), true, host);
  assert.equal(isOutlookUrl('https://attachments.outlook.office.com/x'), true);
  for (const u of ['http://outlook.office.com/mail', 'https://outlook.office.com.evil.example/', 'https://notoutlook.office.com/', 'https://example.com/outlook.office.com', 'chrome://settings', '', 'nope', null, undefined]) {
    assert.equal(isOutlookUrl(u), false, String(u));
  }
});

test('isGmailUrl / isMailUrl: Gmail is that exact https host; a mail page is Outlook or Gmail', () => {
  assert.equal(isGmailUrl('https://mail.google.com/mail/u/0/#inbox'), true);
  for (const u of ['http://mail.google.com/mail/', 'https://mail.google.com.evil.example/', 'https://google.com/mail/', 'https://docs.google.com/', 'https://notmail.google.com/', '', null]) {
    assert.equal(isGmailUrl(u), false, String(u));
  }
  assert.deepEqual(MAIL_HOSTS, [...OUTLOOK_HOSTS, ...GMAIL_HOSTS]);
  assert.equal(isMailUrl('https://mail.google.com/mail/u/0/'), true);
  assert.equal(isMailUrl('https://outlook.office.com/mail/'), true);
  assert.equal(isMailUrl('https://example.com/mail/'), false);
});

test('the hosts of the manifest content scripts are exactly the extension hosts', () => {
  const manifest = JSON.parse(readFileSync(new URL('../manifest.json', import.meta.url), 'utf8'));
  const outlook = manifest.content_scripts.filter((c) => c.js.includes('content/outlook.js'));
  assert.equal(outlook.length, 1);
  assert.deepEqual([...outlook[0].matches].sort(), OUTLOOK_HOSTS.map((h) => `https://${h}/*`).sort());
  const gmail = manifest.content_scripts.filter((c) => c.js.includes('content/gmail.js'));
  assert.equal(gmail.length, 1);
  assert.deepEqual([...gmail[0].matches].sort(), GMAIL_HOSTS.map((h) => `https://${h}/*`).sort());
  const teams = manifest.content_scripts.filter((c) => c.js.includes('content/teams.js'));
  assert.equal(teams.length, 1);
  assert.deepEqual([...teams[0].matches].sort(), TEAMS_HOSTS.map((h) => `https://${h}/*`).sort());
  assert.deepEqual(manifest.content_scripts.map((c) => c.js).sort(), [['content/gmail.js'], ['content/outlook.js'], ['content/teams.js']], 'no other page is read');
  for (const c of manifest.content_scripts) assert.equal(c.all_frames, false);
  assert.deepEqual([...manifest.permissions].sort(), ['alarms', 'scripting', 'storage', 'tabs'], 'scripting: to put the content scripts into pages that were open before an update');
  const sites = manifest.content_scripts.flatMap((c) => c.matches);
  assert.deepEqual([...manifest.host_permissions].sort(), ['http://127.0.0.1/*', 'http://localhost/*', ...sites].sort(), 'the same sites as the content scripts, nothing more');
});

test('pageKey drops query and fragment, except the fragment of Gmail that names the open conversation', () => {
  assert.equal(pageKey('https://outlook.office.com/mail/inbox/id/A?x=1#frag'), 'https://outlook.office.com/mail/inbox/id/A');
  assert.equal(pageKey('https://mail.google.com/mail/u/0/?ui=2#inbox/FMfcgzQXJ'), 'https://mail.google.com/mail/u/0/#inbox/FMfcgzQXJ');
  assert.notEqual(pageKey('https://mail.google.com/mail/u/0/#inbox/FMfcgzQXJ'), pageKey('https://mail.google.com/mail/u/0/#inbox'));
  assert.equal(pageKey('not a url'), null);
});

test('mailFor on Gmail: attached to the conversation it was read in, never once the tab shows another view', () => {
  const GM = 'https://mail.google.com/mail/u/0/#inbox/FMfcgzQXJ';
  const gtab = (o = {}) => tab({ url: GM, title: 'Re: APEX-17 review - robin.lee@example.net - Gmail', ...o });
  const sent = 'https://mail.google.com/mail/u/0/'; // what sanitizeTab keeps: no fragment
  const report = { subject: null, to: ['jane.doe@example.net'], href: pageKey(GM) };
  assert.deepEqual(mailFor(gtab(), sent, report), { subject: null, to: ['jane.doe@example.net'] });
  assert.equal(mailFor(gtab({ url: 'https://mail.google.com/mail/u/0/#inbox' }), sent, report), null, 'back in the inbox');
  assert.equal(mailFor(gtab({ url: 'https://mail.google.com/mail/u/0/#inbox/OTHER' }), sent, report), null, 'another conversation');
  assert.ok(!('mail' in sanitizeTab(gtab({ active: false }), false, S, report)));
  assert.equal(sanitizeTab(gtab(), false, S, report).url, sent, 'the fragment never reaches the payload');
});

test('cleanMail: one-line subject, recipients as bare addresses (lower-cased) or display names, deduplicated and bounded', () => {
  assert.deepEqual(cleanMail({ subject: '  Re:  hello\n\tworld ‮', to: ['Bob@Example.net', 'bob@example.net'] }), { subject: 'Re: hello world', to: ['bob@example.net'] });
  assert.deepEqual(cleanMail({ subject: 'x'.repeat(1000), to: [] }).subject.length, 300);
  // an "@" that is not a bare address is dropped (a name with an address in brackets, a half address), a plain name stays
  assert.deepEqual(cleanMail({ subject: 'S', to: ['Bob <bob@example.net>', 'Ana  Pérez', '', 5, null, 'a@b', 'c@d.org'] }), { subject: 'S', to: ['Ana Pérez', 'c@d.org'] });
  assert.deepEqual(cleanMail({ subject: 'S', to: ['Ana Pérez', 'ana pérez', 'ANA@X.ORG', 'ana@x.org'] }).to, ['Ana Pérez', 'ana@x.org'], 'listed once, names without regard to case');
  assert.deepEqual(cleanMail({ subject: 'S', to: ['x'.repeat(81), 'a"b', 'a;b', 'a<b', 'Doe, John', 'Zoë\u202e Ñ\n'] }).to, ['Doe, John', 'Zoë Ñ'], 'a name is one short line without brackets, quotes or semicolons');
  const many = Array.from({ length: 30 }, (_, i) => `u${i}@x.org`);
  assert.equal(cleanMail({ subject: 'S', to: many }).to.length, 5);
  assert.deepEqual(cleanMail({ subject: '', to: ['a@b.co'] }), { subject: null, to: ['a@b.co'] });
  for (const junk of [null, undefined, 'text', 5, [], {}, { subject: 5, to: 'a@b.co' }, { subject: '   ', to: [] }, { to: [1, {}] }]) assert.equal(cleanMail(junk), null, JSON.stringify(junk));
});

test('mailFor: only the active tab, only on an Outlook page, only while the tab shows the page it was read on', () => {
  assert.deepEqual(mailFor(tab(), OWA, entry()), { subject: 'Re: Quarterly numbers', to: ['bob@example.net'] });
  assert.equal(mailFor(tab({ active: false }), OWA, entry()), null, 'a background tab never carries one');
  assert.equal(mailFor(tab(), OWA, null), null);
  assert.equal(mailFor(tab(), null, entry()), null, 'a tab with no sendable url');
  assert.equal(mailFor(tab({ url: 'https://example.com/a' }), 'https://example.com/a', entry({ href: 'https://example.com/a' })), null, 'not an Outlook page');
  assert.equal(mailFor(tab({ url: 'https://outlook.office.com/mail/inbox/id/OTHER' }), OWA, entry()), null, 'navigated to another message: the old subject is not attached');
  assert.deepEqual(mailFor(tab({ url: `${OWA}?exp=1#x` }), OWA, entry()), { subject: 'Re: Quarterly numbers', to: ['bob@example.net'] }, 'query and fragment do not change the page');
});

test('sanitizeTab attaches the message to an active Outlook tab only', () => {
  assert.deepEqual(sanitizeTab(tab(), false, S, entry()).mail, { subject: 'Re: Quarterly numbers', to: ['bob@example.net'] });
  assert.ok(!('mail' in sanitizeTab(tab(), false, S, null)), 'no entry: the tab has no mail field at all');
  assert.ok(!('mail' in sanitizeTab(tab({ active: false }), false, S, entry())));
  const plain = sanitizeTab(tab({ url: 'https://example.com/a' }), false, S, entry({ href: 'https://example.com/a' }));
  assert.ok(!('mail' in plain));
});

test('a private window never carries the message, even with the incognito option on', () => {
  const t = sanitizeTab(tab(), true, S, entry());
  assert.equal(t.url, null);
  assert.ok(!('mail' in t));
  assert.ok(!('mail' in sanitizeTab(tab({ incognito: true }), false, S, entry())));
});

test('buildPayload: the message map is keyed by tab id and optional', () => {
  const windows = [{ id: 1, type: 'app', focused: true, incognito: false, state: 'normal', tabs: [tab({ id: 3 }), tab({ id: 4, active: false, url: OWA })] }];
  const base = { windows, settings: S, instance: 'i', ts: 1, reason: 'mail', lastFocusedId: 1 };
  const withMail = buildPayload({ ...base, mail: { 3: entry(), 4: entry({ subject: 'Other' }) } });
  assert.deepEqual(withMail.windows[0].tabs.map((t) => t.mail?.subject ?? null), ['Re: Quarterly numbers', null]);
  const without = buildPayload(base);
  assert.ok(without.windows[0].tabs.every((t) => !('mail' in t)));
  assert.notEqual(signatureOf(withMail), signatureOf(without), 'a new subject is a change worth sending');
  assert.notEqual(signatureOf(withMail), signatureOf(buildPayload({ ...base, mail: { 3: entry({ subject: 'Another' }) } })));
});

test('fitPayload keeps the message of the active tab when it has to shrink', () => {
  const windows = [{ id: 1, type: 'app', focused: true, incognito: false, state: 'normal', tabs: [tab({ id: 3 }), ...Array.from({ length: 5 }, (_, i) => tab({ id: 10 + i, active: false, url: `https://example.com/${i}`, title: 'x'.repeat(200) }))] }];
  const payload = buildPayload({ windows, settings: S, instance: 'i', ts: 1, reason: 'x', lastFocusedId: 1, mail: { 3: entry() } });
  const fitted = fitPayload(payload, 600);
  assert.equal(fitted.windows[0].tabs[0].mail.subject, 'Re: Quarterly numbers');
});

test('mailLine says what is going on without any message text', () => {
  const now = 1000;
  assert.match(mailLine(false, null, now), /^Off/);
  assert.match(mailLine(false, { ts: 990, subject: true, recipients: 1 }, now), /^Off/, 'off wins over an old read');
  assert.match(mailLine(true, null, now), /Outlook or Gmail.*select a message/);
  assert.match(mailLine(true, { ts: 990, subject: false, recipients: 0 }, now), /no subject or recipients found/);
  assert.equal(mailLine(true, { ts: 990, site: 'outlook', subject: true, recipients: 2, subjectHow: 'heading+list', toHow: 'to-line' }, now), 'On. Last read in Outlook 10 s ago: subject found (heading+list), 2 recipients (to-line).');
  assert.equal(mailLine(true, { ts: 700, subject: true, recipients: 0 }, now), 'On. Last read 5 min ago: subject found, no recipients.');
  assert.equal(mailLine(true, { ts: 990, site: 'gmail', subject: false, recipients: 1, toHow: 'gmail-hb' }, now), 'On. Last read in Gmail 10 s ago: subject from the page title, 1 recipient (gmail-hb).');
});
