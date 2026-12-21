// A deliberately small DOM for the view tests (node has none). It implements only what ui.js and the Timeline /
// Assign / Open windows views use, so a test that needs more fails loudly instead of passing against a fake that
// does too much. Not a test file itself (the runner only picks up *.test.mjs).

const HTML_NS = 'http://www.w3.org/1999/xhtml';

class FakeEvent {
  constructor(type, init = {}) {
    this.type = type;
    this.bubbles = init.bubbles !== false;
    this.defaultPrevented = false;
    this.target = null;
    this.currentTarget = null;
    this._stopped = false;
    Object.assign(this, init);
  }

  preventDefault() {
    this.defaultPrevented = true;
  }

  stopPropagation() {
    this._stopped = true;
  }
}

class Listeners {
  constructor() {
    this.map = new Map();
  }

  add(type, fn) {
    if (!this.map.has(type)) this.map.set(type, []);
    this.map.get(type).push(fn);
  }

  remove(type, fn) {
    const l = this.map.get(type);
    if (l) this.map.set(type, l.filter((f) => f !== fn));
  }

  count(type) {
    return (this.map.get(type) || []).length;
  }

  fire(type, ev) {
    for (const fn of [...(this.map.get(type) || [])]) fn.call(ev.currentTarget, ev);
  }
}

class FakeNode {
  constructor() {
    this.parentNode = null;
    this.childNodes = [];
    this._l = new Listeners();
  }

  get firstChild() {
    return this.childNodes[0] || null;
  }

  get lastChild() {
    return this.childNodes[this.childNodes.length - 1] || null;
  }

  get nextSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.childNodes.indexOf(this);
    return this.parentNode.childNodes[i + 1] || null;
  }

  get isConnected() {
    let n = this;
    while (n.parentNode) n = n.parentNode;
    return n === globalThis.document;
  }

  _adopt(child) {
    if (child instanceof FakeFragment) {
      for (const c of [...child.childNodes]) this._adopt(c);
      return;
    }
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
  }

  appendChild(child) {
    this._adopt(child);
    return child;
  }

  append(...nodes) {
    for (const n of nodes) this._adopt(typeof n === 'string' ? new FakeText(n) : n);
  }

  insertBefore(child, ref) {
    if (!ref) return this.appendChild(child);
    if (child.parentNode) child.parentNode.removeChild(child);
    const i = this.childNodes.indexOf(ref);
    child.parentNode = this;
    this.childNodes.splice(i < 0 ? this.childNodes.length : i, 0, child);
    return child;
  }

  removeChild(child) {
    const i = this.childNodes.indexOf(child);
    if (i >= 0) this.childNodes.splice(i, 1);
    child.parentNode = null;
    return child;
  }

  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }

  replaceChildren(...nodes) {
    for (const c of [...this.childNodes]) this.removeChild(c);
    this.append(...nodes);
  }

  contains(n) {
    for (let x = n; x; x = x.parentNode) if (x === this) return true;
    return false;
  }

  addEventListener(type, fn) {
    this._l.add(type, fn);
  }

  removeEventListener(type, fn) {
    this._l.remove(type, fn);
  }

  listenerCount(type) {
    return this._l.count(type);
  }

  dispatchEvent(ev) {
    if (!ev.target) ev.target = this;
    for (let n = this; n; n = n.parentNode) {
      ev.currentTarget = n;
      n._l.fire(ev.type, ev);
      if (ev._stopped || !ev.bubbles) break;
    }
    return !ev.defaultPrevented;
  }

  get textContent() {
    return this.childNodes.map((c) => c.textContent).join('');
  }

  set textContent(v) {
    for (const c of [...this.childNodes]) this.removeChild(c);
    if (v !== '' && v !== null && v !== undefined) this.appendChild(new FakeText(String(v)));
  }
}

class FakeText extends FakeNode {
  constructor(data) {
    super();
    this.nodeType = 3;
    this.data = String(data);
  }

  get textContent() {
    return this.data;
  }

  set textContent(v) {
    this.data = String(v);
  }
}

class FakeFragment extends FakeNode {
  constructor() {
    super();
    this.nodeType = 11;
  }
}

class Style {
  constructor() {
    this.props = {};
  }

  setProperty(k, v) {
    this.props[k] = String(v);
  }

  getPropertyValue(k) {
    return this.props[k] ?? '';
  }

  removeProperty(k) {
    delete this.props[k];
  }

  set left(v) { this.props.left = v; }
  get left() { return this.props.left ?? ''; }
  set top(v) { this.props.top = v; }
  get top() { return this.props.top ?? ''; }
  set background(v) { this.props.background = v; }
  get background() { return this.props.background ?? ''; }
  set flex(v) { this.props.flex = v; }
  get flex() { return this.props.flex ?? ''; }
  set width(v) { this.props.width = v; }
  get width() { return this.props.width ?? ''; }
  set color(v) { this.props.color = v; }
  get color() { return this.props.color ?? ''; }
  set cursor(v) { this.props.cursor = v; }
  get cursor() { return this.props.cursor ?? ''; }
}

class FakeElement extends FakeNode {
  constructor(tag, ns = HTML_NS) {
    super();
    this.nodeType = 1;
    this.namespaceURI = ns;
    this.tagName = ns === HTML_NS ? String(tag).toUpperCase() : String(tag);
    this.localName = String(tag);
    this.attrs = new Map();
    this.style = new Style();
    this.value = '';
    this.checked = false;
    this.indeterminate = false;
    this.disabled = false;
    this.clientWidth = 0;
    this.offsetWidth = 0;
    this.open = false;
  }

  get children() {
    return this.childNodes.filter((c) => c.nodeType === 1);
  }

  get id() {
    return this.attrs.get('id') || '';
  }

  get hidden() {
    return this.attrs.has('hidden');
  }

  set hidden(v) {
    if (v) this.attrs.set('hidden', '');
    else this.attrs.delete('hidden');
  }

  get className() {
    return this.attrs.get('class') || '';
  }

  get classList() {
    const self = this;
    const list = () => (self.attrs.get('class') || '').split(/\s+/).filter(Boolean);
    return {
      add: (c) => self.attrs.set('class', [...new Set([...list(), c])].join(' ')),
      remove: (c) => self.attrs.set('class', list().filter((x) => x !== c).join(' ')),
      contains: (c) => list().includes(c),
      toggle(c, force) {
        const has = list().includes(c);
        const want = force === undefined ? !has : !!force;
        if (want) this.add(c);
        else this.remove(c);
        return want;
      },
    };
  }

  setAttribute(k, v) {
    this.attrs.set(k, String(v));
    if (k === 'disabled') this.disabled = true;
  }

  getAttribute(k) {
    return this.attrs.has(k) ? this.attrs.get(k) : null;
  }

  hasAttribute(k) {
    return this.attrs.has(k);
  }

  removeAttribute(k) {
    this.attrs.delete(k);
    if (k === 'disabled') this.disabled = false;
  }

  getBoundingClientRect() {
    return { left: 0, top: 0, width: this.clientWidth || this._w || 0, height: 0, right: 0, bottom: 0 };
  }

  focus() {
    globalThis.document.activeElement = this;
  }

  blur() {
    if (globalThis.document.activeElement === this) globalThis.document.activeElement = globalThis.document.body;
  }

  click() {
    this.dispatchEvent(new FakeEvent('click'));
  }

  setPointerCapture() {}

  releasePointerCapture() {}

  showModal() {
    this.open = true;
  }

  close() {
    this.open = false;
  }

  scrollIntoView() {}

  getContext() {
    return null; // canvas: forces the character-width estimate in textWidth()
  }

  querySelectorAll(sel) {
    const out = [];
    const groups = sel.split(',').map((s) => s.trim()).filter(Boolean).map(parseSelector);
    const walk = (node, ancestors) => {
      for (const c of node.childNodes) {
        if (c.nodeType !== 1) continue;
        if (groups.some((g) => matchesChain(c, g, ancestors))) out.push(c);
        walk(c, [...ancestors, c]);
      }
    };
    walk(this, this === globalThis.document ? [] : [this]);
    return out;
  }

  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

function parseSelector(sel) {
  return sel.split(/\s+/).filter(Boolean).map((part) => {
    const out = { tag: null, classes: [], id: null, attrs: [] };
    const re = /^([A-Za-z][A-Za-z0-9-]*)|\.([A-Za-z0-9_-]+)|#([A-Za-z0-9_-]+)|\[([A-Za-z0-9_:-]+)(?:=("?)([^\]"]*)\5)?\]|:not\(:disabled\)/g;
    let m;
    while ((m = re.exec(part))) {
      if (m[1]) out.tag = m[1].toUpperCase();
      else if (m[2]) out.classes.push(m[2]);
      else if (m[3]) out.id = m[3];
      else if (m[4]) out.attrs.push([m[4], m[6]]);
      else out.attrs.push([':not-disabled', undefined]);
    }
    return out;
  });
}

function matchesCompound(node, c) {
  if (c.tag && node.tagName.toUpperCase() !== c.tag) return false;
  if (c.id && node.id !== c.id) return false;
  const cls = (node.attrs.get('class') || '').split(/\s+/);
  if (!c.classes.every((x) => cls.includes(x))) return false;
  return c.attrs.every(([k, v]) => {
    if (k === ':not-disabled') return !node.disabled;
    if (!node.attrs.has(k)) return false;
    return v === undefined || node.attrs.get(k) === v;
  });
}

function matchesChain(node, chain, ancestors) {
  if (!matchesCompound(node, chain[chain.length - 1])) return false;
  let ai = ancestors.length - 1;
  for (let ci = chain.length - 2; ci >= 0; ci -= 1) {
    while (ai >= 0 && !matchesCompound(ancestors[ai], chain[ci])) ai -= 1;
    if (ai < 0) return false;
    ai -= 1;
  }
  return true;
}

export function installFakeDom({ clientWidth = 900 } = {}) {
  const g = globalThis;
  const body = new FakeElement('body');
  const head = new FakeElement('head');
  const html = new FakeElement('html');
  html.append(head, body);
  const doc = new FakeNode();
  doc.nodeType = 9;
  doc.documentElement = html;
  doc.head = head;
  doc.body = body;
  doc.hidden = false;
  doc.activeElement = body;
  doc.createElement = (tag) => {
    const e = new FakeElement(tag);
    e.clientWidth = tag === 'div' ? 0 : 0;
    return e;
  };
  doc.createElementNS = (ns, tag) => new FakeElement(tag, ns);
  doc.createTextNode = (t) => new FakeText(t);
  doc.createDocumentFragment = () => new FakeFragment();
  doc.getElementById = (id) => body.querySelector(`#${id}`);
  doc.querySelector = (sel) => doc.documentElement.querySelector(sel);
  doc.querySelectorAll = (sel) => doc.documentElement.querySelectorAll(sel);
  doc.parentNode = null;
  html.parentNode = doc;
  doc.childNodes.push(html);
  doc.defaultView = g;
  g.document = doc;
  const store = new Map();
  Object.defineProperty(g, 'localStorage', {
    configurable: true,
    value: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k), clear: () => store.clear() },
  });
  g.location = { hash: '', pathname: '/', search: '' };
  g.window = g;
  g.CustomEvent = FakeEvent;
  g.Event = FakeEvent;
  g.requestAnimationFrame = (fn) => setTimeout(fn, 0);
  g.cancelAnimationFrame = (id) => clearTimeout(id);
  g.ResizeObserver = class {
    observe() {}
    disconnect() {}
  };
  g.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  g.__fakeClientWidth = clientWidth;
  return { document: doc, body, FakeEvent };
}

export function fakeEvent(type, init) {
  return new FakeEvent(type, init);
}

/** Depth-first search of a fake tree by predicate. */
export function findAll(root, pred) {
  const out = [];
  const walk = (n) => {
    for (const c of n.childNodes) {
      if (c.nodeType === 1) {
        if (pred(c)) out.push(c);
        walk(c);
      }
    }
  };
  walk(root);
  return out;
}

export function textOf(node) {
  return node.textContent;
}

export function resetBody() {
  const b = globalThis.document.body;
  for (const c of [...b.childNodes]) b.removeChild(c);
}

/** Install a fake fetch: routes is {"GET /api/day": (query, body) => json | {status, json}}; records the calls. */
export function installFetch(routes) {
  const calls = [];
  globalThis.localStorage.setItem('kiply.ui_token', 't'.repeat(64));
  globalThis.fetch = async (url, init = {}) => {
    const u = new URL(url, 'http://127.0.0.1:8731');
    const method = (init.method || 'GET').toUpperCase();
    const key = `${method} ${u.pathname}`;
    const query = Object.fromEntries(u.searchParams);
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push({ method, path: u.pathname, query, body, headers: init.headers });
    const handler = routes[key];
    if (!handler) {
      return { ok: false, status: 404, text: async () => JSON.stringify({ error: { code: 'not_found', message: `no route ${key}` } }), headers: { get: () => null } };
    }
    const out = await (typeof handler === 'function' ? handler(query, body) : handler);
    const status = out && out.__status ? out.__status : 200;
    const payload = out && out.__status ? out.json : out;
    return { ok: status < 400, status, text: async () => JSON.stringify(payload), headers: { get: () => null } };
  };
  return calls;
}
