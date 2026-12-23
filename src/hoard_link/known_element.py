"""The ``<hoard-known>`` browser element (what the memory already knows about the thing on screen) as one string: ``KNOWN_JS``.

Served by :func:`hoard_link.fam_known.install_fastapi` at ``/api/family/known.js``. This text is canonical;
``js/hoard-commons/known.js`` is its byte-identical copy for the Node apps (``scripts/sync_vendored.py`` writes it).
"""

KNOWN_JS = r"""// known.js — <hoard-known>: what the central memory already knows about the thing on screen, in any app.
// Plain browser JavaScript, no dependencies and no build. Served at /api/family/known.js by Python apps
// (hoard_link.fam_known.install_fastapi; the canonical text is hoard_link/known_element.py KNOWN_JS, this file is its
// byte-identical copy) and by Node apps (fam-known.js installKnown). <hoard-related> shows it on top of its list by itself.
//
//   <script type="module" src="/api/family/known.js"></script>
//   <hoard-known uri="hoard://cicero/deck/7" item-title="Consejo de enero" text-from="#slide-text"></hoard-known>
//
// Attributes: uri, item-title, text-from (CSS selector of the element whose text is on screen: it is read as it is, also
// unsaved, and the names the memory knows are underlined in it, without touching its nodes), marks="off" (no underlining),
// parts (comma list of names, facts, differs, links, mentions, ahead, notes), scope, endpoint (default
// /api/family/known), lang (es | en), compact (no heading). It draws nothing while there is nothing to say.
// Pointing at an underlined name, or clicking it, opens a card with who or what it is and its facts of now.
// Methods: refresh(). Events (bubbling): hoard-known-state {state, data}, hoard-known-open {uri, title} (cancelable),
// hoard-known-noted {uri}, hoard-known-settled {label, value}.

const TAG = 'hoard-known';
const DEFAULT_ENDPOINT = '/api/family/known';
const WATCHED = ['uri', 'item-title', 'text-from', 'scope', 'parts', 'endpoint', 'lang', 'compact', 'marks'];
const MAX_TEXT = 40000;
const HIGHLIGHT = 'hoard-known';
const HIGHLIGHT_ON = 'hoard-known-on';

const TEXT = {
  es: {
    differs: 'No cuadra', facts: 'Datos', names: 'Nombra', ahead: 'Por delante', links: 'De dónde sale y qué salió', linked: 'Enlazado con', notes: 'Apuntado',
    mentions: 'También en', here: 'aquí', before: 'antes', until: 'hasta', since: 'desde', note: 'Apuntar algo', save: 'Apuntar', cancel: 'Cancelar',
    holds: 'Vale este', settled: 'Vale', open: 'Abrir', more: (n) => `${n} más`, less: 'Menos', failed: 'La memoria no responde. Prueba otra vez.',
    saved: 'Apuntado', chosen: 'Hecho', all: 'Todo lo que se sabe', noteFor: (t) => `Apuntar sobre ${t}`, notHeld: 'No está en la memoria',
  },
  en: {
    differs: 'Does not match', facts: 'Facts', names: 'Names', ahead: 'Ahead', links: 'Where it comes from and what came of it', linked: 'Linked to', notes: 'Noted',
    mentions: 'Also in', here: 'here', before: 'before', until: 'until', since: 'since', note: 'Note something', save: 'Note', cancel: 'Cancel',
    holds: 'This holds', settled: 'Holds', open: 'Open', more: (n) => `${n} more`, less: 'Less', failed: 'The memory does not answer. Try again.',
    saved: 'Noted', chosen: 'Done', all: 'All that is known', noteFor: (t) => `Note about ${t}`, notHeld: 'Not in the memory',
  },
};

const CSS = `
:host { display: block; min-width: 0; --_ink: var(--hoard-tinta, var(--hoard-text, #e1eaec)); --_ink2: var(--hoard-tinta-2, var(--hoard-text-muted, #b4bcbe));
  --_ink3: var(--hoard-tinta-3, var(--hoard-text-dim, #9ba4a6)); --_line: var(--hoard-linea-suave, var(--hoard-border, rgba(255,255,255,.075)));
  --_over: var(--hoard-pasar, rgba(128,128,128,.12)); --_field: var(--hoard-campo, var(--hoard-surface, #1e2121));
  --_mark: var(--hoard-acento-tinta, var(--hoard-accent, #d5b575));
  --_sheet: var(--hoard-alza, var(--hoard-elevated, #282b2c)); --_focus: var(--hoard-acento, var(--hoard-accent, #d5b575));
  color: var(--_ink); font: 400 var(--hoard-f2, 13px)/20px var(--hoard-sans, var(--hoard-font-sans, system-ui, sans-serif)); font-variant-numeric: tabular-nums; }
:host([hidden]), :host([data-empty]) { display: none; }
* { box-sizing: border-box; }
section { padding: 8px 12px 9px; border-bottom: 1px solid var(--_line); min-width: 0; }
h3 { margin: 0 0 3px; font: inherit; font-size: var(--hoard-f1, 12.5px); font-weight: 500; color: var(--_ink3); }
ul { list-style: none; margin: 0; padding: 0; }
li { min-width: 0; padding: 2px 0; overflow-wrap: anywhere; }
b { font-weight: 600; }
small { font-size: var(--hoard-f0, 11.5px); color: var(--_ink3); }
q { quotes: '«' '»'; color: var(--_ink2); }
button { font: inherit; color: inherit; background: none; border: 0; border-radius: 5px; padding: 0; cursor: pointer; text-align: start; }
a { color: inherit; text-decoration: none; cursor: pointer; border-radius: 3px; }
button:focus-visible, a:focus-visible, textarea:focus-visible { outline: 2px solid var(--_focus); outline-offset: 1px; }
.go:hover { text-decoration: underline; text-underline-offset: 3px; text-decoration-color: var(--_ink3); }
.row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 0 10px; align-items: baseline; }
.row > small { text-align: end; }
.key { color: var(--_ink3); }
.dl { display: grid; grid-template-columns: minmax(64px, max-content) minmax(0, 1fr); gap: 3px 12px; margin: 0; }
.dl dt { color: var(--_ink3); max-width: 12em; overflow-wrap: anywhere; }
.dl dt::first-letter { text-transform: uppercase; }
.dl dd { margin: 0; min-width: 0; overflow-wrap: anywhere; }
.differs { box-shadow: inset 2px 0 0 var(--_focus); }
.differs h3 { color: var(--_mark); }
.clash { padding: 4px 0; }
.clash + .clash { border-top: 1px solid var(--_line); }
.value { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 0 8px; align-items: center; min-height: 26px; }
.value .old { text-decoration: line-through; color: var(--_ink3); }
.act { flex: none; height: 24px; padding: 0 8px; color: var(--_ink2); font-weight: 500; font-size: var(--hoard-f1, 12.5px); white-space: nowrap; }
.act:hover { background: var(--_over); color: var(--_ink); }
.act[aria-pressed=true] { color: var(--_mark); }
.line { color: var(--_ink2); }
.more { margin-top: 2px; color: var(--_ink2); font-size: var(--hoard-f1, 12.5px); }
.more:hover { color: var(--_ink); }
textarea { display: block; width: 100%; min-height: 58px; margin: 4px 0; padding: 6px 9px; border: 0; border-radius: 5px; resize: vertical; font: inherit; color: inherit;
  background: var(--_field); box-shadow: inset 0 0 0 1px var(--_line); }
.foot { display: flex; gap: 4px; align-items: center; justify-content: flex-end; }
.foot output { flex: 1; color: var(--_ink3); }
.add { color: var(--_ink2); min-height: 26px; }
.add:hover { color: var(--_ink); }
.card { position: fixed; inset: auto; margin: 0; width: min(340px, calc(100vw - 16px)); max-height: min(420px, 70vh); overflow: auto; padding: 11px 13px 9px; border: 0; border-radius: 7px;
  color: var(--_ink); background: var(--_sheet); box-shadow: inset 0 1px 0 var(--hoard-filo, rgba(255,255,255,.13)), var(--hoard-s3, 0 10px 28px rgba(0,0,0,.46), 0 0 0 1px rgba(0,0,0,.6)); }
.card h4 { margin: 0; font-size: var(--hoard-f3, 15px); line-height: 20px; font-weight: 600; }
.card p { margin: 3px 0 7px; color: var(--_ink2); }
.card .dl { margin-bottom: 7px; }
.card .foot { margin: 4px -6px 0; justify-content: flex-start; border-top: 1px solid var(--_line); padding-top: 5px; }
@media (pointer: coarse) { .act, .add, .more { min-height: 40px; } .value { min-height: 40px; } li { padding: 7px 0; } }
`;

let sheet = null;
function styles(root) {
  try {
    if (!sheet) { sheet = new CSSStyleSheet(); sheet.replaceSync(CSS); }
    root.adoptedStyleSheets = [sheet];
  } catch { const s = document.createElement('style'); s.textContent = CSS; root.append(s); }
}

const el = (tag, cls, ...children) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  for (const child of children) if (child !== null && child !== undefined && child !== '') node.append(child);
  return node;
};
const press = (cls, label, work) => { const b = el('button', cls, label); b.type = 'button'; b.addEventListener('click', work); return b; };

/** "11 dic 2026" / "11 Dec 2026"; without the year when it is this one. */
export function day(iso, lang = 'es', now = new Date()) {
  const t = new Date(String(iso || ''));
  if (Number.isNaN(t.getTime()) || t.getUTCFullYear() < 1000) return '';
  const months = lang === 'es' ? 'ene feb mar abr may jun jul ago sep oct nov dic' : 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec';
  const year = t.getUTCFullYear() === now.getUTCFullYear() ? '' : ` ${t.getUTCFullYear()}`;
  return `${t.getUTCDate()} ${months.split(' ')[t.getUTCMonth()]}${year}`;
}

const BLOCK = /^(ADDRESS|ARTICLE|ASIDE|BLOCKQUOTE|BR|DD|DIV|DL|DT|FIGCAPTION|FIGURE|FOOTER|H[1-6]|HEADER|HR|LI|MAIN|OL|P|PRE|SECTION|TABLE|TD|TH|TR|UL)$/;

/** The text of `root` as it reads, and where each piece of it is: `{text, at: [[start, node], ...]}`. */
export function readText(root) {
  const at = [];
  let text = '';
  const visit = (node) => {
    if (text.length >= MAX_TEXT) return;
    if (node.nodeType === 3) { if (node.data) { at.push([text.length, node]); text += node.data; } return; }
    if (node.nodeType !== 1 && node.nodeType !== 11) return;
    if (/^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|SVG|TEXTAREA|SELECT|BUTTON)$/i.test(node.nodeName)) return;
    const block = BLOCK.test(node.nodeName);
    if (block && text && !text.endsWith('\n')) text += '\n';
    for (const child of node.childNodes) visit(child);
    if (block && text && !text.endsWith('\n')) text += '\n';
  };
  visit(root);
  return { text: text.slice(0, MAX_TEXT), at };
}

function rangeOf(read, start, end) {
  const spot = (offset, closing) => {
    let low = 0; let high = read.at.length - 1; let found = -1;
    while (low <= high) {
      const mid = (low + high) >> 1;
      if (closing ? read.at[mid][0] < offset : read.at[mid][0] <= offset) { found = mid; low = mid + 1; } else high = mid - 1;
    }
    if (found < 0) return null;
    const [from, node] = read.at[found];
    return node.isConnected && offset - from <= node.data.length ? [node, offset - from] : null;
  };
  const a = spot(start, false); const b = spot(end, true);
  if (!a || !b) return null;
  const range = document.createRange();
  try { range.setStart(a[0], a[1]); range.setEnd(b[0], b[1]); } catch { return null; }
  return range;
}

// The underlined names of every panel of the page, in the browser's highlight registry: nothing is added to the page's own text.
const marked = new Map();
let marksReady = false;
function paintMarks() {
  if (!globalThis.Highlight || !CSS_highlights()) return;
  if (!marksReady) {
    marksReady = true;
    const s = new CSSStyleSheet();
    s.replaceSync(`::highlight(${HIGHLIGHT}){text-decoration:underline dotted 1px;text-underline-offset:3px;text-decoration-color:currentColor}
      ::highlight(${HIGHLIGHT_ON}){background-color:rgba(236,184,79,.24)}`);
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, s];
  }
  const all = [...marked.values()].flatMap((rows) => rows.map((r) => r.range));
  if (all.length) CSS_highlights().set(HIGHLIGHT, new Highlight(...all)); else CSS_highlights().delete(HIGHLIGHT);
}
function CSS_highlights() { return globalThis.CSS && globalThis.CSS.highlights; }

class HoardKnown extends HTMLElement {
  static get observedAttributes() { return WATCHED; }

  constructor() {
    super();
    this._root = this.attachShadow({ mode: 'open' });
    styles(this._root);
    this._data = null; this._state = 'idle'; this._seq = 0; this._timer = 0; this._open = new Set(); this._source = null; this._draft = null;
    this._onMove = (e) => this._pointed(e);
    this._onLeave = () => this._later();
    this._onClick = (e) => this._clicked(e);
    this._onKey = (e) => { if (e.key === 'Escape') this._closeCard(); };
    this._onScroll = () => this._closeCard();
  }

  get data() { return this._data; }
  get state() { return this._state; }

  connectedCallback() {
    this.toggleAttribute('data-empty', !this._data);
    this._watcher = typeof IntersectionObserver === 'function'
      ? new IntersectionObserver((seen) => { if (seen.some((s) => s.isIntersecting)) this._ask(0); }) : null;
    // An empty panel has no box to be seen, so what is watched is the element it lives in.
    const place = this.parentElement || (this.getRootNode().host ?? null);
    if (this._watcher && place) this._watcher.observe(place); else this._ask(0);
    document.addEventListener('keydown', this._onKey);
    addEventListener('scroll', this._onScroll, { capture: true, passive: true });
  }

  disconnectedCallback() {
    clearTimeout(this._timer); clearTimeout(this._hide); this._seq += 1;
    this._watcher?.disconnect(); this._unfollow();
    this._watcher = null; this._asked = null;
    document.removeEventListener('keydown', this._onKey);
    removeEventListener('scroll', this._onScroll, { capture: true });
  }

  attributeChangedCallback(name, before, after) {
    if (before === after || !this.isConnected) return;
    if (name === 'uri' || name === 'item-title') { this._data = null; this._draft = null; this._open.clear(); this._closeCard(); this._unmark(); this._render(); }
    this._asked = null;
    this._ask(60);
  }

  /** Ask again now. */
  refresh() { this._asked = null; this._ask(0); }

  _lang() {
    const raw = this.getAttribute('lang') || document.documentElement.lang || navigator.language || 'es';
    return String(raw).slice(0, 2).toLowerCase() === 'en' ? 'en' : 'es';
  }

  _t() { return TEXT[this._lang()]; }

  _private() {
    for (let node = this; node; node = node.getRootNode().host) if (node.closest('[data-private]')) return true;
    return document.documentElement.hasAttribute('data-private') || !!document.body?.hasAttribute('data-private');
  }

  _endpoint() { return this.getAttribute('endpoint') || DEFAULT_ENDPOINT; }

  _title() { return (this.getAttribute('item-title') || '').trim(); }

  _subject() { return (this.getAttribute('uri') || '').trim(); }

  _ask(delay) { clearTimeout(this._timer); this._timer = setTimeout(() => this._load(), delay); }

  _setState(state) {
    this._state = state;
    this.dispatchEvent(new CustomEvent('hoard-known-state', { detail: { state, data: this._data }, bubbles: true, composed: true }));
  }

  async _post(suffix, body) {
    try {
      const res = await fetch(this._endpoint() + suffix, { method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-Hoard-Request': '1' }, body: JSON.stringify(body) });
      return res.ok ? await res.json() : { ok: false, reason: String(res.status) };
    } catch { return { ok: false, reason: 'unreachable' }; }
  }

  _follow() {
    const selector = this.getAttribute('text-from');
    let node = null;
    if (selector) { try { node = (this.getRootNode().host?.getRootNode() ?? document).querySelector(selector) || document.querySelector(selector); } catch { node = null; } }
    if (node === this._source) return node;
    this._unfollow();
    this._source = node;
    if (node) {
      // What is on screen changes while someone writes: the question follows it, once the typing stops.
      this._changes = new MutationObserver(() => { this._asked = null; this._ask(1100); });
      this._changes.observe(node, { childList: true, characterData: true, subtree: true });
      node.addEventListener('pointermove', this._onMove, { passive: true });
      node.addEventListener('pointerleave', this._onLeave, { passive: true });
      node.addEventListener('click', this._onClick);
    }
    return node;
  }

  _unfollow() {
    this._changes?.disconnect(); this._changes = null;
    if (this._source) {
      this._source.removeEventListener('pointermove', this._onMove);
      this._source.removeEventListener('pointerleave', this._onLeave);
      this._source.removeEventListener('click', this._onClick);
    }
    this._source = null;
    this._unmark(); this._closeCard();
  }

  _unmark() { if (marked.delete(this)) paintMarks(); }

  async _load() {
    if (this._private()) { this._data = null; this._unfollow(); this._render(); this._setState('private'); return; }
    const source = this._follow();
    const read = source ? readText(source) : null;
    const uri = this._subject(); const title = this._title();
    const text = read ? read.text : '';
    if (!uri && !title && !text.trim()) { this._data = null; this._render(); this._setState('idle'); return; }
    const key = JSON.stringify([uri, title, text, this.getAttribute('scope'), this.getAttribute('parts'), this._lang()]);
    if (key === this._asked) return;
    this._asked = key;
    const seq = ++this._seq;
    this._setState('loading');
    const parts = (this.getAttribute('parts') || '').split(',').map((p) => p.trim()).filter(Boolean);
    const body = await this._post('', { uri, title, text, lang: this._lang(), scope: this.getAttribute('scope') || null, ...(parts.length ? { parts } : {}) });
    if (seq !== this._seq || !this.isConnected) return;
    if (!body || body.ok !== true) { if (!this._data) this._render(); this._setState(body && body.reason === 'declined' ? 'declined' : 'unavailable'); return; }
    this._data = body;
    this._mark(read);
    this._render();
    this._setState(this.hasAttribute('data-empty') ? 'empty' : 'ready');
  }

  _mark(read) {
    const rows = [];
    if (read && this.getAttribute('marks') !== 'off') {
      const taken = [];
      const spans = (this._data.names || []).flatMap((name) => (name.spans || []).map(([a, b]) => ({ name, a, b }))).sort((x, y) => (y.b - y.a) - (x.b - x.a));
      for (const { name, a, b } of spans) {
        if (taken.some(([c, d]) => a < d && c < b)) continue;
        const range = rangeOf(read, a, b);
        if (range) { taken.push([a, b]); rows.push({ name, range }); }
      }
    }
    if (rows.length) marked.set(this, rows); else marked.delete(this);
    paintMarks();
  }

  _at(event) {
    const rows = marked.get(this);
    if (!rows) return null;
    const { clientX: x, clientY: y } = event;
    for (const row of rows) {
      for (const box of row.range.getClientRects()) if (x >= box.left - 1 && x <= box.right + 1 && y >= box.top - 2 && y <= box.bottom + 2) return { ...row, box };
    }
    return null;
  }

  _pointed(event) {
    if (event.pointerType === 'touch' || event.buttons) return;
    const hit = this._at(event);
    if (!hit) { if (this._card) this._later(); return; }
    clearTimeout(this._hide);
    if (this._card && this._card.name === hit.name) return;
    clearTimeout(this._show);
    this._show = setTimeout(() => this._openCard(hit), 260);
  }

  _later() { clearTimeout(this._show); clearTimeout(this._hide); this._hide = setTimeout(() => this._closeCard(), 260); }

  _clicked(event) {
    const hit = this._at(event);
    if (hit && !String(getSelection() || '')) this._openCard(hit);
  }

  _openCard({ name, range, box }) {
    this._closeCard();
    const card = el('div', 'card');
    card.setAttribute('role', 'dialog');
    card.setAttribute('aria-label', name.name);
    card.append(...this._nameCard(name));
    card.addEventListener('pointerenter', () => clearTimeout(this._hide));
    card.addEventListener('pointerleave', () => this._later());
    this._root.append(card);
    if (card.showPopover) { card.popover = 'manual'; card.showPopover(); } else card.style.zIndex = '2147483000';
    const size = card.getBoundingClientRect();
    const below = box.bottom + 6 + size.height <= innerHeight || box.top < size.height + 6;
    card.style.left = `${Math.max(8, Math.min(box.left - 8, innerWidth - size.width - 8))}px`;
    card.style.top = `${below ? box.bottom + 6 : box.top - size.height - 6}px`;
    this._card = { node: card, name };
    if (globalThis.Highlight && CSS_highlights()) CSS_highlights().set(HIGHLIGHT_ON, new Highlight(range));
  }

  _closeCard() {
    clearTimeout(this._show); clearTimeout(this._hide);
    if (!this._card) return;
    this._card.node.remove();
    this._card = null;
    CSS_highlights()?.delete(HIGHLIGHT_ON);
  }

  _nameCard(name) {
    const out = [el('h4', '', name.name)];
    if (name.line) out.push(el('p', '', name.line));
    if (name.facts?.length) out.push(this._facts(name.facts));
    const foot = el('div', 'foot');
    foot.append(press('act', this._t().open, () => this._go(name.uri, name.name)));
    for (const other of (name.uris || []).filter((u) => u.uri !== name.uri && u.app !== 'mopple').slice(0, 3)) {
      foot.append(press('act', other.app.charAt(0).toUpperCase() + other.app.slice(1), () => this._go(other.uri, other.title)));
    }
    out.push(foot);
    return out;
  }

  // Opens through the Hub, like the related items (the app relays it); a page may do it its own way.
  async _go(uri, title, locator = null) {
    this._closeCard();
    if (!this.dispatchEvent(new CustomEvent('hoard-known-open', { detail: { uri, title, locator }, bubbles: true, composed: true, cancelable: true }))) return;
    const base = this._endpoint().replace(/\/known$/, '/related/open');
    try {
      const res = await fetch(base, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-Hoard-Request': '1' },
        body: JSON.stringify({ uri, locator, start: true, title, origin: window.hoardGestures?.here?.(this) }) });
      if ((await res.json()).ok) return;
      const target = await (await fetch(`${base}?${new URLSearchParams({ uri, ...(locator ? { locator } : {}) })}`, { credentials: 'same-origin' })).json();
      if (/^https?:/i.test(String(target.url || ''))) window.open(target.url, '_blank', 'noopener');
    } catch { /* the Hub is closed: there is nowhere to open it */ }
  }

  _facts(facts) {
    const t = this._t(); const lang = this._lang();
    const list = el('dl', 'dl');
    for (const f of facts) {
      const dd = el('dd', '', f.inverse ? f.said || f.value : f.value);
      const since = day(f.since, lang);
      const was = (f.was || []).map((w) => w.value).filter(Boolean);
      const tail = [since && `${t.since} ${since}`, was.length && `${t.before} ${was.join(', ')}`].filter(Boolean).join(', ');
      if (tail) dd.append(' ', el('small', '', tail));
      list.append(el('dt', '', f.inverse ? '' : f.label), dd);
    }
    return list;
  }

  _section(name, cls, ...children) {
    const heading = el('h3', '', this._t()[name]);
    heading.id = `hk-${name}`;
    const box = el('section', cls, heading, ...children);
    box.setAttribute('aria-labelledby', heading.id);
    return box;
  }

  /** A list that shows `most` rows and the rest when asked. */
  _list(key, rows, most) {
    const t = this._t(); const all = this._open.has(key);
    const out = [el('ul', '', ...(all ? rows : rows.slice(0, most)).map((r) => el('li', '', r)))];
    if (rows.length > most) out.push(press('more', all ? t.less : t.more(rows.length - most), () => { if (all) this._open.delete(key); else this._open.add(key); this._render(); }));
    return out;
  }

  _place(ref) {
    const a = el('a', 'go', ref.title);
    a.href = '#';
    a.addEventListener('click', (e) => { e.preventDefault(); this._go(ref.uri, ref.title, ref.locator || null); });
    return a;
  }

  _render() {
    const t = this._t(); const lang = this._lang(); const d = this._data;
    const focused = this._root.activeElement?.dataset?.key;
    [...this._root.childNodes].forEach((n) => { if (n.nodeName !== 'STYLE' && n !== this._card?.node) n.remove(); });
    const out = [];
    if (d) {
      if (d.differs?.length) out.push(this._section('differs', 'differs', ...d.differs.map((row) => this._clash(row))));
      if (d.facts?.length) out.push(this._section('facts', '', this._facts(d.facts)));
      if (d.names?.length) {
        out.push(this._section('names', '', ...this._list('names', d.names.map((n) => {
          const open = this._open.has(`n:${n.uri}`);
          const head = press('go', n.name, () => { if (open) this._open.delete(`n:${n.uri}`); else this._open.add(`n:${n.uri}`); this._render(); });
          head.setAttribute('aria-expanded', String(open));
          head.dataset.key = `n:${n.uri}`;
          const line = el('div', '', el('b', '', head), n.line ? el('span', 'line', ` ${n.line}`) : '');
          if (open) { const [, , ...rest] = n.line ? this._nameCard(n) : [null, null, ...this._nameCard(n).slice(1)]; line.append(...rest); }
          return line;
        }), 5)));
      }
      if (d.ahead?.length) out.push(this._section('ahead', '', ...this._list('ahead', d.ahead.map((a) => el('div', 'row', this._place(a), el('small', '', day(a.date, lang)))), 3)));
      const links = (d.links || []).filter((r) => !this.seen?.has(r.uri));      // <hoard-related> says itself where the thing comes from
      if (links.length) {
        out.push(this._section(this.seen?.size ? 'linked' : 'links', '', ...this._list('links', links.map((r) => el('div', 'row', el('span', '', el('span', 'key', `${r.label} `), this._place(r)), el('small', '', day(r.when, lang)))), 5)));
      }
      if (d.mentions?.length && !this.hasAttribute('data-nested')) {
        out.push(this._section('mentions', '', ...this._list('mentions', d.mentions.map((m) => el('div', '', el('div', 'row', this._place(m), el('small', '', day(m.when, lang))), m.quote ? el('span', 'line', m.quote) : '')), 4)));
      }
    }
    const notes = this._noteBox(d);
    if (notes) out.push(notes);
    this.toggleAttribute('data-empty', !out.length);
    this._root.append(...out);
    if (focused) [...this._root.querySelectorAll('[data-key]')].find((n) => n.dataset.key === focused)?.focus({ preventScroll: true });
  }

  _clash(row) {
    const t = this._t(); const lang = this._lang();
    const uris = [this._subject(), ...row.there.map((r) => r.uri), ...(row.agree || []).map((r) => r.uri)].filter(Boolean);
    const settled = row.settled?.value;
    const same = (v) => String(v).toLowerCase() === String(settled || '').toLowerCase();
    const line = (value, where, source) => {
      const said = el('span', '', el('b', settled && !same(value) ? 'old' : '', value), ' ', where);
      const chosen = Boolean(settled && same(value));
      const pick = press('act', chosen ? t.settled : t.holds, async () => {
        const done = await this._post('/settle', { label: row.label, value, uris, source });
        if (!done.ok) { pick.textContent = t.failed; return; }
        row.settled = { value };
        this._render();
        this.dispatchEvent(new CustomEvent('hoard-known-settled', { detail: { label: row.label, value }, bubbles: true, composed: true }));
      });
      pick.setAttribute('aria-pressed', String(chosen));
      pick.setAttribute('aria-label', `${t.holds} ${value}`);
      return el('div', 'value', said, uris.length ? pick : '');
    };
    const box = el('div', 'clash', el('span', 'key', row.name));
    box.append(line(row.here.shown, el('small', '', t.here), this._subject()));
    const groups = new Map();
    for (const other of row.there) { const key = String(other.value); if (!groups.has(key)) groups.set(key, []); groups.get(key).push(other); }
    for (const rows of [...groups.values()].slice(0, 3)) {
      const first = rows[0];
      const where = el('small', '', this._place(first), `, ${day(first.when, lang)}${rows.length > 1 ? `, ${t.more(rows.length - 1)}` : ''}`);
      const said = line(first.shown, where, first.uri);
      said.title = first.quote;
      box.append(said);
    }
    return box;
  }

  _noteBox(d) {
    const t = this._t();
    const subject = this._subject();
    const rows = d?.notes || [];
    if (!rows.length && (!subject || !d)) return null;
    const box = rows.length ? this._section('notes', '', ...this._list('notes', rows.map((n) => el('div', '', press('go', n.text, () => this._go(n.uri, n.title)))), 4)) : el('section', '');
    if (!subject) return box;
    if (this._draft === null) {
      const add = press('add', t.note, () => { this._draft = ''; this._render(); this._root.querySelector('textarea')?.focus(); });
      add.dataset.key = 'add';
      box.append(add);
      return box;
    }
    const field = el('textarea');
    field.value = this._draft;
    field.setAttribute('aria-label', t.noteFor(this._title() || subject));
    field.dataset.key = 'draft';
    const say = el('output', '');
    const close = () => { this._draft = null; this._render(); this._root.querySelector('.add')?.focus(); };
    const save = async () => {
      const text = field.value.trim();
      if (!text) { close(); return; }
      const done = await this._post('/note', { uri: subject, text, about: this._title() });
      if (!done.ok) { say.textContent = t.failed; return; }
      this._data.notes = [{ uri: done.note?.uri || '', title: done.note?.title || text, text }, ...rows];
      close();
      this.dispatchEvent(new CustomEvent('hoard-known-noted', { detail: { uri: subject }, bubbles: true, composed: true }));
    };
    field.addEventListener('input', () => { this._draft = field.value; });
    field.addEventListener('keydown', (e) => {
      e.stopPropagation();
      if (e.key === 'Escape') close();
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) save();
    });
    box.append(field, el('div', 'foot', say, press('act', t.cancel, close), press('act', t.save, save)));
    return box;
  }
}

if (!customElements.get(TAG)) customElements.define(TAG, HoardKnown);
export { HoardKnown };
"""
