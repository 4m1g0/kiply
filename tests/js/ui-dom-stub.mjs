// A deliberately tiny DOM for the ui-*.test.mjs files (node has none). It implements exactly what ui.js's builders
// touch (createElement / createElementNS / createTextNode, attributes, children, listeners, style.setProperty), so a
// test that needs more fails loudly instead of passing against a fake that does too much.
// Not a test file itself: the runner only picks up *.test.mjs.

export const HTML_NS = 'http://www.w3.org/1999/xhtml';
export const SVG_NS = 'http://www.w3.org/2000/svg';

class StubNode {
  constructor() {
    this.childNodes = [];
    this.parentNode = null;
  }

  get firstChild() {
    return this.childNodes[0] || null;
  }

  append(...kids) {
    for (const kid of kids) {
      const node = typeof kid === 'string' ? new StubText(kid) : kid;
      if (node.parentNode) node.parentNode.removeChild(node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }

  appendChild(node) {
    this.append(node);
    return node;
  }

  removeChild(node) {
    this.childNodes = this.childNodes.filter((c) => c !== node);
    node.parentNode = null;
    return node;
  }

  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }

  get textContent() {
    return this.childNodes.map((c) => c.textContent).join('');
  }
}

export class StubText extends StubNode {
  constructor(data) {
    super();
    this.nodeType = 3;
    this.data = String(data);
  }

  get textContent() {
    return this.data;
  }
}

export class StubElement extends StubNode {
  constructor(tag, ns = HTML_NS) {
    super();
    this.nodeType = 1;
    this.namespaceURI = ns;
    this.localName = tag;
    this.tagName = ns === HTML_NS ? tag.toUpperCase() : tag;
    this.attributes = new Map();
    this.listeners = new Map();
    this.styleProps = new Map();
    this.style = { setProperty: (name, value) => this.styleProps.set(name, value) };
    this.clicked = 0;
  }

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }

  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }

  hasAttribute(name) {
    return this.attributes.has(name);
  }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }

  dispatch(type, event = {}) {
    for (const fn of this.listeners.get(type) || []) fn.call(this, { type, target: this, ...event });
  }

  click() {
    this.clicked += 1;
    this.dispatch('click');
  }

  /** All descendant elements (depth first), for assertions. */
  all() {
    const out = [];
    const walk = (n) => {
      for (const c of n.childNodes) {
        if (c.nodeType === 1) {
          out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
}

/** Installs a fake `document` on globalThis and returns it with a few helpers. Call restore() when done. */
export function installDom() {
  const previous = globalThis.document;
  const body = new StubElement('body');
  const document = {
    body,
    createElement: (tag) => new StubElement(tag),
    createElementNS: (ns, tag) => new StubElement(tag, ns),
    createTextNode: (text) => new StubText(text),
  };
  globalThis.document = document;
  return {
    document,
    body,
    restore() {
      if (previous === undefined) delete globalThis.document;
      else globalThis.document = previous;
    },
  };
}
