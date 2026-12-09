"""The ``<hoard-related>`` browser element («Related across the family») as one string: ``RELATED_JS``.

Served by :func:`hoard_link.fam_related.install_fastapi` at ``/api/family/related.js``. This text is canonical;
``js/hoard-commons/related.js`` is its byte-identical copy for the Node apps (``tests/commons/test_fam_related.py``
checks that both are equal: change one, copy it to the other). Read the header of the script for the attributes,
states and events.
"""

RELATED_JS = r"""// related.js — <hoard-related>: «Related across the family», the shared panel a detail view drops in to show what the
// other apps of the family know about the thing on screen (saved links, notes, meeting minutes, discoveries...).
// Plain browser JavaScript, no dependencies and no build. Served by Python apps at /api/family/related.js
// (hoard_link.fam_related.install_fastapi; the canonical text is hoard_link/related_element.py RELATED_JS, this file is
// its byte-identical copy) and by Node apps from server/hoard-commons/related.js (fam-related.js installRelated).
//
//   <script type="module" src="/api/family/related.js"></script>
//   <hoard-related uri="hoard://kafka/document/41" item-title="Lease renewal" text-from="#doc-body"></hoard-related>
//
// Attributes: uri (the item's URI in the memory, optional), item-title (the item's title; the older spelling title is
// still read when item-title is absent, but it is also HTML's global tooltip attribute), text-from (CSS selector of
// the element whose text gives the excerpt; only the first 1500 characters are read, and the server sends just a few
// words of them on),
// scope (a sphere name or a JSON object), endpoint (default /api/family/related), limit (1-20, default 6), lang
// (es | en; default the page's), private-label (the text shown on a private page instead of the default one).
// The page asks nothing while the element is off screen, cancels a question when the attributes change (also while
// the element is out of the document: it asks again once it is back), and never asks when the page, an ancestor or the
// element carries data-private (watched: adding or removing it later is followed without remounting the element).
// Public method: refresh() asks again now (when on screen), re-reading data-private.
// Each entry opens the exact place through <endpoint>/open (the app relays the hub's /api/open); the cancelable
// event "hoard-related-open" (detail: {url, exact, item}) lets a page open it its own way. "hoard-related-state"
// (detail: {state}) reports loading | ready | empty | unavailable | private | declined | idle. declined: the app's
// route refused this item on purpose ({ok: false, reason: "declined"}, or HTTP 403 / 404 / 409 / 410 / 451); the
// element then draws nothing (or the private-label when the page set one) and offers no retry. An app's icon is drawn
// only when the server sends one (it does not unless the app asks): otherwise the app's monogram. The panel is redrawn
// on every change and the keyboard focus stays on the same control (or the header when that control is gone).

const TAG = 'hoard-related';
const DEFAULT_ENDPOINT = '/api/family/related';
const EXCERPT_CHARS = 1500;
const COLLAPSE_KEY = 'hoard-related:collapsed';
const WATCHED = ['uri', 'item-title', 'title', 'text-from', 'scope', 'endpoint', 'limit', 'lang', 'private-label'];
// Attributes that only change what is drawn, not what is asked.
const DRAWN_ONLY = new Set(['lang', 'private-label']);
// Answers of the app's own route that mean «not for this item» rather than «the memory does not answer».
const DECLINED_STATUS = new Set([403, 404, 409, 410, 451]);

// One observer for every connected element: data-private added to or removed from the page, an ancestor or the
// element itself is followed at once (the filter keeps it to that one attribute).
const live = new Set();
let privacy = null;
function watchPrivacy(element) {
  live.add(element);
  if (privacy || typeof MutationObserver !== 'function') return;
  privacy = new MutationObserver(() => { for (const el of live) el._privacyChanged(); });
  privacy.observe(document.documentElement, { attributes: true, attributeFilter: ['data-private'], subtree: true });
}
function unwatchPrivacy(element) {
  live.delete(element);
  if (!live.size && privacy) { privacy.disconnect(); privacy = null; }
}

const TEXT = {
  es: {
    heading: 'Relacionado en la familia', loading: 'Buscando en las otras aplicaciones…',
    empty: 'Nada relacionado en otras aplicaciones', unavailable: 'La memoria de la familia no responde ahora.',
    retry: 'Reintentar', private: 'Página privada: no se consulta la memoria.', count: (n) => `${n}`,
    openFailed: 'No se pudo abrir ese elemento.', notExact: 'Abierto en su aplicación (no en el sitio exacto).',
    opening: 'Abriendo…', show: 'Mostrar', hide: 'Ocultar', from: (app) => `En ${app}`,
  },
  en: {
    heading: 'Related across the family', loading: 'Looking in the other apps…',
    empty: 'Nothing related in other apps', unavailable: 'The family memory is not answering right now.',
    retry: 'Retry', private: 'Private page: the memory is not asked.', count: (n) => `${n}`,
    openFailed: 'That item could not be opened.', notExact: 'Opened in its app (not at the exact place).',
    opening: 'Opening…', show: 'Show', hide: 'Hide', from: (app) => `In ${app}`,
  },
};

const CSS = `
:host { display: block; min-width: 0; max-width: 100%; box-sizing: border-box;
  --_bg: var(--hoard-surface, #1e2121); --_raised: var(--hoard-elevated, #282b2c); --_hover: var(--hoard-hover, #303334);
  --_line: var(--hoard-border, #3a3d3e); --_text: var(--hoard-text, #e1eaec); --_muted: var(--hoard-text-muted, #b4bcbe);
  --_dim: var(--hoard-text-dim, #9ba4a6); --_accent: var(--hoard-accent, #d5b575);
  --_soft: var(--hoard-accent-soft, rgba(213, 181, 117, 0.14)); --_radius: var(--hoard-radius-lg, 10px);
  --_font: var(--hoard-font-sans, system-ui, sans-serif); --_serif: var(--hoard-font-serif, Georgia, serif);
  color: var(--_text); font: 14px/1.45 var(--_font); }
:host([hidden]) { display: none; }
* { box-sizing: border-box; }
.box { background: var(--_bg); border: 1px solid var(--_line); border-radius: var(--_radius); min-width: 0; overflow: hidden; }
.head { display: flex; align-items: center; gap: 8px; width: 100%; min-height: 40px; padding: 8px 12px; border: 0;
  background: transparent; color: var(--_text); font: 600 13px/1.3 var(--_font); text-align: start; cursor: pointer; }
.head:hover { background: var(--_hover); }
.head:focus-visible, a:focus-visible, .retry:focus-visible { outline: 2px solid var(--_accent); outline-offset: -2px; }
.title { flex: 1 1 auto; min-width: 0; font-family: var(--_serif); letter-spacing: .01em; overflow-wrap: anywhere; }
.badge { flex: none; min-width: 20px; padding: 1px 7px; border-radius: 999px; background: var(--_soft); color: var(--_accent);
  font: 600 12px/18px var(--_font); text-align: center; }
.chev { flex: none; width: 10px; height: 10px; border-right: 2px solid var(--_dim); border-bottom: 2px solid var(--_dim);
  transform: rotate(45deg) translate(-2px, -2px); transition: transform .15s; }
.box[data-collapsed] .chev { transform: rotate(-45deg); }
.box[data-collapsed] .body { display: none; }
.body { border-top: 1px solid var(--_line); padding: 4px 0 6px; }
.note { margin: 0; padding: 8px 12px; color: var(--_dim); font-size: 13px; overflow-wrap: anywhere; }
.retry { margin: 0 12px 8px; height: 28px; padding: 0 10px; border: 1px solid var(--_line); border-radius: 6px;
  background: transparent; color: var(--_muted); font: 500 12px/1 var(--_font); cursor: pointer; }
.retry:hover { background: var(--_raised); color: var(--_text); }
.group { padding: 4px 0; min-width: 0; }
.app { display: flex; align-items: center; gap: 6px; margin: 0; padding: 6px 12px 2px; color: var(--_muted);
  font: 600 11px/1.3 var(--_font); letter-spacing: .06em; text-transform: uppercase; min-width: 0; }
.app span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.icon { flex: none; width: 16px; height: 16px; border-radius: 4px; object-fit: cover; }
.mono { flex: none; display: inline-grid; place-items: center; width: 16px; height: 16px; border-radius: 4px;
  background: var(--_soft); color: var(--_accent); font: 700 10px/1 var(--_font); letter-spacing: 0; }
ul { list-style: none; margin: 0; padding: 0; }
li { margin: 0; min-width: 0; }
a { display: block; padding: 6px 12px; color: inherit; text-decoration: none; min-width: 0; border-radius: 0; }
a:hover { background: var(--_hover); }
a[aria-busy="true"] { opacity: .65; }
.name { display: block; color: var(--_text); font-weight: 600; overflow-wrap: anywhere; }
.snip { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; margin-top: 1px;
  color: var(--_muted); font-size: 13px; overflow-wrap: anywhere; }
.snip mark { background: var(--_soft); color: var(--_text); border-radius: 2px; padding: 0 1px; }
.meta { display: block; margin-top: 2px; color: var(--_dim); font-size: 12px; }
.sk { padding: 8px 12px; }
.sk i { display: block; height: 10px; margin: 6px 0; border-radius: 4px; background: var(--_raised); animation: pulse 1.2s ease-in-out infinite; }
.sk i:nth-child(1) { width: 55%; } .sk i:nth-child(2) { width: 92%; } .sk i:nth-child(3) { width: 70%; }
@keyframes pulse { 50% { opacity: .45; } }
@media (prefers-reduced-motion: reduce) { .sk i { animation: none; } .chev { transition: none; } }
.live { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
.status { margin: 0; padding: 4px 12px 6px; color: var(--_dim); font-size: 12px; }
.status:empty { display: none; }
`;

let sheet = null;
function styles(root) {
  try {
    if (!sheet) { sheet = new CSSStyleSheet(); sheet.replaceSync(CSS); }
    root.adoptedStyleSheets = [sheet];
  } catch {
    const style = document.createElement('style');
    style.textContent = CSS;
    root.appendChild(style);
  }
}

const fold = (s) => String(s || '').normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase();
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
};

/** Text nodes and <mark>s for `text` with every occurrence of `terms` marked (compared without case or accents). */
export function highlight(text, terms) {
  const frag = document.createDocumentFragment();
  const source = String(text || '');
  const words = [...new Set((terms || []).map(fold).filter((t) => t.length >= 3))];
  if (!words.length) { frag.append(source); return frag; }
  // Folded character by character, keeping any character whose folded form has another length ("…" becomes "..."),
  // so every offset in the folded text is the same offset in the source.
  let folded = '';
  for (const ch of source) { const f = fold(ch); folded += f.length === ch.length ? f : ch; }
  const escape = (t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp(words.map(escape).join('|'), 'g');
  let last = 0;
  for (const m of folded.matchAll(re)) {
    if (m.index > last) frag.append(source.slice(last, m.index));
    frag.append(el('mark', '', source.slice(m.index, m.index + m[0].length)));
    last = m.index + m[0].length;
  }
  if (last < source.length) frag.append(source.slice(last));
  return frag;
}

/** "hace 3 días" / "3 days ago" for an ISO date, or "" when it cannot say. */
export function relativeTime(iso, lang = 'es', now = Date.now()) {
  const t = Date.parse(String(iso || ''));
  if (!Number.isFinite(t)) return '';
  const seconds = (t - now) / 1000;
  const steps = [[60, 'second'], [3600, 'minute'], [86400, 'hour'], [604800, 'day'], [2629800, 'week'],
    [31557600, 'month'], [Infinity, 'year']];
  const sizes = { second: 1, minute: 60, hour: 3600, day: 86400, week: 604800, month: 2629800, year: 31557600 };
  const unit = steps.find(([limit]) => Math.abs(seconds) < limit)[1];
  try {
    return new Intl.RelativeTimeFormat(lang, { numeric: 'auto' }).format(Math.round(seconds / sizes[unit]), unit);
  } catch {
    return String(iso).slice(0, 10);
  }
}

class HoardRelated extends HTMLElement {
  static get observedAttributes() { return WATCHED; }

  constructor() {
    super();
    this._root = this.attachShadow({ mode: 'open' });
    styles(this._root);
    this._state = 'idle';
    this._data = null;
    this._visible = false;
    this._stale = true;
    this._ctl = null;
    this._timer = 0;
    this._seq = 0;
    this._observer = null;
  }

  get state() { return this._state; }
  get data() { return this._data; }

  connectedCallback() {
    watchPrivacy(this);
    // Back in the document: a private page (or a page no longer private) is followed at once.
    if (this._private() !== (this._state === 'private')) this._stale = true;
    if (this._private() && this._state !== 'private') this._setState('private');
    else this._render();
    if (typeof IntersectionObserver === 'function') {
      this._observer = new IntersectionObserver((entries) => {
        this._visible = entries.some((e) => e.isIntersecting);
        if (this._visible && this._stale) this._schedule();
      }, { rootMargin: '120px' });
      this._observer.observe(this);
    } else {
      this._visible = true;
      this._schedule();
    }
  }

  disconnectedCallback() {
    if (this._observer) this._observer.disconnect();
    this._observer = null;
    unwatchPrivacy(this);
    // A question cut short (or about to be asked) is asked again once the element is back.
    if (this._state === 'loading' || this._ctl) this._stale = true;
    this._cancel();
    this._visible = false;
  }

  attributeChangedCallback(name, before, after) {
    if (before === after) return;
    if (DRAWN_ONLY.has(name)) {
      if (this.isConnected) this._render();
      if (name === 'private-label') return;
    }
    this._cancel();
    this._stale = true;           // also while out of the document: the next connection asks again
    if (this.isConnected && this._visible) this._schedule();
  }

  /** Public: ask again now (when on screen), dropping what is shown and re-reading data-private. */
  refresh() {
    this._cancel();
    this._stale = true;
    if (this._private()) { this._setState('private'); return; }
    if (this._visible) this._schedule(0);
  }

  /** data-private was added or removed somewhere: follow it without waiting for a new question. */
  _privacyChanged() {
    const now = this._private();
    if (now === (this._state === 'private')) return;
    this._cancel();
    this._stale = true;
    if (now) this._setState('private');
    else if (this._visible) this._schedule(0);
    else this._setState('idle');
  }

  _lang() {
    const raw = this.getAttribute('lang') || document.documentElement.lang || navigator.language || 'es';
    return String(raw).slice(0, 2).toLowerCase() === 'en' ? 'en' : 'es';
  }

  _t() { return TEXT[this._lang()]; }

  _private() {
    return this.closest('[data-private]') !== null || document.documentElement.hasAttribute('data-private')
      || (document.body && document.body.hasAttribute('data-private'));
  }

  _endpoint() { return this.getAttribute('endpoint') || DEFAULT_ENDPOINT; }

  /** The item's title: item-title, else the older title attribute. */
  _itemTitle() {
    const named = this.getAttribute('item-title');
    return (named !== null ? named : this.getAttribute('title') || '').trim();
  }

  _excerpt() {
    const selector = this.getAttribute('text-from');
    if (!selector) return '';
    let node = null;
    try { node = document.querySelector(selector); } catch { node = null; }
    return node ? String(node.innerText || node.textContent || '').replace(/\s+/g, ' ').trim().slice(0, EXCERPT_CHARS) : '';
  }

  _cancel() {
    clearTimeout(this._timer);
    this._seq += 1;
    if (this._ctl) this._ctl.abort();
    this._ctl = null;
  }

  _schedule(delay = 40) {
    clearTimeout(this._timer);
    this._timer = setTimeout(() => this._load(), delay);
  }

  _setState(state, data = null) {
    this._state = state;
    this._data = data;
    this._render();
    this.dispatchEvent(new CustomEvent('hoard-related-state', { detail: { state }, bubbles: true, composed: true }));
  }

  async _load() {
    this._stale = false;
    if (this._private()) { this._setState('private'); return; }
    const title = this._itemTitle();
    const uri = (this.getAttribute('uri') || '').trim();
    const text = this._excerpt();
    if (!title && !text && !uri) { this._setState('idle'); return; }
    const seq = ++this._seq;
    const ctl = new AbortController();
    this._ctl = ctl;
    this._setState('loading');
    const params = new URLSearchParams();
    if (uri) params.set('uri', uri);
    if (title) params.set('title', title);
    if (text) params.set('text', text);
    const scope = this.getAttribute('scope');
    if (scope) params.set('scope', scope);
    const limit = Number(this.getAttribute('limit'));
    if (Number.isFinite(limit) && limit > 0) params.set('limit', String(Math.min(20, Math.round(limit))));
    let body = null;
    try {
      const res = await fetch(`${this._endpoint()}?${params}`, {
        signal: ctl.signal, credentials: 'same-origin', headers: { Accept: 'application/json', 'X-Hoard-Request': '1' } });
      // The app said no on purpose (its route answers {ok: false, reason: "declined"}, or 403 / 404 / 409 / 410 / 451):
      // that is not a memory that does not answer, so nothing is offered to retry.
      if (DECLINED_STATUS.has(res.status)) body = { ok: false, reason: 'declined' };
      else body = res.ok ? await res.json() : null;
    } catch (err) {
      if (ctl.signal.aborted || seq !== this._seq) return;
      body = null;
    }
    if (seq !== this._seq) return;
    this._ctl = null;
    if (body && body.ok === false && body.reason === 'declined') { this._setState('declined', body); return; }
    if (!body || body.ok !== true) { this._setState('unavailable', body); return; }
    this._setState(Array.isArray(body.items) && body.items.length ? 'ready' : 'empty', body);
  }

  _collapsed() {
    try { return localStorage.getItem(COLLAPSE_KEY) === '1'; } catch { return false; }
  }

  _toggle() {
    const box = this._root.querySelector('.box');
    const collapsed = !box.hasAttribute('data-collapsed');
    try { localStorage.setItem(COLLAPSE_KEY, collapsed ? '1' : '0'); } catch { /* private mode */ }
    box.toggleAttribute('data-collapsed', collapsed);
    this._root.querySelector('.head').setAttribute('aria-expanded', String(!collapsed));
  }

  _render() {
    const t = this._t();
    const root = this._root;
    // The panel is drawn anew on every change: the focus goes back to the same control (the header, Retry, the same
    // entry), or to the header when that control is gone, so a keyboard user never lands on the page's body.
    const focused = root.activeElement;
    const focusKey = focused && focused.dataset ? focused.dataset.focusKey || 'head' : null;
    [...root.childNodes].forEach((n) => { if (n.nodeName !== 'STYLE') n.remove(); });
    const label = (this.getAttribute('private-label') || '').trim();
    // Declined by the app: nothing at all, or the page's private-label when it set one.
    if (this._state === 'declined' && !label) { this._restoreFocus(focusKey); return; }
    const box = el('section', 'box');
    box.setAttribute('aria-labelledby', 'hr-title');
    box.setAttribute('title', '');            // keeps the host's title attribute from becoming a tooltip
    box.lang = this._lang();
    const collapsed = this._collapsed();
    if (collapsed) box.setAttribute('data-collapsed', '');
    const head = el('button', 'head');
    head.type = 'button';
    head.dataset.focusKey = 'head';
    head.setAttribute('aria-expanded', String(!collapsed));
    head.setAttribute('aria-controls', 'hr-body');
    const title = el('span', 'title', t.heading);
    title.id = 'hr-title';
    head.append(title);
    const items = this._state === 'ready' && this._data ? this._data.items : [];
    if (items.length) {
      const badge = el('span', 'badge', t.count(items.length));
      badge.setAttribute('aria-hidden', 'true');
      head.append(badge);
    }
    head.append(el('span', 'chev'));
    head.addEventListener('click', () => this._toggle());
    const body = el('div', 'body');
    body.id = 'hr-body';
    const live = el('p', 'live');
    live.setAttribute('aria-live', 'polite');
    if (this._state === 'loading') {
      body.setAttribute('aria-busy', 'true');
      const sk = el('div', 'sk');
      sk.setAttribute('aria-hidden', 'true');
      sk.append(el('i'), el('i'), el('i'));
      body.append(sk, sk.cloneNode(true));
      live.textContent = t.loading;
    } else if (this._state === 'empty') {
      body.append(el('p', 'note', t.empty));
    } else if (this._state === 'unavailable') {
      body.append(el('p', 'note', t.unavailable));
      const retry = el('button', 'retry', t.retry);
      retry.type = 'button';
      retry.dataset.focusKey = 'retry';
      retry.addEventListener('click', () => this.refresh());
      body.append(retry);
    } else if (this._state === 'private' || this._state === 'declined') {
      body.append(el('p', 'note', label || t.private));
    } else if (this._state === 'ready') {
      body.append(...this._groups(items));
      live.textContent = `${t.heading}: ${items.length}`;
    } else {
      body.append(el('p', 'note', t.empty));
    }
    const status = el('p', 'status');
    status.setAttribute('role', 'status');
    body.append(status);
    box.append(head, body, live);
    root.append(box);
    this._restoreFocus(focusKey);
  }

  _restoreFocus(key) {
    if (!key) return;
    const controls = [...this._root.querySelectorAll('[data-focus-key]')];
    const target = controls.find((node) => node.dataset.focusKey === key)
      || controls.find((node) => node.dataset.focusKey === 'head');
    if (target) target.focus({ preventScroll: true });
  }

  _groups(items) {
    const t = this._t();
    const apps = new Map(((this._data && this._data.apps) || []).map((a) => [a.app, a]));
    const terms = (this._data && this._data.terms) || [];
    const byApp = new Map();
    for (const item of items) {
      if (!byApp.has(item.app)) byApp.set(item.app, []);
      byApp.get(item.app).push(item);
    }
    const out = [];
    let n = 0;
    for (const [app, list] of byApp) {
      const info = apps.get(app) || { app, name: app };
      const name = info.name || app;
      const group = el('div', 'group');
      const heading = el('h3', 'app');
      const headingId = `hr-app-${n++}`;
      heading.id = headingId;
      const mono = el('span', 'mono', name.slice(0, 1).toUpperCase());
      mono.setAttribute('aria-hidden', 'true');
      if (info.icon) {
        const img = el('img', 'icon');
        img.alt = '';
        img.decoding = 'async';
        img.loading = 'lazy';
        img.referrerPolicy = 'no-referrer';
        img.addEventListener('error', () => img.replaceWith(mono), { once: true });
        img.src = info.icon;
        heading.append(img);
      } else {
        heading.append(mono);
      }
      heading.append(el('span', '', name));
      const ul = el('ul');
      ul.setAttribute('aria-labelledby', headingId);
      for (const item of list) {
        const li = el('li');
        const a = el('a');
        a.href = info.url || '#';
        a.dataset.uri = item.uri;
        a.dataset.focusKey = 'item:' + item.uri;
        a.setAttribute('aria-label', `${item.title} — ${t.from(name)}`);
        a.append(el('span', 'name', item.title));
        if (item.snippet) {
          const snip = el('span', 'snip');
          snip.append(highlight(item.snippet, terms));
          a.append(snip);
        }
        const when = relativeTime(item.when, this._lang());
        if (when) {
          const meta = el('time', 'meta', when);
          meta.dateTime = item.when;
          a.append(meta);
        }
        a.addEventListener('click', (event) => {
          if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          this._open(item, a);
        });
        a.addEventListener('keydown', (event) => this._keys(event, a));
        li.append(a);
        ul.append(li);
      }
      group.append(heading, ul);
      out.push(group);
    }
    return out;
  }

  _keys(event, link) {
    const links = [...this._root.querySelectorAll('.group a')];
    const at = links.indexOf(link);
    let next = -1;
    if (event.key === 'ArrowDown') next = Math.min(links.length - 1, at + 1);
    else if (event.key === 'ArrowUp') next = Math.max(0, at - 1);
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = links.length - 1;
    if (next < 0) return;
    event.preventDefault();
    links[next].focus();
  }

  _say(text) {
    const status = this._root.querySelector('.status');
    if (status) status.textContent = text;
  }

  async _open(item, link) {
    const t = this._t();
    link.setAttribute('aria-busy', 'true');
    this._say(t.opening);
    let target = null;
    try {
      const params = new URLSearchParams({ uri: item.uri });
      if (item.locator) params.set('locator', item.locator);
      const res = await fetch(`${this._endpoint()}/open?${params}`, {
        credentials: 'same-origin', headers: { Accept: 'application/json', 'X-Hoard-Request': '1' } });
      const body = res.ok ? await res.json() : null;
      if (body && body.ok && /^https?:\/\//i.test(String(body.url || ''))) target = { url: body.url, exact: !!body.exact };
    } catch { target = null; }
    if (!target) {
      const href = link.getAttribute('href');
      if (href && href !== '#') target = { url: link.href, exact: false };
    }
    link.removeAttribute('aria-busy');
    if (!target) { this._say(t.openFailed); return; }
    this._say(target.exact ? '' : t.notExact);
    const event = new CustomEvent('hoard-related-open', {
      detail: { url: target.url, exact: target.exact, item }, bubbles: true, composed: true, cancelable: true });
    if (this.dispatchEvent(event)) window.open(target.url, '_blank', 'noopener');
  }
}

if (!customElements.get(TAG)) customElements.define(TAG, HoardRelated);

export { HoardRelated };
"""
