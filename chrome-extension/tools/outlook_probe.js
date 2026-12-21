// Outlook page probe: paste it into the DevTools console of an Outlook-on-the-web page that shows a message, answer the two
// questions, and it prints (and copies) the STRUCTURE around the subject and a recipient so that content/outlook.js can be
// adjusted to the real markup. Nothing is sent anywhere: the output stays in the console and the clipboard until you paste it.
//
// What it prints: for the elements whose text is the subject you typed, and for the elements that mention the recipient you
// typed, the chain of their ancestors (tag, id, role, aria-* names, class names, font size). What it never prints: any text. Text
// is replaced by its length, and an attribute value that contains your subject, your recipient or an "@" is replaced by
// "<redacted N>". Read the output before you share it.
//
// Chrome asks you to type "allow pasting" in the console before it accepts pasted code.
(() => {
  const subject = (prompt('Exact subject of the message you have open (stays in this window):') || '').trim();
  const who = (prompt('One recipient of that message, as Outlook shows it, name or address (optional):') || '').trim();
  const lowSubject = subject.toLowerCase();
  const lowWho = who.toLowerCase();

  const safe = (name, value) => {
    const low = value.toLowerCase();
    if ((lowSubject && low.includes(lowSubject)) || (lowWho && low.includes(lowWho)) || value.includes('@')) return `<redacted ${value.length}>`;
    if (name === 'class') return value.split(/\s+/).slice(0, 8).join(' ');
    return value.length > 60 ? `<${value.length} chars>` : value;
  };

  const own = (el) => Array.from(el.childNodes).filter((n) => n.nodeType === 3).map((n) => n.textContent).join('').trim();

  const describe = (el) => {
    const attrs = [];
    for (const a of Array.from(el.attributes)) if (a.name !== 'style') attrs.push(`${a.name}=${JSON.stringify(safe(a.name, a.value))}`);
    const t = own(el);
    let mark = '';
    if (t) {
      if (lowSubject && t.toLowerCase() === lowSubject) mark = ' text=<SUBJECT>';
      else if (lowWho && t.toLowerCase().includes(lowWho)) mark = ' text=<RECIPIENT>';
      else mark = ` text=<${t.length} chars>`;
    }
    let size = '';
    try {
      size = ` font=${getComputedStyle(el).fontSize}`;
    } catch (e) {
      size = '';
    }
    return `${el.tagName.toLowerCase()} ${attrs.join(' ')}${mark}${size}`.trim();
  };

  const chain = (el) => {
    const out = [];
    for (let cur = el; cur && cur !== document.body && out.length < 16; cur = cur.parentElement) out.push(describe(cur));
    return out;
  };

  const all = Array.from(document.body.getElementsByTagName('*')).slice(0, 40000);
  const bySubject = subject ? all.filter((el) => el.children.length === 0 && own(el).toLowerCase() === lowSubject) : [];
  const byWho = who
    ? all.filter((el) => {
        if (own(el).toLowerCase().includes(lowWho) && el.children.length === 0) return true;
        return Array.from(el.attributes).some((a) => a.value.toLowerCase().includes(lowWho));
      })
    : [];
  const selected = Array.from(document.querySelectorAll('[aria-selected="true"]')).slice(0, 3);
  const headings = Array.from(document.querySelectorAll('[role="heading"], h1, h2')).slice(0, 15);
  const subjectBoxes = Array.from(document.querySelectorAll('input, textarea')).filter((i) => /subject|asunto|objet|betreff|oggetto|assunto/i.test(`${i.getAttribute('aria-label') || ''} ${i.getAttribute('placeholder') || ''}`));

  const pathOf = location.pathname.split('/').map((s) => (s.length > 20 ? '<id>' : s)).join('/');
  const report = {
    page: location.origin + pathOf,
    title_shape: document.title.replace(subject || '\u0000', '<SUBJECT>').replace(/[^\s-]+@[^\s-]+/g, '<address>'),
    counts: { elements: all.length, subject_matches: bySubject.length, recipient_matches: byWho.length, headings: headings.length, selected: selected.length, subject_boxes: subjectBoxes.length },
    subject_chains: bySubject.slice(0, 4).map(chain),
    recipient_chains: byWho.slice(0, 5).map(chain),
    selected_items: selected.map((el) => ({ self: describe(el), children: Array.from(el.querySelectorAll('*')).slice(0, 12).map(describe) })),
    headings: headings.map(describe),
    subject_boxes: subjectBoxes.map(describe),
  };
  const out = JSON.stringify(report, null, 1);
  if (typeof copy === 'function') copy(out);
  console.log(out);
  return 'Probe done: the report is in the clipboard (and printed above). Read it, then paste it into the chat.';
})();
