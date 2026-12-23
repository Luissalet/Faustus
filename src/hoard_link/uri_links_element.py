"""The «family links» browser script as one string: ``URI_LINKS_JS``.

Served by :func:`hoard_link.fam_open.install_fastapi` at ``/api/family/uri-links.js``. This text is canonical;
``js/hoard-commons/uri-links.js`` is its byte-identical copy for the Node apps (``scripts/sync_vendored.py`` writes it,
and ``tests/commons/test_fam_open.py`` checks that both are equal). It defines ``hoardLinks.enhance(root, options)``
(also ``window.hoardLinks``) and the ``<hoard-links>`` element; read the header of the script for the options, events
and behaviour.
"""

URI_LINKS_JS = r"""// uri-links.js — «family links»: turns every hoard://<app>/<type>/<id> written in a page (assistant answers, notes,
// minutes, descriptions...) into a compact link «app · title» that opens the exact place in the app that owns it.
// Plain browser JavaScript, no dependencies and no build. Served by Python apps at /api/family/uri-links.js
// (hoard_link.fam_open.install_fastapi; the canonical text is hoard_link/uri_links_element.py URI_LINKS_JS, this file is
// its byte-identical copy) and by Node apps from server/hoard-commons/uri-links.js (fam-open.js installOpen).
//
//   <script type="module" src="/api/family/uri-links.js"></script>
//   <hoard-links>Text, Markdown output or a whole chat with hoard://kafka/document/41#page:3 inside</hoard-links>
//   or, from code:  const handle = hoardLinks.enhance(element, { lang: 'es' });   // window.hoardLinks, or import it
//   (an open shadow root works too: hoardLinks.enhance(widget.shadowRoot); the style is added inside it)
//
// enhance(root, options) converts the URIs in the text under root and keeps doing it for what is added later (a
// MutationObserver; text that grows while it streams is linked once it settles, so a URI is never cut in half; the
// text after a link stays in the original text node, so a renderer that keeps appending to that node can go on). It
// never touches code (code, pre, kbd, samp), editable fields (input, textarea, select, contenteditable), other links,
// buttons, scripts or anything under [data-hoard-links="off"]; data-hoard-links="on" on such an element (a <pre> that
// holds prose, say) opts it back in, though not what is nested deeper. Anchors already written as <a href="hoard://..."> get
// the same behaviour. Calling it again on the same root returns the same handle (idempotent): handle.refresh() scans
// again, handle.disconnect() stops watching (the links stay). Options (also attributes of <hoard-links>): endpoint
// (default /api/family/open), lang (es | en; default the closest lang attribute), describe (false: never ask titles),
// settle-ms / settleMs (how long a growing text must stay still before its last URI is linked; default 400),
// fallback ('tab': when the hub cannot show the app's window, open the address in a new tab; 'none').
//
// A link shows the app and the type (and the id) at once; its title is asked lazily (<endpoint>/describe) when it
// comes on screen, once per URI for the whole page. Activating it (click, Enter) resolves the exact place
// (GET <endpoint>), fires the cancelable event "hoard-link-open" (detail: {uri, locator, url, exact, app, appName,
// action, note}; preventDefault() to open it your own way) and asks the app's server to open it in the app's usual
// window (POST <endpoint>). Without a deep link the app's home opens and a discreet notice says so; a stopped app is
// started only after the person confirms; Ctrl/Cmd+click opens the address in a browser tab. Right click, the menu key
// or Shift+F10 open a small menu (Open, Copy link). Copying a selection gives the original URIs, not the labels.
// Only text is ever inserted (no HTML from the answer), and only http(s) addresses on this machine (or this page's
// host) are opened.

const VERSION = '1';
const TAG = 'hoard-links';
const DEFAULT_ENDPOINT = '/api/family/open';
const MAX_URI = 2048;
const DESCRIBE_CONCURRENCY = 4;
const RETRY_MS = 30000;
const STYLE_ID = 'hoard-uri-links-style';
const SEG = "[^\\s/#<>\"'`()\\[\\]{}|\\\\^«»“”]+";
const SOURCE = `(?<![A-Za-z0-9_.+-])hoard://([a-z0-9][a-z0-9_-]{0,63})/(${SEG}(?:/${SEG})+)(?:#([^\\s<>"'\`()\\[\\]{}|\\\\^«»“”]*))?`;
const TRAILING = /[.,;:!?…*~]+$/;
const SKIP = 'code,pre,kbd,samp,script,style,textarea,input,select,option,button,svg,math,noscript,template,iframe,' +
  'a,[contenteditable]:not([contenteditable="false"]),[data-hoard-links="off"],.hoard-uri,.hoard-uri-ui';

const TEXT = {
  es: {
    opening: 'Abriendo…', open: 'Abrir', copy: 'Copiar enlace', copied: 'Enlace copiado.',
    copyFailed: 'No se pudo copiar el enlace.', failed: 'No se pudo abrir el enlace.',
    notExact: (app) => `Sin enlace exacto: se abrió la portada de ${app}.`,
    unavailable: (app) => `${app} está parada y no se puede arrancar desde aquí.`,
    startQ: (app) => `${app} está parada. ¿Arrancarla y abrir el elemento?`,
    start: 'Arrancar y abrir', cancel: 'Cancelar', starting: (app) => `Arrancando ${app}…`,
    notLocal: 'La dirección no es de este equipo: no se abre.', inTab: 'Abierto en una pestaña.',
    hint: 'Abrir en su app', menu: 'Enlace de la familia',
  },
  en: {
    opening: 'Opening…', open: 'Open', copy: 'Copy link', copied: 'Link copied.',
    copyFailed: 'The link could not be copied.', failed: 'The link could not be opened.',
    notExact: (app) => `No exact link: ${app} opened on its home page.`,
    unavailable: (app) => `${app} is stopped and cannot be started from here.`,
    startQ: (app) => `${app} is stopped. Start it and open the item?`,
    start: 'Start and open', cancel: 'Cancel', starting: (app) => `Starting ${app}…`,
    notLocal: 'The address is not on this computer: not opened.', inTab: 'Opened in a tab.',
    hint: 'Open in its app', menu: 'Family link',
  },
};

const STYLE = `
.hoard-uri{display:inline;padding:0 .3em;border-radius:var(--hoard-radius-sm,4px);text-decoration:none;font:inherit;
  line-height:inherit;color:var(--hoard-accent,#1f63b8);background:var(--hoard-accent-soft,rgba(31,99,184,.08));
  border:1px solid var(--hoard-accent-line,rgba(31,99,184,.32));overflow-wrap:anywhere;cursor:pointer}
.hoard-uri:hover{border-color:var(--hoard-accent,#1f63b8)}
.hoard-uri:focus-visible{outline:2px solid var(--hoard-accent,#1f63b8);outline-offset:2px}
.hoard-uri[aria-busy="true"]{opacity:.65;cursor:progress}
.hoard-uri .hu-app{font-weight:600}
.hoard-uri .hu-sep,.hoard-uri .hu-loc{opacity:.72}
.hoard-uri[data-state="unknown"] .hu-title{font-style:italic}
.hoard-uri-ui{position:fixed;z-index:2147483000;font:13px/1.4 var(--hoard-font-sans,system-ui,sans-serif);
  color:var(--hoard-text,#1d2327);background:var(--hoard-elevated,#fff);border:1px solid var(--hoard-border,#c9d1d6);
  border-radius:var(--hoard-radius,8px);box-shadow:var(--hoard-shadow,0 6px 24px rgba(0,0,0,.18))}
.hoard-uri-ui[hidden]{display:none}
.hoard-uri-toast{left:50%;bottom:16px;transform:translateX(-50%);max-width:min(92vw,520px);padding:8px 12px}
.hoard-uri-menu{min-width:160px;padding:4px;margin:0;list-style:none}
.hoard-uri-menu [role="menuitem"]{display:block;width:100%;height:auto;padding:6px 10px;border:0;border-radius:6px;
  text-align:left;font:inherit;color:inherit;background:transparent;cursor:pointer}
.hoard-uri-menu [role="menuitem"]:hover,.hoard-uri-menu [role="menuitem"]:focus{background:var(--hoard-accent-soft,rgba(31,99,184,.12));outline:none}
.hoard-uri-menu [role="menuitem"]:focus-visible{outline:2px solid var(--hoard-accent,#1f63b8);outline-offset:-2px}
.hoard-uri-ask{padding:12px;max-width:min(92vw,360px)}
.hoard-uri-ask p{margin:0 0 10px}
.hoard-uri-ask .row{display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap}
.hoard-uri-ask button{height:auto;padding:6px 12px;font:inherit;border-radius:6px;cursor:pointer;color:inherit;
  border:1px solid var(--hoard-border,#c9d1d6);background:transparent}
.hoard-uri-ask button.primary{background:var(--hoard-accent,#1f63b8);border-color:var(--hoard-accent,#1f63b8);
  color:var(--hoard-accent-ink,#fff)}
.hoard-uri-ask button:focus-visible{outline:2px solid var(--hoard-accent,#1f63b8);outline-offset:2px}
@media (prefers-color-scheme:dark){
  .hoard-uri{color:var(--hoard-accent,#8ab8f0);background:var(--hoard-accent-soft,rgba(138,184,240,.12));
    border-color:var(--hoard-accent-line,rgba(138,184,240,.38))}
  .hoard-uri-ui{color:var(--hoard-text,#e1eaec);background:var(--hoard-elevated,#282b2c);border-color:var(--hoard-border,#3a4447)}
  .hoard-uri-ask button.primary{background:var(--hoard-accent,#8ab8f0);border-color:var(--hoard-accent,#8ab8f0);color:var(--hoard-accent-ink,#111)}
}
`;

// ---------------------------------------------------------------------------------------------------------------------
// finding URIs
// ---------------------------------------------------------------------------------------------------------------------

/** Every family URI in `text`: [{uri, locator, start, end}] (uri without its #fragment; locator decoded or null). */
function find(text) {
  const out = [];
  const value = String(text ?? '');
  if (value.indexOf('hoard://') < 0) return out;
  const re = new RegExp(SOURCE, 'g');
  let m;
  while ((m = re.exec(value))) {
    let raw = m[0];
    const trimmed = raw.replace(TRAILING, '');
    raw = trimmed.endsWith('#') ? trimmed.slice(0, -1) : trimmed;
    if (raw.length > MAX_URI) continue;
    const hash = raw.indexOf('#');
    const uri = hash < 0 ? raw : raw.slice(0, hash);
    if (!/^hoard:\/\/[a-z0-9][a-z0-9_-]{0,63}\/[^/]+\/./.test(uri)) continue;
    let locator = null;
    if (hash >= 0 && hash < raw.length - 1) {
      try { locator = decodeURIComponent(raw.slice(hash + 1)); } catch { locator = raw.slice(hash + 1); }
    }
    out.push({ uri, locator, start: m.index, end: m.index + raw.length });
  }
  return out;
}

/** {app, kind, id} of a family URI (decoded; id is the rest after the type). */
function parts(uri) {
  const body = String(uri).slice('hoard://'.length);
  const [app, kind, ...rest] = body.split('/');
  const dec = (s) => { try { return decodeURIComponent(s); } catch { return s; } };
  return { app, kind: dec(kind || ''), id: dec(rest.join('/')) };
}

// ---------------------------------------------------------------------------------------------------------------------
// shared page state: titles, the notice, the copy handler
// ---------------------------------------------------------------------------------------------------------------------

const described = new Map();        // endpoint + uri -> Promise<answer|null>
const resolved = new Map();         // endpoint + uri -> answer ({} when unknown), once it came back
const describeQueue = [];
let describeRunning = 0;
const handles = new WeakMap();      // root -> handle
const live = new Set();             // handles still watching
let copyInstalled = false;
let toastEl = null;
let toastTimer = 0;
let popup = null;

function langOf(node, wanted) {
  const value = String(wanted || (node && node.closest && node.closest('[lang]') && node.closest('[lang]').getAttribute('lang'))
    || document.documentElement.lang || navigator.language || 'en').toLowerCase();
  return value.startsWith('es') ? 'es' : 'en';
}

function shortApp(name) {
  return String(name || '').replace(/[’']s Hoard$/i, '').replace(/ Hoard$/i, '').trim();
}

function ensureStyle(root) {
  const host = root && root.getRootNode ? root.getRootNode() : document;
  if (host instanceof ShadowRoot && !host.getElementById(STYLE_ID)) {
    const inner = document.createElement('style');
    inner.id = STYLE_ID;
    inner.textContent = STYLE;
    host.appendChild(inner);
  }
  if (document.getElementById(STYLE_ID)) return;            // the notice and menus live in the document itself
  const style = document.createElement('style');
  style.id = STYLE_ID;
  style.textContent = STYLE;
  (document.head || document.documentElement).appendChild(style);
}

function notice(message, lang) {
  if (!toastEl || !toastEl.isConnected) {
    toastEl = document.createElement('div');
    toastEl.className = 'hoard-uri-ui hoard-uri-toast';
    toastEl.setAttribute('role', 'status');
    toastEl.setAttribute('aria-live', 'polite');
    toastEl.hidden = true;
    (document.body || document.documentElement).appendChild(toastEl);
  }
  clearTimeout(toastTimer);
  if (!message) { toastEl.hidden = true; toastEl.textContent = ''; return; }
  toastEl.lang = lang || '';
  toastEl.textContent = message;
  toastEl.hidden = false;
  toastTimer = setTimeout(() => { if (toastEl) { toastEl.hidden = true; toastEl.textContent = ''; } }, 4500);
}

function installCopy() {
  if (copyInstalled) return;
  copyInstalled = true;
  document.addEventListener('copy', (event) => {
    const sel = document.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount || !event.clipboardData) return;
    const holder = document.createElement('div');
    let found = false;
    for (let i = 0; i < sel.rangeCount; i += 1) {
      const range = sel.getRangeAt(i);
      const start = range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement;
      const end = range.endContainer.nodeType === 1 ? range.endContainer : range.endContainer.parentElement;
      const frag = range.cloneContents();
      // a selection inside one link clones only its text: put the link back around it
      const inside = start && start.closest && start.closest('.hoard-uri');
      if (inside && inside === (end && end.closest && end.closest('.hoard-uri'))) {
        holder.appendChild(document.createTextNode(fullUri(inside)));
        found = true;
        continue;
      }
      holder.appendChild(frag);
    }
    for (const a of holder.querySelectorAll('.hoard-uri')) {
      found = true;
      a.replaceWith(document.createTextNode(fullUri(a)));
    }
    if (!found) return;
    event.clipboardData.setData('text/plain', holder.textContent);
    event.clipboardData.setData('text/html', holder.innerHTML);
    event.preventDefault();
  });
}

function fullUri(a) {
  const uri = a.getAttribute('data-hoard-uri') || '';
  const loc = a.getAttribute('data-hoard-locator');
  return loc ? `${uri}#${loc}` : uri;
}

async function writeClipboard(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch { /* fall back below */ }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { ok = false; }
  area.remove();
  return ok;
}

function isLocalUrl(url) {
  try {
    const u = new URL(url);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
    const host = u.hostname.replace(/^\[|\]$/g, '').toLowerCase();
    return host === 'localhost' || host === '::1' || /^127\./.test(host) || host === location.hostname.replace(/^\[|\]$/g, '').toLowerCase();
  } catch { return false; }
}

function pump() {
  while (describeRunning < DESCRIBE_CONCURRENCY && describeQueue.length) {
    const job = describeQueue.shift();
    describeRunning += 1;
    fetch(`${job.endpoint}/describe?uri=${encodeURIComponent(job.uri)}`, {
      credentials: 'same-origin', headers: { Accept: 'application/json', 'X-Hoard-Request': '1' } })
      .then((res) => (res.ok ? res.json() : null))
      .catch(() => null)
      .then((body) => {
        const key = job.endpoint + ' ' + job.uri;
        if (body && body.ok) resolved.set(key, body);
        else setTimeout(() => described.delete(key), RETRY_MS);   // a failure is asked again later, not forever
        job.resolve(body && body.ok ? body : null);
      })
      .finally(() => { describeRunning -= 1; pump(); });
  }
}

function describeUri(endpoint, uri) {
  const key = endpoint + ' ' + uri;
  if (!described.has(key)) {
    described.set(key, new Promise((resolve) => { describeQueue.push({ endpoint, uri, resolve }); pump(); }));
  }
  return described.get(key);
}

function closePopup(restore = true) {
  if (!popup) return;
  const { el, back } = popup;
  popup = null;
  el.remove();
  if (restore && back && back.isConnected) back.focus();
}

function place(el, anchor) {
  const r = anchor.getBoundingClientRect();
  el.style.visibility = 'hidden';
  el.hidden = false;
  const w = el.offsetWidth; const h = el.offsetHeight;
  let left = Math.min(Math.max(8, r.left), window.innerWidth - w - 8);
  let top = r.bottom + 6;
  if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
  left = Math.max(8, left);
  el.style.left = `${left}px`;
  el.style.top = `${top}px`;
  el.style.visibility = '';
}

// ---------------------------------------------------------------------------------------------------------------------
// one enhanced root
// ---------------------------------------------------------------------------------------------------------------------

class Handle {
  constructor(root, options) {
    this.root = root;
    this.options = {};
    this.pending = new Set();
    this.waiting = new Map();          // growing text node -> timer
    this.timer = 0;
    this.observer = null;
    this.seen = null;
    this.configure(options);
    ensureStyle(root);
    installCopy();
    this._onClick = (e) => this.click(e);
    this._onMenu = (e) => this.menu(e);
    this._onAux = (e) => { const a = e.button === 1 ? this.target(e) : null; if (a && !e.defaultPrevented) { e.preventDefault(); this.open(a, { tab: true }); } };
    root.addEventListener('click', this._onClick);
    root.addEventListener('auxclick', this._onAux);
    root.addEventListener('contextmenu', this._onMenu);
    if ('IntersectionObserver' in window) {
      this.seen = new IntersectionObserver((entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) { this.seen.unobserve(entry.target); this.title(entry.target); }
        }
      }, { rootMargin: '200px 0px' });
    }
    this.scan(root);
    if (this.options.observe !== false) this.watch();
    live.add(this);
  }

  configure(options = {}) {
    const o = { ...this.options, ...options };
    o.endpoint = String(o.endpoint || DEFAULT_ENDPOINT).replace(/\/+$/, '');
    o.settleMs = Math.max(0, Number(o.settleMs ?? o['settle-ms'] ?? 400) || 0);
    o.fallback = o.fallback === 'none' ? 'none' : 'tab';
    o.describe = o.describe !== false && o.describe !== 'false';
    this.options = o;
  }

  t() { return TEXT[langOf(this.root, this.options.lang)]; }

  watch() {
    if (this.observer) return;
    this.observer = new MutationObserver((records) => {
      for (const r of records) {
        if (r.type === 'characterData') this.pending.add(r.target);
        else for (const n of r.addedNodes) this.pending.add(n);
      }
      if (!this.timer) this.timer = setTimeout(() => this.flush(), 16);
    });
    this.observer.observe(this.root, { childList: true, subtree: true, characterData: true });
  }

  flush() {
    this.timer = 0;
    const nodes = [...this.pending];
    this.pending.clear();
    for (const node of nodes) {
      if (!node.isConnected || !this.root.contains(node)) continue;
      this.scan(node, true);
    }
    if (this.observer) this.observer.takeRecords();   // our own changes
  }

  refresh() { this.scan(this.root); if (this.observer) this.observer.takeRecords(); }

  disconnect() {
    if (this.observer) this.observer.disconnect();
    this.observer = null;
    if (this.seen) this.seen.disconnect();
    clearTimeout(this.timer);
    this.timer = 0;
    for (const t of this.waiting.values()) clearTimeout(t);
    this.waiting.clear();
    this.root.removeEventListener('click', this._onClick);
    this.root.removeEventListener('contextmenu', this._onMenu);
    this.root.removeEventListener('auxclick', this._onAux);
    handles.delete(this.root);
    live.delete(this);
  }

  skipped(el) {
    if (!el || !el.closest) return true;
    const hit = el.closest(SKIP);
    if (!hit) return false;
    const on = el.closest('[data-hoard-links="on"]');       // a page may opt a <pre> (or code) in on purpose
    return !(on && hit.contains(on));
  }

  scan(node, fresh = false) {
    if (node.nodeType === 3) { this.text(node, fresh); return; }
    if (node.nodeType !== 1 && node.nodeType !== 11) return;
    if (node.nodeType === 1) {
      if (node.matches('a[href^="hoard://"]') && !node.classList.contains('hoard-uri')) { this.adopt(node); return; }
      if (this.skipped(node)) return;
    }
    if (node.querySelectorAll) for (const a of node.querySelectorAll('a[href^="hoard://"]:not(.hoard-uri)')) this.adopt(a);
    if ((node.textContent || '').indexOf('hoard://') < 0) return;
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT, {
      acceptNode: (t) => (t.data.indexOf('hoard://') < 0 || this.skipped(t.parentElement)
        ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
    });
    const texts = [];
    for (let t = walker.nextNode(); t; t = walker.nextNode()) texts.push(t);
    for (const t of texts) this.text(t, fresh);
  }

  text(node, fresh) {
    if (!node.isConnected || node.data.indexOf('hoard://') < 0 || this.skipped(node.parentElement)) return;
    const found = find(node.data);
    if (!found.length) return;
    // a URI that ends the text of a node still growing (a streamed answer) waits until the node is still
    let usable = found;
    const last = found[found.length - 1];
    if (fresh && this.options.settleMs > 0 && last.end === node.data.length) {
      usable = found.slice(0, -1);
      clearTimeout(this.waiting.get(node));
      const length = node.data.length;
      this.waiting.set(node, setTimeout(() => {
        this.waiting.delete(node);
        if (node.isConnected && node.data.length === length) { this.text(node, false); if (this.observer) this.observer.takeRecords(); }
      }, this.options.settleMs));
      if (!usable.length) return;
    }
    const frag = document.createDocumentFragment();
    let at = 0;
    for (const hit of usable) {
      if (hit.start > at) frag.appendChild(document.createTextNode(node.data.slice(at, hit.start)));
      frag.appendChild(this.link(hit));
      at = hit.end;
    }
    // the text after the last link stays in the same node (even when empty), so a streamer that keeps appending to
    // that node keeps working
    node.data = node.data.slice(at);
    node.parentNode.insertBefore(frag, node);
  }

  link(hit) {
    const a = document.createElement('a');
    a.className = 'hoard-uri';
    a.href = hit.locator ? `${hit.uri}#${encodeURIComponent(hit.locator)}` : hit.uri;
    a.setAttribute('data-hoard-uri', hit.uri);
    if (hit.locator) a.setAttribute('data-hoard-locator', hit.locator);
    const info = this.options.describe ? resolved.get(this.options.endpoint + ' ' + hit.uri) : null;
    this.label(a, info || null);
    if (!info && this.seen && this.options.describe) this.seen.observe(a);
    return a;
  }

  adopt(a) {
    const href = a.getAttribute('href') || '';
    const [hit] = find(href);
    if (!hit || hit.start !== 0) return;
    const raw = (a.textContent || '').trim();
    a.classList.add('hoard-uri');
    a.setAttribute('data-hoard-uri', hit.uri);
    if (hit.locator) a.setAttribute('data-hoard-locator', hit.locator);
    if (raw === href || raw === hit.uri || !raw) {
      this.label(a, null);
      if (this.seen && this.options.describe) this.seen.observe(a);
    } else {
      a.title = fullUri(a);
      a.setAttribute('data-state', 'own');
    }
  }

  label(a, info) {
    const uri = a.getAttribute('data-hoard-uri');
    const p = parts(uri);
    const locator = a.getAttribute('data-hoard-locator');
    const app = info && info.app_name ? shortApp(info.app_name) : p.app;
    let title = info && info.title ? info.title : `${p.kind}${p.id ? ' ' + (p.id.length > 28 ? p.id.slice(0, 27) + '…' : p.id) : ''}`;
    title = String(title);
    const spans = [['hu-app', app], ['hu-sep', ' · '], ['hu-title', title]];
    if (locator) spans.push(['hu-loc', ` · ${locator.length > 24 ? locator.slice(0, 23) + '…' : locator}`]);
    a.textContent = '';
    for (const [cls, text] of spans) {
      const s = document.createElement('span');
      s.className = cls;
      s.textContent = text;
      a.appendChild(s);
    }
    a.setAttribute('data-state', info ? (info.title ? 'known' : 'unknown') : 'pending');
    a.title = `${fullUri(a)}\n${this.t().hint}`;
  }

  async title(a) {
    if (!a.isConnected || a.getAttribute('data-state') !== 'pending') return;
    const info = await describeUri(this.options.endpoint, a.getAttribute('data-hoard-uri'));
    if (a.isConnected && a.getAttribute('data-state') === 'pending') {
      this.label(a, info || {});
      if (this.observer) this.observer.takeRecords();
    }
  }

  target(e) {
    const a = e.target && e.target.closest ? e.target.closest('a.hoard-uri, a[href^="hoard://"]') : null;
    if (!a || !this.root.contains(a)) return null;
    if (!a.classList.contains('hoard-uri')) this.adopt(a);
    return a.classList.contains('hoard-uri') ? a : null;
  }

  click(e) {
    const a = this.target(e);
    if (!a || e.defaultPrevented) return;
    e.preventDefault();
    if (e.button && e.button !== 0) return;
    this.open(a, { tab: e.ctrlKey || e.metaKey });
  }

  menu(e) {
    const a = this.target(e);
    if (!a || e.shiftKey || e.defaultPrevented) return;            // Shift+right click keeps the browser's own menu
    e.preventDefault();
    closePopup(false);
    const t = this.t();
    const el = document.createElement('ul');
    el.className = 'hoard-uri-ui hoard-uri-menu';
    el.setAttribute('role', 'menu');
    el.setAttribute('aria-label', t.menu);
    const items = [[t.open, () => this.open(a, {})], [t.copy, () => this.copy(a)]];
    for (const [text, run] of items) {
      const li = document.createElement('li');
      li.setAttribute('role', 'none');
      const b = document.createElement('button');
      b.type = 'button';
      b.setAttribute('role', 'menuitem');
      b.tabIndex = -1;
      b.textContent = text;
      b.addEventListener('click', () => { closePopup(true); run(); });
      li.appendChild(b);
      el.appendChild(li);
    }
    el.addEventListener('keydown', (k) => {
      const buttons = [...el.querySelectorAll('[role="menuitem"]')];
      const i = buttons.indexOf(document.activeElement);
      if (k.key === 'ArrowDown' || k.key === 'ArrowUp') {
        k.preventDefault();
        buttons[(i + (k.key === 'ArrowDown' ? 1 : buttons.length - 1)) % buttons.length].focus();
      } else if (k.key === 'Home' || k.key === 'End') {
        k.preventDefault(); buttons[k.key === 'Home' ? 0 : buttons.length - 1].focus();
      } else if (k.key === 'Escape' || k.key === 'Tab') {
        if (k.key === 'Escape') k.preventDefault();
        closePopup(k.key === 'Escape');
      }
    });
    el.addEventListener('focusout', (f) => { if (popup && popup.el === el && !el.contains(f.relatedTarget)) closePopup(false); });
    document.body.appendChild(el);
    popup = { el, back: a };
    if (e.clientX || e.clientY) {
      el.style.left = `${Math.min(e.clientX, window.innerWidth - el.offsetWidth - 8)}px`;
      el.style.top = `${Math.min(e.clientY, window.innerHeight - el.offsetHeight - 8)}px`;
    } else place(el, a);
    el.querySelector('[role="menuitem"]').focus();
  }

  async copy(a) {
    const t = this.t();
    const ok = await writeClipboard(fullUri(a));
    notice(ok ? t.copied : t.copyFailed, langOf(this.root, this.options.lang));
    this.root.dispatchEvent(new CustomEvent('hoard-link-copy', { detail: { uri: fullUri(a), ok }, bubbles: true, composed: true }));
  }

  ask(a, app) {
    const t = this.t();
    return new Promise((resolve) => {
      closePopup(false);
      const el = document.createElement('div');
      el.className = 'hoard-uri-ui hoard-uri-ask';
      el.setAttribute('role', 'alertdialog');
      el.setAttribute('aria-modal', 'false');
      const p = document.createElement('p');
      p.id = `hoard-uri-ask-${Date.now()}`;
      p.textContent = t.startQ(app);
      el.setAttribute('aria-labelledby', p.id);
      const row = document.createElement('div');
      row.className = 'row';
      const no = document.createElement('button');
      no.type = 'button'; no.textContent = t.cancel;
      const yes = document.createElement('button');
      yes.type = 'button'; yes.className = 'primary'; yes.textContent = t.start;
      row.append(no, yes);
      el.append(p, row);
      let done = false;
      const outside = (p) => { if (!el.contains(p.target)) finish(false); };
      const finish = (answer) => {
        if (done) return;
        done = true;
        document.removeEventListener('pointerdown', outside, true);
        closePopup(true);
        resolve(answer);
      };
      setTimeout(() => { if (!done) document.addEventListener('pointerdown', outside, true); }, 0);
      yes.addEventListener('click', () => finish(true));
      no.addEventListener('click', () => finish(false));
      el.addEventListener('keydown', (k) => {
        if (k.key === 'Escape') { k.preventDefault(); finish(false); }
        if (k.key === 'Tab') {               // keep the focus inside the two buttons
          k.preventDefault();
          (document.activeElement === yes ? no : yes).focus();
        }
      });
      document.body.appendChild(el);
      popup = { el, back: a };
      place(el, a);
      yes.focus();
    });
  }

  async open(a, { tab = false } = {}) {
    if (a.getAttribute('aria-busy') === 'true') return;
    const t = this.t();
    const lang = langOf(this.root, this.options.lang);
    const uri = a.getAttribute('data-hoard-uri');
    const locator = a.getAttribute('data-hoard-locator');
    const ep = this.options.endpoint;
    const headers = { Accept: 'application/json', 'X-Hoard-Request': '1' };
    a.setAttribute('aria-busy', 'true');
    try {
      let res = null;
      try {
        const params = new URLSearchParams({ uri });
        if (locator) params.set('locator', locator);
        const r = await fetch(`${ep}?${params}`, { credentials: 'same-origin', headers });
        res = await r.json().catch(() => null);
      } catch { res = null; }
      if (!res || !res.ok || !/^https?:\/\//i.test(String(res.url || ''))) { notice(t.failed, lang); return; }
      if (!isLocalUrl(res.url)) { notice(t.notLocal, lang); return; }
      const app = shortApp(res.app_name) || res.app || parts(uri).app;
      const detail = { uri, locator, url: res.url, exact: !!res.exact, app: res.app, appName: res.app_name || null,
        action: res.action || 'open', note: res.note || null };
      const event = new CustomEvent('hoard-link-open', { detail, bubbles: true, composed: true, cancelable: true });
      if (!a.dispatchEvent(event)) return;
      if (tab) { window.open(res.url, '_blank', 'noopener'); return; }
      if (detail.action === 'unavailable') { notice(t.unavailable(app), lang); return; }
      let start = false;
      if (detail.action === 'start') {
        a.removeAttribute('aria-busy');
        if (!(await this.ask(a, app))) return;
        a.setAttribute('aria-busy', 'true');
        start = true;
        notice(t.starting(app), lang);
      } else notice(t.opening, lang);
      let done = await this.post(ep, headers, uri, locator, start);
      if (done && done.code === 'not_running' && !start) {
        a.removeAttribute('aria-busy');
        if (!(await this.ask(a, app))) { notice('', lang); return; }
        a.setAttribute('aria-busy', 'true');
        done = await this.post(ep, headers, uri, locator, true);
      }
      if (done && done.ok && (done.opened || ['url', 'page'].includes(done.mode))) {
        notice(detail.exact ? '' : t.notExact(app), lang);
        // Nobody sits at that computer (a trip), or a phone asks: the Hub names the address and this page goes there.
        if (['url', 'page'].includes(done.mode) && isLocalUrl(done.url)) {
          if (window.hoardGestures?.arrive) window.hoardGestures.arrive(done, app);
          else if (window.name === 'hoard-away' && window.parent !== window) window.parent.postMessage({ type: 'hoard-open', url: done.url, app: done.app, name: app }, '*');
          else if (!window.open(done.url, '_blank')) location.assign(done.url);
        }
        return;
      }
      if (done && done.code === 'unavailable') { notice(t.unavailable(app), lang); return; }
      if (this.options.fallback === 'tab') {
        window.open(res.url, '_blank', 'noopener');
        notice(detail.exact ? t.inTab : t.notExact(app), lang);
      } else notice(t.failed, lang);
    } finally {
      a.removeAttribute('aria-busy');
    }
  }

  async post(ep, headers, uri, locator, start) {
    try {
      const body = { uri, start, origin: window.hoardGestures?.here?.(), mode: window.hoardGestures?.openMode?.() };
      if (locator) body.locator = locator;
      const r = await fetch(ep, { method: 'POST', credentials: 'same-origin',
        headers: { ...headers, 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      return await r.json().catch(() => null);
    } catch { return null; }
  }
}

/** Link the family URIs under `root` and keep doing it; returns the root's handle (the same one when called again). */
function enhance(root, options = {}) {
  if (!root || (root.nodeType !== 1 && root.nodeType !== 11)) throw new TypeError('hoardLinks.enhance needs an element or a shadow root');
  const known = handles.get(root);
  if (known) { known.configure(options); known.refresh(); return known; }
  const handle = new Handle(root, options);
  handles.set(root, handle);
  return handle;
}

class HoardLinks extends HTMLElement {
  static get observedAttributes() { return ['endpoint', 'lang', 'describe', 'settle-ms', 'fallback']; }

  options() {
    const o = {};
    for (const name of HoardLinks.observedAttributes) {
      if (this.hasAttribute(name)) o[name === 'settle-ms' ? 'settleMs' : name] = this.getAttribute(name);
    }
    return o;
  }

  connectedCallback() { this.handle = enhance(this, this.options()); }

  disconnectedCallback() { if (this.handle) this.handle.disconnect(); this.handle = null; }

  attributeChangedCallback() { if (this.handle) this.handle.configure(this.options()); }

  refresh() { if (this.handle) this.handle.refresh(); }
}

if (!customElements.get(TAG)) customElements.define(TAG, HoardLinks);

const hoardLinks = Object.freeze({ enhance, find, parts, version: VERSION });
if (!window.hoardLinks) window.hoardLinks = hoardLinks;

export { enhance, find, parts, hoardLinks, HoardLinks };
"""
