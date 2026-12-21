// Content script for Outlook on the web: reads the SUBJECT and the RECIPIENTS (addresses, or names when the page shows only names) of the message the page shows and tells the
// service worker when they change. It never reads or sends the body, the sender, the attachments or the message list.
//
// This is a classic script (a content script cannot be an ES module). The extraction lives in one object, exposed as
// globalThis.__kiplyOutlook, so the Node unit tests can load this very file and run it against a fake document.
//
// It stays silent unless the daemon asked for the details (chrome.storage.local `mailDetails`, written by the service
// worker from the daemon's answers; absent = off). Outlook's real markup is not documented and changes without notice, so
// every strategy below is a guess that fails safe: when nothing matches, nothing is reported and Kiply records the
// section only. `how` (strategy names, no text) tells the options page which guess worked.
(function (root) {
  'use strict';

  const SUBJECT_LABEL = /\b(?:subject|asunto|objet|betreff|oggetto|assunto|onderwerp|ämne|emne|aihe|temat|předmět|tárgy|konu)\b/i;
  const TO_WORD = /^(?:to|para|à|an|aan|till|til|do|komu|kime)\s*:?$/i;
  const EMAIL = /[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/g;
  // headings that are never a subject (the folder pane, the app title)
  const NOT_A_SUBJECT = /^(?:mail|inbox|favorites|favoritos|folders|carpetas|calendar|calendario|people|contactos|outlook|bandeja de entrada|sent items|elementos enviados|drafts|borradores)$/i;
  const BODY_LABEL = /message body|cuerpo del mensaje|corps du message|nachrichtentext|corpo del messaggio|corpo da mensagem|berichttekst/i;
  const SUBJECT_MAX = 300;
  const HEADLINE_PX = 17; // a lone repeated text counts as the subject only in type at least this large
  const SCAN_MAX = 600; // elements looked at per query: a page is big, a message header is small

  const text = (node) => String((node && node.textContent) || '').replace(/\s+/g, ' ').trim();

  function visible(el) {
    if (!el) return false;
    if (typeof el.getClientRects === 'function') {
      const rects = el.getClientRects();
      if (rects.length === 0) return false;
      // text that is only for screen readers is a box of one pixel (the real Outlook has such a heading on every mail page)
      return !(rects[0].width <= 2 && rects[0].height <= 2);
    }
    return true;
  }

  /** The body of a message (read or being written): what the sender wrote is never looked at, whatever it contains. */
  function isBody(el) {
    if (!el || typeof el.getAttribute !== 'function') return false;
    return el.getAttribute('role') === 'document' || /^UniqueMessageBody/i.test(el.getAttribute('id') || '') || BODY_LABEL.test(el.getAttribute('aria-label') || '');
  }

  function insideBody(el) {
    for (let cur = el; cur; cur = cur.parentElement) if (isBody(cur)) return true;
    return false;
  }

  function* walk(rootNode, limit = SCAN_MAX) {
    let n = 0;
    const stack = [rootNode];
    while (stack.length && n < limit) {
      const node = stack.pop();
      if (isBody(node)) continue; // neither the body nor anything in it
      n += 1;
      yield node;
      const kids = node.children || [];
      for (let i = kids.length - 1; i >= 0; i -= 1) stack.push(kids[i]);
    }
  }

  /**
   * Addresses named by an element: its own attributes (title, aria-label, data-*, mailto links) and, with `text`, its leaf
   * texts. Text is read only where the markup says the element holds recipients (the compose well, a "To" line): anywhere
   * else a plain-text address could be something the sender wrote.
   */
  function emailsIn(container, { text: withText = true } = {}) {
    const found = [];
    const add = (s) => {
      for (const m of String(s || '').match(EMAIL) || []) {
        const a = m.toLowerCase();
        if (!found.includes(a)) found.push(a);
      }
    };
    for (const el of walk(container, 400)) {
      if (typeof el.getAttribute !== 'function') continue;
      add(el.getAttribute('title'));
      add(el.getAttribute('aria-label'));
      add(el.getAttribute('data-email'));
      add(el.getAttribute('data-smtp'));
      const href = el.getAttribute('href');
      if (href && /^mailto:/i.test(href)) add(href.slice(7).split('?')[0]);
      if (withText && (!el.children || el.children.length === 0)) add(el.textContent);
    }
    return found;
  }

  function closestUp(el, test, levels) {
    let cur = el;
    for (let i = 0; cur && i <= levels; i += 1, cur = cur.parentElement) if (test(cur)) return cur;
    return null;
  }

  // ---- compose: a subject box and a "To" well -------------------------------------------------------------------------

  function composeSubjectBox(doc) {
    const boxes = Array.from(doc.querySelectorAll('input, textarea')).slice(0, SCAN_MAX);
    for (const box of boxes) {
      const type = (box.getAttribute('type') || 'text').toLowerCase();
      if (type !== 'text' && type !== 'search') continue;
      const label = [box.getAttribute('aria-label'), box.getAttribute('placeholder'), box.getAttribute('title')].filter(Boolean).join(' ');
      if (label && SUBJECT_LABEL.test(label) && visible(box)) return box;
    }
    return null;
  }

  function composeRecipients(doc, box) {
    // the "To" well: the element whose accessible name is "To" (any language listed above), searched outwards from the subject box
    // so that the first one found belongs to the same compose form
    let scope = box.parentElement;
    for (let level = 0; scope && level < 12; level += 1, scope = scope.parentElement) {
      const well = Array.from(scope.querySelectorAll('[aria-label]'))
        .slice(0, SCAN_MAX)
        .find((el) => TO_WORD.test(String(el.getAttribute('aria-label')).trim()));
      if (well) return emailsIn(well);
    }
    return [];
  }

  // ---- reading pane: the subject heading and the "To" line of its header --------------------------------------------------

  function readingRegion(doc) {
    return (
      doc.querySelector('#ReadingPaneContainerId') ||
      doc.querySelector('[data-app-section="ConversationContainer"]') ||
      doc.querySelector('[role="main"]') ||
      doc.body
    );
  }

  function selectedListText(doc) {
    const sel = doc.querySelector('[role="option"][aria-selected="true"]');
    return sel ? text(sel).toLowerCase() : '';
  }

  function fontSize(el) {
    try {
      const view = el.ownerDocument && el.ownerDocument.defaultView;
      return view ? parseFloat(view.getComputedStyle(el).fontSize) || 0 : 0;
    } catch {
      return 0;
    }
  }

  /**
   * Markup-independent: the selected line of the message list shows the sender, the subject, a preview and a date as separate
   * texts; the reading pane shows the subject again, in the largest type of its header. So the element OUTSIDE the list whose text
   * equals one of the texts of the selected line, and that has the largest font, is the subject.
   */
  function subjectByListMatch(doc) {
    const selected = doc.querySelector('[role="option"][aria-selected="true"]');
    if (!selected) return null;
    const wanted = new Set();
    for (const el of walk(selected, 120)) {
      const t = text(el);
      if ((!el.children || el.children.length === 0) && t.length >= 3 && t.length <= SUBJECT_MAX) wanted.add(t.toLowerCase());
    }
    if (wanted.size === 0 || !doc.body) return null;
    const groups = new Map(); // text -> its largest visible element outside the list
    const all = doc.body.getElementsByTagName('*');
    for (let i = 0, n = Math.min(all.length, 30000); i < n; i += 1) {
      const el = all[i];
      if (el.children.length !== 0) continue;
      const key = text(el).toLowerCase();
      if (!wanted.has(key)) continue;
      if (selected.contains(el) || closestUp(el, (e) => e.getAttribute && e.getAttribute('role') === 'listbox', 40) || insideBody(el) || !visible(el)) continue;
      const size = fontSize(el);
      const had = groups.get(key);
      if (!had || size > had.size) groups.set(key, { el, size });
    }
    // The sender's name is in the header too. It is the subject only if it stands out: larger than every other text of the line
    // that is repeated in the pane, or, when it is the only one repeated, in headline type. Otherwise report nothing.
    const ranked = Array.from(groups.values()).sort((a, b) => b.size - a.size);
    if (ranked.length === 0) return null;
    const [top, next] = ranked;
    if (next ? top.size <= next.size : top.size < HEADLINE_PX) return null;
    return { el: top.el, confirmed: true, how: 'list-match' };
  }

  function readingSubject(doc) {
    const region = readingRegion(doc);
    if (!region) return null;
    const heads = Array.from(region.querySelectorAll('[role="heading"], h1, h2')).slice(0, 60);
    const usable = heads.filter((h) => {
      const t = text(h);
      return t.length > 0 && t.length <= SUBJECT_MAX && !NOT_A_SUBJECT.test(t) && visible(h) && !insideBody(h); // an <h1> of an HTML mail is not its subject
    });
    // the selected line of the message list shows the subject too: a heading it contains is the subject, not a folder name
    const listed = selectedListText(doc);
    const confirmed = listed ? usable.find((h) => listed.includes(text(h).toLowerCase())) : null;
    if (confirmed) return { el: confirmed, confirmed: true, how: 'heading+list' };
    const matched = subjectByListMatch(doc);
    if (matched) return matched;
    return usable.length ? { el: usable[0], confirmed: false, how: 'heading' } : null;
  }

  function addressRecipients(head) {
    // the line labelled "To": its parent holds the recipients
    const header = closestUp(head, (el) => emailsIn(el, { text: false }).length > 0, 8);
    if (!header) return { to: [], how: null };
    for (const el of walk(header, 300)) {
      if (el.children && el.children.length === 0 && TO_WORD.test(text(el))) {
        const line = el.parentElement;
        const inLine = line ? emailsIn(line) : [];
        if (inLine.length) return { to: inLine, how: 'to-line' };
      }
    }
    const all = emailsIn(header, { text: false });
    // first address of a header is the sender's: never a recipient. With one address only, nothing can be told apart.
    return all.length > 1 ? { to: all.slice(1), how: 'header-minus-sender' } : { to: [], how: null };
  }

  const OTHER_LINE = /^(?:cc|bcc|cco|co|copia|copy)\s*:?$/i; // the label of the next line of recipients: where the "To" ones end
  const PERSONA = /lpcWrapper/; // the hover target of a person in Outlook's persona cards: one per recipient, holding the name

  const NAME_TAIL = /[;,\s]+$/; // Outlook writes "Name;" in the chip, as in a recipient list
  const NAME_MAX = 120;

  /** Is `el` (inside `chip`) only decoration: an icon, a picture, a presence badge? */
  function isDecoration(el, chip) {
    for (let cur = el; cur; cur = cur.parentElement) {
      const tag = String(cur.tagName || '').toLowerCase();
      if (tag === 'i' || tag === 'svg' || tag === 'img' || (cur.getAttribute && cur.getAttribute('role') === 'img')) return true;
      if (cur === chip) return false;
    }
    return false;
  }

  /**
   * The name of one recipient chip. Outlook gives the chip itself the person's name as its accessible name (aria-label) and
   * hides the visual copy of it from screen readers (aria-hidden): the name is therefore read from the label first, and from the
   * chip's texts only when it has none. Being aria-hidden does not make a text invisible: only icons and presence badges are skipped.
   */
  function personaName(chip) {
    const labelled = String(chip.getAttribute('aria-label') || '').replace(NAME_TAIL, '').trim();
    if (labelled) return labelled.slice(0, NAME_MAX);
    const parts = [];
    for (const el of walk(chip, 60)) {
      if (!el.children || el.children.length === 0) {
        const t = text(el);
        if (t && !isDecoration(el, chip) && visible(el)) parts.push(t);
      }
    }
    return parts.join(' ').replace(NAME_TAIL, '').trim().slice(0, NAME_MAX);
  }

  const upChain = (el) => {
    const chain = [];
    for (let cur = el; cur; cur = cur.parentElement) chain.push(cur);
    return chain;
  };

  /** How far apart two elements are in the tree: steps up from each to their closest common ancestor. Infinity: none. */
  function treeDistance(a, b) {
    const mine = upChain(a);
    for (let steps = 0, cur = b; cur; steps += 1, cur = cur.parentElement) {
      const at = mine.indexOf(cur);
      if (at >= 0) return at + steps;
    }
    return Infinity;
  }

  /** The "To" label of the message whose subject is `head`: the one nearest to it in the tree (a conversation holds several). */
  function toLabelNear(head) {
    const body = head.ownerDocument.body;
    if (!body) return null;
    const all = body.getElementsByTagName('*');
    let best = null;
    let bestDistance = Infinity;
    for (let i = 0, n = Math.min(all.length, 30000); i < n; i += 1) {
      const el = all[i];
      if (el.children.length !== 0 || el.textContent.length > 12 || !TO_WORD.test(text(el))) continue;
      if (!visible(el) || insideBody(el) || closestUp(el, (e) => e.getAttribute && e.getAttribute('role') === 'listbox', 40)) continue;
      const d = treeDistance(head, el);
      if (d < bestDistance) {
        best = el;
        bestDistance = d;
      }
    }
    return best;
  }

  /**
   * Outlook's reading pane shows the recipients by NAME (the address only appears when the pointer rests on one): after the "To"
   * label, the persona chips up to the label of the next line (Cc). The label is the one nearest to the subject; the chips are looked for
   * in the smallest ancestor of the label that holds any after it. Names only ever come from those chips.
   */
  function nameRecipients(head, trace = null) {
    const label = toLabelNear(head);
    if (trace) trace.label = label ? 1 : 0;
    if (!label) return [];
    for (let box = label.parentElement, level = 0; box && level < 6; level += 1, box = box.parentElement) {
      let after = false;
      let chips = 0;
      let walked = 0;
      const names = [];
      for (const el of walk(box, SCAN_MAX)) {
        walked += 1;
        if (el === label) {
          after = true;
          continue;
        }
        if (!after) continue;
        if ((!el.children || el.children.length === 0) && OTHER_LINE.test(text(el))) break;
        if (PERSONA.test(String(el.getAttribute('class') || ''))) {
          chips += 1;
          const name = personaName(el);
          if (name && !names.includes(name)) names.push(name);
        }
      }
      if (trace) (trace.levels = trace.levels || []).push({ level, walked, chips, named: names.length });
      if (names.length) return names;
    }
    return [];
  }

  /**
   * Addresses on the "To" line itself are the surest; then the chips after the "To" label (names, or addresses when the person has
   * no name); the guess "every address of the header except the first" comes last because the Cc line of the real page has
   * addresses in its attributes too, and that guess would take the second Cc for a recipient.
   */
  function readingRecipients(head) {
    const byAddress = addressRecipients(head);
    if (byAddress.to.length && byAddress.how === 'to-line') return byAddress;
    const names = nameRecipients(head);
    if (names.length) return { to: names, how: 'to-line-names' };
    return byAddress.to.length ? byAddress : { to: [], how: null };
  }

  /**
   * What the page shows: `{mail: {subject, to} | null, how: {subject, to}}`. `how` names the strategies that matched (never text).
   * Compose wins over reading (a reply box is open on top of the message being read).
   */
  let lastHead = null; // the element read as the subject last time: the outline looks around it
  function readMessage(doc) {
    try {
      const box = composeSubjectBox(doc);
      if (box) {
        const subject = String(box.value || '').trim();
        const to = composeRecipients(doc, box);
        if (!subject && to.length === 0) return { mail: null, how: { subject: null, to: null } };
        return { mail: { subject: subject || null, to }, how: { subject: subject ? 'compose-box' : null, to: to.length ? 'compose-well' : null } };
      }
      const head = readingSubject(doc);
      lastHead = head ? head.el : null;
      if (!head) return { mail: null, how: { subject: null, to: null } };
      const subject = text(head.el);
      const { to, how } = readingRecipients(head.el);
      return { mail: { subject, to }, how: { subject: head.how, to: how } };
    } catch {
      return { mail: null, how: { subject: null, to: null } };
    }
  }

  // ---- the outline: what to look at when nothing is found --------------------------------------------------------------------

  const GENERIC_LABEL = /^(?:message list|reading pane|message body|to|cc|bcc|from|subject|search|navigation pane|folder pane|main|mail|calendar|people|inbox|toolbar|app bar)$/i;
  const LANDMARKS = new Set(['main', 'navigation', 'region', 'complementary', 'banner', 'listbox', 'dialog', 'group', 'toolbar', 'list', 'tree']);
  const OUTLINE_BIG_PX = 15;

  /**
   * A text-free outline of the page, to adjust the strategies above to markup nobody documented: the tags, roles, class names and
   * type sizes around the places a subject and the recipients would be, and where addresses live (counted, never copied). No text of
   * the page is in it: a text is its length, an attribute value is its length unless it is one of a few generic interface names or a
   * plain word (an id such as a message id is a length), and the body of a message is not looked at.
   */
  /**
   * The line of a "To" label: the nearest ancestor that holds other text (the recipients, which the page may show as names with no
   * address anywhere) and the shape of what it holds: tags, classes, text lengths and the NAMES of the attributes (never values).
   */
  function recipientLine(label) {
    const leaves = (box) => Array.from(walk(box, 200)).filter((n) => n !== label && (!n.children || n.children.length === 0) && text(n));
    let box = label.parentElement;
    for (let level = 0; box && level < 5 && leaves(box).length === 0; level += 1) box = box.parentElement;
    if (!box) return {};
    const names = (n) => Array.from(n.attributes || []).map((a) => a.name).filter((a) => a !== 'class' && a !== 'style').slice(0, 8);
    const cls = (n) => String(n.getAttribute('class') || '').split(/\s+/).filter(Boolean).slice(0, 4).map((c) => c.slice(0, 24)).join(' ') || undefined;
    return {
      line: {
        t: box.tagName.toLowerCase(),
        c: cls(box),
        parts: leaves(box).slice(0, 20).map((n) => ({ t: n.tagName.toLowerCase(), c: cls(n), r: (n.getAttribute('role') || '').slice(0, 20) || undefined, n: text(n).length, at: text(n).includes('@') ? 1 : 0, attrs: names(n), up: [n.parentElement, n.parentElement && n.parentElement.parentElement].filter(Boolean).map((a) => `${a.tagName.toLowerCase()}.${cls(a) || ''}`) })),
      },
    };
  }

  function outline(doc, head = null) {
    const body = doc && doc.body;
    if (!body) return null;
    const word = (v) => (typeof v === 'string' && /^[A-Za-z][A-Za-z_-]{1,39}$/.test(v) ? v : v ? `<${v.length}>` : undefined);
    const classes = (el) => String(el.getAttribute('class') || '').split(/\s+/).filter(Boolean).slice(0, 4).map((c) => c.slice(0, 24)).join(' ') || undefined;
    const labelOf = (el) => {
      const v = el.getAttribute('aria-label');
      return v ? (GENERIC_LABEL.test(v.trim()) ? v.trim() : `<${v.length}>`) : undefined;
    };
    const shape = (el) => {
      const leaf = !el.children || el.children.length === 0;
      return {
        t: el.tagName.toLowerCase(),
        r: (el.getAttribute('role') || '').slice(0, 20) || undefined,
        l: labelOf(el),
        lvl: el.getAttribute('aria-level') || undefined,
        id: word(el.getAttribute('id')),
        c: classes(el),
        n: leaf ? text(el).length : undefined,
        f: leaf ? fontSize(el) || undefined : undefined,
        v: visible(el) ? 1 : 0,
      };
    };
    const up = (el, n) => {
      const out = [];
      for (let cur = el.parentElement; cur && cur !== body && out.length < n; cur = cur.parentElement) out.push(`${cur.tagName.toLowerCase()}${cur.getAttribute('role') ? `[${String(cur.getAttribute('role')).slice(0, 20)}]` : ''}.${classes(cur) || ''}`);
      return out;
    };
    const inList = (el) => !!closestUp(el, (e) => e.getAttribute && (e.getAttribute('role') === 'listbox' || e.getAttribute('role') === 'option'), 40);
    const all = Array.from(body.getElementsByTagName('*')).slice(0, 30000);
    const counts = { elements: all.length, options: 0, selected: 0, listboxes: 0, documents: 0, iframes: 0, inputs: 0, editable: 0, atTexts: 0, atAttrs: {} };
    const headings = [];
    const landmarks = [];
    const toLines = [];
    const atNodes = [];
    const candidates = [];
    const outside = new Map(); // text -> {count, size}: leaf texts visible outside the message list
    const selected = doc.querySelector('[role="option"][aria-selected="true"]');
    for (const el of all) {
      if (typeof el.getAttribute !== 'function') continue;
      if (insideBody(el)) {
        if (isBody(el)) counts.documents += 1;
        continue;
      }
      const role = el.getAttribute('role');
      const tag = el.tagName;
      if (role === 'option') counts.options += 1;
      if (role === 'option' && el.getAttribute('aria-selected') === 'true') counts.selected += 1;
      if (role === 'listbox') counts.listboxes += 1;
      if (tag === 'IFRAME') counts.iframes += 1;
      if (tag === 'INPUT' || tag === 'TEXTAREA') counts.inputs += 1;
      if (el.getAttribute('contenteditable') === 'true') counts.editable += 1;
      if (role && LANDMARKS.has(role) && landmarks.length < 40) landmarks.push(shape(el));
      if ((role === 'heading' || /^H[1-3]$/.test(tag)) && visible(el) && headings.length < 30) headings.push({ ...shape(el), list: inList(el) ? 1 : 0 });
      let atHere = false;
      for (const name of ['title', 'aria-label', 'data-email', 'data-smtp', 'href']) {
        const v = el.getAttribute(name);
        if (v && v.includes('@')) {
          counts.atAttrs[name] = (counts.atAttrs[name] || 0) + 1;
          atHere = true;
        }
      }
      if (atHere && atNodes.length < 12) atNodes.push({ ...shape(el), up: up(el, 3) });
      if (el.children.length !== 0) continue;
      const t = text(el);
      if (!t) continue;
      if (t.includes('@')) counts.atTexts += 1;
      if (TO_WORD.test(t) && toLines.length < 8) toLines.push({ ...shape(el), parent: el.parentElement ? shape(el.parentElement) : null, addressesBelowParent: el.parentElement ? emailsIn(el.parentElement, { text: false }).length : 0, ...recipientLine(el) });
      if (t.length >= 3 && t.length <= SUBJECT_MAX && visible(el) && !inList(el)) {
        const key = t.toLowerCase();
        const size = fontSize(el);
        const had = outside.get(key);
        outside.set(key, { count: (had ? had.count : 0) + 1, size: Math.max(size, had ? had.size : 0) });
        if (size >= OUTLINE_BIG_PX && candidates.length < 400) candidates.push({ el, key, size });
      }
    }
    const selectedRow = selected
      ? {
          ...shape(selected),
          leaves: Array.from(walk(selected, 120))
            .filter((el) => (!el.children || el.children.length === 0) && text(el))
            .slice(0, 25)
            .map((el) => {
              const seen = outside.get(text(el).toLowerCase());
              return { ...shape(el), outside: seen ? seen.count : 0, outsideSize: seen ? seen.size : undefined };
            }),
        }
      : null;
    const wanted = new Set(); // the texts of the selected line: the subject is repeated in the reading pane
    if (selected) for (const el of walk(selected, 120)) if ((!el.children || el.children.length === 0) && text(el).length >= 3) wanted.add(text(el).toLowerCase());
    const big = candidates
      .sort((a, b) => b.size - a.size)
      .slice(0, 25)
      .map((c) => ({ ...shape(c.el), inSelectedRow: wanted.has(c.key) ? 1 : 0, up: up(c.el, 3) }));
    const loc = (doc.defaultView && doc.defaultView.location) || null;
    return {
      v: 1,
      page: loc ? `${loc.origin}/${String(loc.pathname).split('/')[1] || ''}` : null, // the first path segment only: the rest can name a message
      counts,
      selectedRow,
      headings,
      landmarks,
      big,
      toLines,
      atNodes,
      names: head ? nameTrace(head) : null,
    };
  }

  /** How the search for recipient names went (counts only): whether the "To" label was found and, level by level, how many chips. */
  function nameTrace(head) {
    const trace = {};
    try {
      trace.found = nameRecipients(head, trace).length;
    } catch {
      trace.error = 1;
    }
    return trace;
  }

  const api = { readMessage, emailsIn, outline, SUBJECT_MAX };
  root.__kiplyOutlook = api;

  // ---- the live part: only inside a browser, only while the service worker wants the details --------------------------------

  const inBrowser = typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.id && typeof document !== 'undefined';
  if (!inBrowser) return;
  // The service worker injects this file again into the Outlook tabs that are open when the extension is installed or updated (Chrome
  // does not do it for pages that are already open). A page that already has a live copy keeps that one.
  if (root.__kiplyOutlookLive && root.__kiplyOutlookLive.alive()) return;
  const alive = () => typeof chrome !== 'undefined' && Boolean(chrome.runtime && chrome.runtime.id);
  root.__kiplyOutlookLive = { alive };

  const FLAG = 'mailDetails'; // lib/config.js MAIL_DETAILS_KEY
  const THROTTLE_MS = 1500;
  let enabled = false;
  let timer = null;
  let lastSignature = null;
  let observer = null;

  function pageOf() {
    return location.origin + location.pathname;
  }

  function send(mail, how) {
    try {
      const sent = chrome.runtime.sendMessage({ type: 'kiply-mail', mail, how, page: pageOf() });
      if (sent && typeof sent.catch === 'function') sent.catch(() => {});
    } catch {
      // the extension was reloaded or updated under this page: the new one injects a fresh copy
    }
  }

  // When no message is found, or only part of it (no recipients, or a heading that nothing confirms), Outlook's markup is not what the
  // strategies expect: keep a text-free outline of the page (at most one every 30 s, the latest only) in the extension's local storage, so
  // that the strategies can be adjusted to what the page really is. It is removed once a whole message is read and when the details are
  // switched off.
  const OUTLINE_KEY = 'outlookOutline';
  const OUTLINE_EVERY_MS = 30000;
  let outlineAt = 0;
  let outlineSaved = false;
  let outlineRetry = null;

  function keepOutline(mail, how) {
    try {
      // complete = a subject the page confirmed and at least one recipient: nothing left to adjust
      if (mail && mail.subject && mail.to.length > 0 && how && how.subject !== 'heading') {
        if (outlineSaved) chrome.storage.local.remove(OUTLINE_KEY).catch(() => {});
        outlineSaved = false;
        return;
      }
      const now = Date.now();
      if (now - outlineAt < OUTLINE_EVERY_MS) {
        // too soon after the last one, and a quiet page makes no more changes to wake this up: look again when the time is up
        if (outlineRetry === null) {
          outlineRetry = setTimeout(() => {
            outlineRetry = null;
            schedule();
          }, OUTLINE_EVERY_MS - (now - outlineAt) + 200);
        }
        return;
      }
      outlineAt = now;
      const out = outline(document, lastHead && lastHead.isConnected ? lastHead : null);
      if (!out) return;
      outlineSaved = true;
      chrome.storage.local.set({ [OUTLINE_KEY]: { ts: Math.round(now / 1000), outline: out } }).catch(() => {});
    } catch {
      // the outline is a diagnostic: it never gets in the way
    }
  }

  function tick() {
    timer = null;
    if (!enabled) return;
    if (!alive()) {
      stop(); // an orphan left behind by an update of the extension: the fresh copy takes over
      return;
    }
    if (document.visibilityState !== 'visible') return;
    const { mail, how } = readMessage(document);
    keepOutline(mail, how);
    const signature = JSON.stringify([pageOf(), mail]);
    if (signature === lastSignature) return;
    lastSignature = signature;
    send(mail, how);
  }

  function schedule() {
    if (!enabled || timer !== null) return;
    timer = setTimeout(tick, THROTTLE_MS);
  }

  function start() {
    if (enabled) return;
    enabled = true;
    lastSignature = null;
    observer = new MutationObserver(schedule);
    observer.observe(document.documentElement, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['aria-selected', 'value'] });
    schedule();
  }

  function stop() {
    if (!enabled) return;
    enabled = false;
    if (observer) observer.disconnect();
    observer = null;
    if (timer !== null) clearTimeout(timer);
    timer = null;
    lastSignature = null;
    if (outlineRetry !== null) clearTimeout(outlineRetry);
    outlineRetry = null;
    if (outlineSaved) chrome.storage.local.remove(OUTLINE_KEY).catch(() => {});
    outlineSaved = false;
    outlineAt = 0;
  }

  const apply = (value) => (value === true ? start() : stop());
  chrome.storage.local.get(FLAG).then((got) => apply(got[FLAG])).catch(() => {});
  // The local area's own event, never chrome.storage.onChanged: that one would copy the changes of every storage area into this page.
  chrome.storage.local.onChanged.addListener((changes) => {
    if (changes[FLAG]) apply(changes[FLAG].newValue);
  });
  document.addEventListener('visibilitychange', schedule);
  window.addEventListener('focus', schedule);
})(globalThis);
