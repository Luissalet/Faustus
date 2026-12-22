/* kit.js: what a mini app is written with. Served after vendor.js (Preact, htm) and icons.js.
 *
 * Kit 1 only grows. A name that is here keeps its meaning; an app made today is opened with the exact build it was
 * tested with (src/miniapps/kits.py) and must also pass with every later one (tests/test_miniapps_kit.py).
 *
 * The page gives `window.__MINIAPP__`: {id, name, lang, version, mode, api, data, theme, seq}
 *   mode "server"  data lives in Faustus and is kept in step between devices; works offline and catches up later
 *   mode "memory"  a test copy: nothing is written anywhere (sessionStorage keeps it across a reload)
 *   mode "local"   a page saved to a file: data stays in the browser and can be saved back into a file
 */
(function () {
  'use strict';
  var V = window.__kit_vendor, ICONS = window.__kit_icons || {};
  var useState = V.useState, useEffect = V.useEffect, useMemo = V.useMemo, useRef = V.useRef, useCallback = V.useCallback,
    useReducer = V.useReducer, useLayoutEffect = V.useLayoutEffect;
  var boot = window.__MINIAPP__ || { id: 'app', name: document.title, mode: 'local', data: null };
  var root = document.documentElement;
  var LANG = (boot.lang || root.lang || 'es').slice(0, 2), ES = LANG === 'es', LOCALE = ES ? 'es-ES' : LANG === 'en' ? 'en-GB' : LANG;
  var tr = function (es, en) { return ES ? es : en; };
  var hosted = boot.mode !== 'local' && window.parent !== window;
  var FIT = /[?&]fit=1/.test(location.search);
  var problems = [];

  /* ---------- talking with the page around ---------- */
  function tell(type, data) {
    if (hosted) try { window.parent.postMessage(Object.assign({ miniapp: boot.id, kit: 1, type: type }, data || {}), location.origin); } catch (e) { /* no host */ }
  }
  function problem(kind, message, extra) {
    message = String(message || '').slice(0, 600);
    if (problems.some(function (p) { return p.kind === kind && p.message === message; })) return;
    var p = Object.assign({ kind: kind, message: message }, extra || {});
    problems.push(p); tell('problem', { problem: p });
  }
  window.addEventListener('error', function (e) {
    if (!e.message || /ResizeObserver loop/.test(e.message)) return;
    problem('error', e.message, { line: /\/page(\?|$)/.test(e.filename || '') ? e.lineno : null, stack: e.error && String(e.error.stack || '').slice(0, 900) });
    if (!started) fail(e.error || e.message);
  });
  window.addEventListener('unhandledrejection', function (e) {
    var r = e.reason; problem('error', (r && r.message) || r || 'rejected', { stack: r && String(r.stack || '').slice(0, 900) });
  });

  /* ---------- html`…` ---------- */
  var ENT = { nbsp: '\u00a0', times: '×', middot: '·', hellip: '…', ndash: '–', mdash: '—', laquo: '«', raquo: '»', euro: '€', deg: '°',
    larr: '←', rarr: '→', uarr: '↑', darr: '↓', bull: '•', check: '✓', quot: '"', apos: "'", '#39': "'", amp: '\ue000', lt: '\ue001', gt: '\ue002', iexcl: '¡', iquest: '¿' };
  var decoded = new WeakMap(), parts = {}, scopeOf = null;
  function decode(s) { return s.indexOf('&') < 0 ? s : s.replace(/&(#?\w+);/g, function (all, n) { return n in ENT ? ENT[n] : /^#\d+$/.test(n) ? String.fromCodePoint(+n.slice(1)) : all; }); }
  var back = function (s) { return typeof s === 'string' && /[\ue000-\ue002]/.test(s) ? s.replace(/\ue000/g, '&').replace(/\ue001/g, '<').replace(/\ue002/g, '>') : s; };
  var native = function (f) { return /\[native code\]/.test(Function.prototype.toString.call(f)); };
  /** A component by its name: the app's own first (but its root, which may well be called App), then the kit's. */
  function lookup(name) {
    var own = null;
    if (scopeOf) { try { own = scopeOf(name); } catch (e) { own = null; } }
    if (typeof own !== 'function' || native(own)) own = null;
    if (own && own !== main) return own;
    if (parts[name]) return parts[name];
    if (own) return own;
    problem('unknown', tr('No existe el componente ', 'There is no component ') + '<' + name + '>');
    return function Unknown(p) { return p.children; };
  }
  var TYPED = /^(checkbox|radio|file|range|color|button|submit)$/;
  function h(type, props) {
    var kids = Array.prototype.slice.call(arguments, 2).map(back), p = null;
    if (typeof type === 'string' && /^[A-Z]/.test(type)) type = lookup(type.split('.').pop());
    if (props) {
      p = {};
      for (var k in props) p[k] = back(props[k]);
      if (typeof type === 'string') {
        if (p.htmlFor) { p['for'] = p.htmlFor; delete p.htmlFor; }
        // In plain Preact onChange waits for the field to lose the focus; people write it meaning every key.
        if (p.onChange && !p.onInput && (type === 'textarea' || (type === 'input' && !TYPED.test(p.type || 'text')))) { p.onInput = p.onChange; delete p.onChange; }
        if (type === 'button' && !p.type) p.type = 'button';
      }
    }
    return V.h.apply(null, [type, p].concat(kids));
  }
  var hx = V.htm.bind(h);
  function html(strings) {
    var s = decoded.get(strings);
    if (!s) { s = Array.prototype.map.call(strings, decode); decoded.set(strings, s); }
    var args = Array.prototype.slice.call(arguments); args[0] = s;
    return hx.apply(null, args);
  }
  // A component that sets its own state while it is being painted never ends: stop it with words instead of a hung page.
  var painted = 0, paintedAt = 0, oldRender = V.options.__r;
  V.options.__r = function (vnode) {
    var now = Date.now(); if (now - paintedAt > 1500) { paintedAt = now; painted = 0; }
    if (++painted > 12000) { painted = 0; throw new Error(tr('La pantalla se repinta sin parar: algo cambia su estado mientras se pinta', 'The page repaints without end: something changes its state while painting')); }
    if (oldRender) oldRender(vnode);
  };

  /** The page puts this inside every loop of the app's code (shell.py): a loop that never ends stops with its line. */
  var turns = {}, turnsAt = 0;
  function loop(line) {
    if ((turns[line] = (turns[line] || 0) + 1) < 200000) return; var now = Date.now();
    if (!turnsAt || now - turnsAt > 4000) { turnsAt = now; turns = {}; setTimeout(function () { turns = {}; turnsAt = 0; }, 0); return; }
    if (now - turnsAt > 1500) { turnsAt = 0; turns = {}; throw new Error(tr('Bucle sin fin en la línea ', 'Endless loop at line ') + line); } turns[line] = 0;
  }

  /* ---------- dates and figures ---------- */
  var p2 = function (n) { return String(n).padStart(2, '0'); };
  function toDate(x) {
    if (x instanceof Date) return x; if (x === undefined || x === null || x === '') return new Date();
    if (typeof x === 'string' && /^\d{4}-\d\d-\d\d$/.test(x)) { var a = x.split('-'); return new Date(+a[0], +a[1] - 1, +a[2]); }
    if (typeof x === 'string' && /^\d{4}-\d\d$/.test(x)) return new Date(+x.slice(0, 4), +x.slice(5) - 1, 1);
    return new Date(x);
  }
  /** Asked about a date that is not there (`day(item.fecha)` with none): nothing to say, and not today. `day()` alone is today. */
  function noDate(x, given) { return given.length > 0 && (x === undefined || x === null || x === ''); }
  function dayKey(x) { var d = toDate(x); return isNaN(d) ? '' : d.getFullYear() + '-' + p2(d.getMonth() + 1) + '-' + p2(d.getDate()); }
  function monthKey(x) { return dayKey(x).slice(0, 7); }
  // Local time with its offset: cutting the first ten characters gives the day the person lived, and it still names one instant.
  function now() {
    var d = new Date(), o = -d.getTimezoneOffset(), s = o < 0 ? '-' : '+'; o = Math.abs(o);
    return dayKey(d) + 'T' + p2(d.getHours()) + ':' + p2(d.getMinutes()) + ':' + p2(d.getSeconds()) + s + p2(Math.floor(o / 60)) + ':' + p2(o % 60);
  }
  function addDays(x, n) { var d = toDate(x); return dayKey(new Date(d.getFullYear(), d.getMonth(), d.getDate() + n)); }
  function addMonths(x, n) { var d = toDate(x); return monthKey(new Date(d.getFullYear(), d.getMonth() + n, 1)); }
  function daysBetween(a, b) { var x = toDate(a), y = toDate(b); return Math.round((Date.UTC(y.getFullYear(), y.getMonth(), y.getDate()) - Date.UTC(x.getFullYear(), x.getMonth(), x.getDate())) / 864e5); }
  function weekStart(x) { var d = toDate(x); return addDays(d, -((d.getDay() + 6) % 7)); }
  function lastDays(n, end) { return range(n).map(function (i) { return addDays(end, i - n + 1); }); }
  function monthDays(x) { var d = toDate(x), n = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate(); return range(n).map(function (i) { return monthKey(d) + '-' + p2(i + 1); }); }
  function sameDay(a, b) { return dayKey(a) === dayKey(b); }
  function sameWeek(a, b) { return weekStart(a) === weekStart(b); }
  function sameMonth(a, b) { return monthKey(a) === monthKey(b); }
  function sameYear(a, b) { return dayKey(a).slice(0, 4) === dayKey(b).slice(0, 4); }
  var DF = {}; function df(key, o) { return DF[key] || (DF[key] = new Intl.DateTimeFormat(LOCALE, o)); }
  function clean(s) { return s.replace(/\./g, '').replace(',', ''); }
  function day(x, how) {
    var d = toDate(x); if (isNaN(d) || noDate(x, arguments)) return '';
    if (how === 'long') return df('dl', { weekday: 'long', day: 'numeric', month: 'long' }).format(d).replace(',', '');
    if (how === 'week') return clean(df('dw', { weekday: 'short' }).format(d));
    if (how === 'month') return df('dm', { month: 'long', year: 'numeric' }).format(d);
    if (how === 'short') return clean(df('ds', { day: 'numeric', month: 'short' }).format(d));
    var far = d.getFullYear() !== new Date().getFullYear();
    return clean(df(far ? 'dy' : 'dd', far ? { day: 'numeric', month: 'short', year: 'numeric' } : { weekday: 'short', day: 'numeric', month: 'short' }).format(d));
  }
  function time(x) { var d = toDate(x); return isNaN(d) || noDate(x, arguments) ? '' : p2(d.getHours()) + ':' + p2(d.getMinutes()); }
  function when(x) {
    if (noDate(x, arguments)) return ''; var n = daysBetween(x, new Date()), hour = typeof x === 'string' && x.length <= 10 ? '' : ' ' + time(x);
    if (n === 0) return tr('hoy', 'today') + hour; if (n === 1) return tr('ayer', 'yesterday') + hour; if (n === -1) return tr('mañana', 'tomorrow') + hour;
    return day(x);
  }
  function ago(x) {
    var d = toDate(x), s = (Date.now() - d) / 1000, n = daysBetween(d, new Date());
    if (isNaN(d) || noDate(x, arguments)) return ''; if (s < 0) return n === 0 ? tr('hoy', 'today') : n === -1 ? tr('mañana', 'tomorrow') : tr('en ' + -n + ' días', 'in ' + -n + ' days');
    if (s < 60) return tr('ahora', 'now'); if (s < 3600) return tr('hace ' + Math.floor(s / 60) + ' min', Math.floor(s / 60) + ' min ago');
    if (n === 0) return tr('hace ' + Math.floor(s / 3600) + ' h', Math.floor(s / 3600) + ' h ago'); if (n === 1) return tr('ayer', 'yesterday');
    if (n < 60) return tr('hace ' + n + ' días', n + ' days ago'); if (n < 730) return tr('hace ' + Math.round(n / 30.4) + ' meses', Math.round(n / 30.4) + ' months ago');
    return tr('hace ' + Math.floor(n / 365) + ' años', Math.floor(n / 365) + ' years ago');
  }
  function num(x, d) { x = Number(x); return isFinite(x) ? x.toLocaleString(LOCALE, { maximumFractionDigits: d === undefined ? 2 : d, minimumFractionDigits: d || 0, useGrouping: 'always' }) : '–'; }
  function money(x, cur) { x = Number(x); return isFinite(x) ? x.toLocaleString(LOCALE, { style: 'currency', currency: cur || 'EUR', useGrouping: 'always' }) : '–'; }
  function pct(x, d) { return num(Number(x) * 100, d || 0) + (ES ? '\u00a0%' : '%'); }
  function dur(s) {
    s = Math.max(0, Math.round(s)); var H = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
    return H ? H + ' h' + (m ? ' ' + m + ' min' : '') : m ? m + ' min' + (x && m < 10 ? ' ' + x + ' s' : '') : x + ' s';
  }
  function clock(s) { s = Number(s) || 0; var neg = s < 0; s = Math.abs(Math.round(s)); var H = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return (neg ? '−' : '') + (H ? H + ':' + p2(m) : m) + ':' + p2(s % 60); }
  function plural(n, one, many) { return num(n) + ' ' + (n === 1 ? one : many || one + 's'); }
  function toNumber(v) {
    if (typeof v === 'number') return v; v = String(v === undefined || v === null ? '' : v).trim().replace(/[€$£%\s]/g, ''); if (!v) return null;
    if (/,\d*$/.test(v)) v = v.replace(/\./g, '').replace(',', '.'); else if (/^\d{1,3}(\.\d{3})+$/.test(v) && ES) v = v.replace(/\./g, '');
    var n = Number(v); return isFinite(n) ? n : null;
  }

  /* ---------- lists ---------- */
  function range(n, from) { var a = []; for (var i = 0; i < n; i++) a.push(i + (from || 0)); return a; }
  var getter = function (f) { return typeof f === 'function' ? f : f === undefined || f === null ? function (x) { return x; } : function (x) { return x && x[f]; }; };
  function sum(list, f) { f = getter(f); return (list || []).reduce(function (t, x) { return t + (Number(f(x)) || 0); }, 0); }
  function avg(list, f) { return list && list.length ? sum(list, f) / list.length : 0; }
  function groupBy(list, f) { f = getter(f); var out = {}; (list || []).forEach(function (x) { var k = f(x); (out[k] = out[k] || []).push(x); }); return out; }
  function countBy(list, f) { var g = groupBy(list, f); Object.keys(g).forEach(function (k) { g[k] = g[k].length; }); return g; }
  function compare(a, b) { if (a === b) return 0; if (a === undefined || a === null || a === '') return 1; if (b === undefined || b === null || b === '') return -1; return typeof a === 'string' && typeof b === 'string' ? a.localeCompare(b, LOCALE, { numeric: true, sensitivity: 'base' }) : a < b ? -1 : 1; }
  function sortBy(list, f, desc) { f = getter(f); var out = Array.from(list || []).sort(function (a, b) { return desc ? -compare(f(a), f(b)) : compare(f(a), f(b)); }); return list && list._n ? linked(out, list._n) : out; }
  function rnd() { return crypto.getRandomValues(new Uint32Array(1))[0] / 4294967296; }
  function pick(list, weight) {
    if (!list || !list.length) return undefined; if (!weight) return list[Math.floor(rnd() * list.length)];
    weight = getter(weight); var t = sum(list, weight) * rnd(); for (var i = 0; i < list.length; i++) { t -= Number(weight(list[i])) || 0; if (t < 0) return list[i]; } return list[list.length - 1];
  }
  function shuffle(list) { var a = Array.from(list || []); for (var i = a.length - 1; i > 0; i--) { var j = Math.floor(rnd() * (i + 1)), t = a[i]; a[i] = a[j]; a[j] = t; } return a; }
  function roll(sides) { return 1 + Math.floor(rnd() * (sides || 6)); }
  function clamp(x, a, b) { return Math.min(b, Math.max(a, x)); }
  var lastId = 0;
  function uid() { var t = Date.now(); if (t <= lastId) t = lastId + 1; lastId = t; return t.toString(36) + Math.floor(rnd() * 1296).toString(36).padStart(2, '0'); }

  /* ---------- what the app keeps ---------- */
  var S = { lists: {}, values: {}, seq: 0 }, watchers = new Set(), stamp = {}, views = {};
  var queue = [], undoStack = [], redoStack = [], step = null, sending = false, offline = false, client = uid();
  var KEY = 'miniapp:' + boot.id;
  var copy = function (x) { return x === undefined ? undefined : JSON.parse(JSON.stringify(x)); };
  function touch(key) { stamp[key] = (stamp[key] || 0) + 1; }
  function changed() { watchers.forEach(function (f) { f(); }); }
  function load(data) {
    data = data || {}; S = { lists: {}, values: Object.assign({}, data.values || {}), seq: data.seq || 0 };
    Object.keys(data.lists || {}).forEach(function (n) { var m = S.lists[n] = {}; data.lists[n].forEach(function (x) { m[x.id] = x; }); });
  }
  function current(op) { return op.l ? (S.lists[op.l] || {})[op.k] : S.values[op.k]; }
  function apply(op) {
    if (op.l) {
      var m = S.lists[op.l] = S.lists[op.l] || {};
      if (op.t === 'del') delete m[op.k]; else if (op.t === 'set') { if (m[op.k]) m[op.k] = Object.assign({}, m[op.k], op.v); } else m[op.k] = op.v;
      touch('l:' + op.l);
    } else { if (op.t === 'del') delete S.values[op.k]; else S.values[op.k] = op.v; touch('v:' + op.k); }
  }
  function inverse(op) { var b = current(op); return b === undefined ? { l: op.l, k: op.k, t: 'del' } : { l: op.l, k: op.k, t: 'put', v: copy(b) }; }
  function write(ops, how) {
    ops = ops.map(function (o) { return o.v === undefined ? o : Object.assign({}, o, { v: copy(o.v) }); });
    var back = ops.map(function (o) { var i = inverse(o); apply(o); return i; }).reverse();
    if (how !== 'undo' && how !== 'redo' && how !== 'quiet') {
      if (!step) { step = { back: [], forth: [] }; undoStack.push(step); if (undoStack.length > 200) undoStack.shift(); redoStack = []; setTimeout(function () { step = null; }, 0); }
      step.back = back.concat(step.back); step.forth = step.forth.concat(ops);
    }
    queue = queue.concat(ops); keepQueue(); changed(); tell('undo', { undo: undoStack.length, redo: redoStack.length }); schedule(120);
    return ops;
  }
  function undo() { var s = undoStack.pop(); if (!s) return false; step = null; redoStack.push(s); write(s.back, 'undo'); return true; }
  function redo() { var s = redoStack.pop(); if (!s) return false; step = null; undoStack.push(s); write(s.forth, 'redo'); return true; }

  /* The queue survives a closed page; the last known data opens the app without a network. */
  var idb = null;
  function db() {
    if (idb) return idb;
    idb = new Promise(function (ok) {
      try { var r = indexedDB.open('miniapps', 1); r.onupgradeneeded = function () { r.result.createObjectStore('kv'); }; r.onsuccess = function () { ok(r.result); }; r.onerror = r.onblocked = function () { ok(null); }; } catch (e) { ok(null); }
    });
    return idb;
  }
  function kvGet(k) { return db().then(function (d) { return d && new Promise(function (ok) { var r = d.transaction('kv').objectStore('kv').get(k); r.onsuccess = function () { ok(r.result); }; r.onerror = function () { ok(undefined); }; }); }); }
  function kvSet(k, v) { return db().then(function (d) { return d && new Promise(function (ok) { var t = d.transaction('kv', 'readwrite'); if (v === undefined) t.objectStore('kv').delete(k); else t.objectStore('kv').put(v, k); t.oncomplete = t.onerror = t.onabort = function () { ok(); }; }); }); }
  var saveTimer = 0;
  function plain() { var l = {}; Object.keys(S.lists).forEach(function (n) { l[n] = Object.keys(S.lists[n]).map(function (k) { return S.lists[n][k]; }); }); return { lists: l, values: S.values, seq: S.seq }; }
  function keepQueue() {
    if (boot.mode === 'memory') { try { sessionStorage.setItem(KEY, JSON.stringify(plain())); } catch (e) { /* full */ } queue = []; return; }
    clearTimeout(saveTimer); saveTimer = setTimeout(function () { kvSet(KEY, { data: plain(), queue: queue, at: Date.now() }); }, 30);
  }
  function merge(got) {
    var mine = {}; queue.forEach(function (o) { mine[(o.l || '') + '\n' + o.k] = 1; });
    var seen = false;
    Object.keys(got.lists || {}).forEach(function (n) { got.lists[n].forEach(function (x) { if (!mine[n + '\n' + x.id]) { apply({ l: n, k: x.id, t: 'put', v: x }); seen = true; } }); });
    Object.keys(got.gone || {}).forEach(function (n) { got.gone[n].forEach(function (id) { if (!mine[n + '\n' + id] && (S.lists[n] || {})[id]) { apply({ l: n, k: id, t: 'del' }); seen = true; } }); });
    Object.keys(got.values || {}).forEach(function (k) { if (!mine['\n' + k]) { apply(got.values[k] === null ? { k: k, t: 'del' } : { k: k, t: 'put', v: got.values[k] }); seen = true; } });
    if (got.seq) S.seq = got.seq;
    if (seen) changed();
  }
  var bus = null; try { bus = new BroadcastChannel(KEY); bus.onmessage = function (e) { if (e.data !== client) sync(); }; } catch (e) { /* old browser */ }
  var timer = 0, idle = 0, wait = 0;
  function schedule(ms) { if (boot.mode !== 'server') return; clearTimeout(timer); timer = setTimeout(sync, ms); }
  function sync() {
    if (boot.mode !== 'server' || sending) return; sending = true; clearTimeout(timer);
    var out = queue.slice(0, 500), had = out.length;
    return http(boot.api + '/data', had ? { method: 'POST', body: { since: S.seq, client: client, ops: out } } : { query: { since: S.seq } }).then(function (r) {
      queue = queue.slice(had); wait = 0; if (offline) { offline = false; } merge(r); keepQueue();
      idle = had || r.changed ? 0 : idle + 1; if (had && bus) bus.postMessage(client);
      tell('sync', { pending: queue.length, offline: false });
    }, function (e) {
      if (e.status && e.status < 500 && e.status !== 401 && e.status !== 408 && e.status !== 429 && had) { queue = queue.slice(had); problem('data', e.message); }
      wait = Math.min(30000, (wait || 1500) * 2); offline = true; tell('sync', { pending: queue.length, offline: true });
    }).then(function () { sending = false; schedule(queue.length ? wait || 60 : document.hidden ? 0x7fffffff : wait || (idle > 20 ? 20000 : 5000)); });
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) { idle = 0; sync(); } });
  window.addEventListener('focus', function () { idle = 0; sync(); });
  window.addEventListener('online', function () { wait = 0; sync(); });

  function http(path, o) {
    o = o || {}; var q = o.query ? '?' + new URLSearchParams(o.query) : '';
    return fetch(path + q, { method: o.method || (o.body !== undefined ? 'POST' : 'GET'), credentials: 'same-origin', headers: o.body !== undefined ? { 'Content-Type': 'application/json' } : {}, body: o.body !== undefined ? JSON.stringify(o.body) : undefined }).then(function (r) {
      return r.text().then(function (t) {
        var d = null; try { d = t ? JSON.parse(t) : null; } catch (e) { d = null; }
        if (!r.ok || (d && d.ok === false)) { var x = new Error((d && (d.error || d.detail || d.reason)) || tr('No contesta', 'No answer') + ' (' + r.status + ')'); x.status = r.status; x.data = d; throw x; }
        return d;
      });
    });
  }

  function useStore(key) {
    var force = useReducer(function (n) { return n + 1; }, 0)[1], seen = useRef(-1);
    useEffect(function () { var f = function () { if ((stamp[key] || 0) !== seen.current) force(); }; watchers.add(f); f(); return function () { watchers.delete(f); }; }, [key]);
    seen.current = stamp[key] || 0; return seen.current;
  }
  /** Part of a list still belongs to it: what filter() or sortBy() give can be updated and removed from like the whole. */
  function linked(rows, name) { var l = List.from(rows); Object.defineProperty(l, '_n', { value: name }); return l; }
  class List extends Array {
    static get [Symbol.species]() { return Array; }
    filter(f, self) { return linked(Array.from(this).filter(f, self), this._n); }
    slice(a, b) { return linked(Array.from(this).slice(a, b), this._n); }
    get(id) { return this.find(function (x) { return x.id === id; }); }
    add(item) {
      var self = this, many = Array.isArray(item);
      var made = (many ? item : [item]).map(function (x) { x = typeof x === 'object' && x !== null ? x : { text: x }; return Object.assign({ at: now() }, x, { id: x.id && !(S.lists[self._n] || {})[x.id] ? String(x.id) : uid() }); });
      write(made.map(function (x) { return { l: self._n, k: x.id, t: 'put', v: x }; }));
      return many ? made : made[0];
    }
    update(target, patch) {
      var id = target && typeof target === 'object' ? target.id : target, now_ = (S.lists[this._n] || {})[id]; if (!now_) return null;
      if (patch === undefined) patch = target; if (typeof patch === 'function') patch = patch(copy(now_)) || {};
      patch = Object.assign({}, patch); delete patch.id; var diff = {}, any = false;
      Object.keys(patch).forEach(function (k) { if (JSON.stringify(patch[k]) !== JSON.stringify(now_[k])) { diff[k] = patch[k] === undefined ? null : patch[k]; any = true; } });
      if (any) write([{ l: this._n, k: id, t: 'set', v: diff }]); return (S.lists[this._n] || {})[id];
    }
    remove(target, quiet) {
      var self = this, ids = (Array.isArray(target) ? target : [target]).map(function (x) { return x && typeof x === 'object' ? x.id : x; }).filter(function (id) { return (S.lists[self._n] || {})[id]; });
      if (!ids.length) return; write(ids.map(function (id) { return { l: self._n, k: id, t: 'del' }; }));
      if (quiet !== true) toast(ids.length > 1 ? tr('Eliminados ', 'Removed ') + ids.length : tr('Eliminado', 'Removed'), { undo: true });
    }
    clear(quiet) { this.remove(Array.from(this), quiet); }
    move(target, to) {
      var id = target && typeof target === 'object' ? target.id : target, rest = this.filter(function (x) { return x.id !== id; }); to = clamp(to, 0, rest.length);
      var pos = function (x, i) { return x.pos !== undefined && x.pos !== null ? x.pos : i; }, a = to > 0 ? pos(rest[to - 1], to - 1) : pos(rest[0] || {}, 0) - 1, b = to < rest.length ? pos(rest[to], to) : a + 2;
      if (rest.some(function (x) { return x.pos === undefined || x.pos === null; }) || b - a < 1e-9) { var all = rest.slice(); all.splice(to, 0, { id: id }); write(all.map(function (x, i) { return { l: this._n, k: x.id, t: 'set', v: { pos: i } }; }, this)); } else write([{ l: this._n, k: id, t: 'set', v: { pos: (a + b) / 2 } }]);
    }
  }
  function ordered(name, order) {
    var rows = Object.keys(S.lists[name] || {}).map(function (k) { return S.lists[name][k]; });
    var by = function (f, desc) { rows.sort(function (a, b) { var r = desc ? -compare(f(a), f(b)) : compare(f(a), f(b)); return r || (desc ? -compare(a.id, b.id) : compare(a.id, b.id)); }); };
    if (order === 'newest') by(function (x) { return x.at; }, true); else if (order === 'manual') by(function (x) { return x.pos; });
    else if (typeof order === 'function') by(order); else if (typeof order === 'string' && order !== 'oldest') by(function (x) { return x[order.replace(/^-/, '')]; }, order[0] === '-');
    else rows.sort(function (a, b) { return compare(a.pos, b.pos) || compare(a.at, b.at) || compare(a.id, b.id); });
    return rows;
  }
  function useList(name, o) {
    o = Array.isArray(o) ? { seed: o } : typeof o === 'string' ? { order: o } : o || {}; name = String(name); var v = useStore('l:' + name), order = o.order;
    useMemo(function () {
      if (!o.seed || S.values['seed:' + name] || S.lists[name]) return;
      write(o.seed.map(function (x, i) { x = typeof x === 'object' && x !== null ? x : { text: x }; return { l: name, k: x.id ? String(x.id) : 'seed-' + p2(i), t: 'put', v: Object.assign({ at: now() }, x, { id: x.id ? String(x.id) : 'seed-' + p2(i) }) }; }).concat([{ k: 'seed:' + name, t: 'put', v: true }]), 'quiet');
    }, [name]);
    return useMemo(function () { return linked(ordered(name, order), name); }, [name, v, stamp['l:' + name], typeof order === 'function' ? '' : order]);
  }
  function useValue(key, initial) {
    key = String(key); useStore('v:' + key); var v = S.values[key]; if (v === undefined) v = typeof initial === 'function' ? initial() : initial;
    var set = useCallback(function (next) {
      var was = S.values[key]; if (was === undefined) was = typeof initial === 'function' ? initial() : initial;
      if (typeof next === 'function') next = next(was); if (JSON.stringify(next) === JSON.stringify(S.values[key])) return;
      write([next === undefined ? { k: key, t: 'del' } : { k: key, t: 'put', v: next }]);
    }, [key]);
    return [v, set];
  }
  function useUndo() { useStore('undo'); var f = useReducer(function (n) { return n + 1; }, 0)[1]; useEffect(function () { watchers.add(f); return function () { watchers.delete(f); }; }, []); return { canUndo: undoStack.length > 0, canRedo: redoStack.length > 0, undo: undo, redo: redo }; }

  /* ---------- time passing ---------- */
  function useTick(ms, on) { var f = useReducer(function (n) { return n + 1; }, 0)[1]; useEffect(function () { if (on === false) return; var t = setInterval(f, ms || 1000); return function () { clearInterval(t); }; }, [ms, on]); return Date.now(); }
  function useTimer(key, o) {
    o = typeof o === 'number' ? { minutes: o } : o || {}; var total = o.seconds !== undefined ? Number(o.seconds) : o.minutes !== undefined ? Number(o.minutes) * 60 : 0;
    var st = useValue('timer:' + key, { at: null, done: 0 }), s = st[0], set = st[1], running = !!s.at;
    var other = total && s.total && total !== s.total, was = s.ended && other && !running ? 0 : s.done;      // another length was chosen: it counts from now, or from what a pause left
    var goal = running || s.ended && !other ? s.total || total : total || s.total || 0;
    useTick(250, running);
    var elapsed = was + (running ? (Date.now() - s.at) / 1000 : 0), over = goal > 0 && elapsed >= goal, told = useRef(false);
    useEffect(function () {
      if (running && over && !told.current) {
        told.current = true; set({ at: null, done: goal, total: goal, ended: now() }); beep(2); toast(o.text || tr('Se acabó el tiempo', 'Time is up')); if (o.onEnd) o.onEnd();
      }
      if (!over) told.current = false;
    });
    var api = {
      total: goal, elapsed: Math.min(elapsed, goal || Infinity), left: Math.max(0, goal - elapsed), running: running, ended: over && !running, started: elapsed > 0,
      start: function () { var d = over ? 0 : was; set({ at: Date.now(), done: d, total: total || goal }); if (total && (o.remind !== false)) remind(key, { seconds: (total || goal) - d, text: o.text || tr('Se acabó el tiempo', 'Time is up') + ': ' + boot.name }); },
      pause: function () { set({ at: null, done: elapsed, total: goal }); forget(key); },
      reset: function () { set({ at: null, done: 0 }); forget(key); },
      toggle: function () { return api.running ? api.pause() : api.start(); }
    };
    return api;
  }

  /* ---------- the other apps of the house ---------- */
  var away = function () { return boot.mode === 'local' ? Promise.reject(new Error(tr('Esta copia no está conectada a las demás apps', 'This copy is not connected to the other apps'))) : null; };
  function things(q) { q = Object.assign({ limit: 60 }, typeof q === 'string' ? { type: q } : q || {}); Object.keys(q).forEach(function (k) { if (q[k] === undefined || q[k] === null || q[k] === '') delete q[k]; }); return away() || http(boot.api + '/things', { query: q }).then(function (r) { return r.things || []; }); }
  function readThing(uri, as) { uri = uri && uri.uri || uri; return away() || http(boot.api + '/thing', { query: Object.assign({ uri: uri }, as ? { as: as } : {}) }).then(function (r) { return r.json !== undefined ? r.json : r.rows !== undefined ? r.rows : r.text !== undefined ? r.text : r; }); }
  function callApp(app, tool, args) { var two = typeof tool !== 'string' && /^([\w-]+)[./]([\w-]+)$/.exec(app); if (two) { args = tool; app = two[1]; tool = two[2]; } return away() || http(boot.api + '/call', { body: { app: app, tool: tool, args: args || {} } }).then(function (r) { return r.result; }); }
  function sendTo(what, to, o) { what = typeof what === 'string' ? (/^hoard:\/\//.test(what) ? { uri: what } : /^https?:\/\/\S+$/.test(what) ? { url: what } : { text: what }) : what && what.uri ? { uri: what.uri } : { json: what }; return away() || http(boot.api + '/send', { body: Object.assign({}, what, { to: to }, o || {}) }); }
  function askModel(prompt, o) { return away() || http(boot.api + '/ask', { body: Object.assign({ prompt: String(prompt) }, o || {}) }).then(function (r) { return r.json !== undefined && r.json !== null ? r.json : r.text; }); }
  function notify(text, o) { var s = saying(text, o); text = s[0]; o = s[1]; return away() || http(boot.api + '/notify', { body: Object.assign({ text: text }, o || {}) }); }
  function remind(key, o) {
    if (key && typeof key === 'object') { o = key; key = o.key || o.text || o.title; } if (typeof o === 'string' || typeof o === 'number') o = typeof o === 'number' ? { minutes: o } : { at: o };
    o = Object.assign({ text: String(key) }, o); if (!o.at && (o.when || o.date)) o.at = o.when || o.date; return boot.mode === 'server' ? http(boot.api + '/remind', { body: Object.assign({ key: String(key) }, o) }).catch(function () { /* the page still tells */ }) : Promise.resolve(); }
  function forget(key) { return boot.mode === 'server' ? http(boot.api + '/remind', { body: { key: String(key), off: true } }).catch(function () { /* nothing to stop */ }) : Promise.resolve(); }
  function openThing(uri) { uri = uri && uri.uri || uri; if (boot.mode !== 'server') toast(tr('Se abriría ', 'It would open ') + uri); else http(boot.api + '/open', { query: matchMedia('(pointer:coarse)').matches ? { uri: uri, phone: 1 } : { uri: uri } }).then(function (r) { if (r.url) window.open(r.url, '_blank', 'noopener'); }, function (e) { toast(e.message, { bad: true }); }); }
  function useLoad(fn, deps) {
    var st = useState({ value: undefined, loading: true, error: null }), n = useRef(0);
    var go = useCallback(function () { var me = ++n.current; st[1](function (s) { return Object.assign({}, s, { loading: true, error: null }); }); Promise.resolve().then(fn).then(function (v) { if (me === n.current) st[1]({ value: v, loading: false, error: null }); }, function (e) { if (me === n.current) st[1](function (s) { return { value: s.value, loading: false, error: e.message || String(e) }; }); }); }, deps || []);
    useEffect(function () { go(); return function () { n.current++; }; }, deps || []); return Object.assign({ reload: go }, st[0]);
  }
  /** What another app has. The last answer is kept with the app, so the list is there at once and also with that app stopped. */
  function useThings(q) {
    var key = 'things:' + JSON.stringify(q || {}), kept = useValue(key, null), got = useLoad(function () { return things(q); }, [key]);
    useEffect(function () { if (got.value && JSON.stringify(got.value) !== JSON.stringify(kept[0])) write([{ k: key, t: 'put', v: got.value }], 'quiet'); }, [got.value]);
    var list = Array.from(got.value || kept[0] || []); list.loading = got.loading && !list.length; list.error = list.length ? null : got.error; list.stale = !!got.error; list.reload = got.reload; return list;
  }
  function useThing(uri, as) { var got = useLoad(function () { return uri ? readThing(uri, as) : null; }, [uri && uri.uri || uri, as]); return { data: got.value, loading: got.loading, error: got.error, reload: got.reload }; }
  function savePhoto(file) {
    return new Promise(function (ok, no) {
      var url = URL.createObjectURL(file), im = new Image(); im.onerror = function () { no(new Error(tr('No es una imagen que se pueda leer', 'This picture cannot be read'))); };
      im.onload = function () { var k = Math.min(1, 1600 / Math.max(im.width, im.height)), c = document.createElement('canvas'); c.width = Math.round(im.width * k); c.height = Math.round(im.height * k); c.getContext('2d').drawImage(im, 0, 0, c.width, c.height); URL.revokeObjectURL(url); ok(c.toDataURL('image/jpeg', .84)); }; im.src = url;
    }).then(function (data) { return boot.mode === 'server' ? http(boot.api + '/files', { body: { data: data } }).then(function (r) { return r.file; }) : data; });
  }
  function fileUrl(v) { return !v ? '' : /^(data:|https?:|blob:|\/)/.test(v) ? v : boot.files && boot.files[v] ? boot.files[v] : boot.api + '/files/' + encodeURIComponent(v); }

  /* ---------- telling the person ---------- */
  var toasts = [], drawToasts = null, tn = 0;
  /** What is said, when it comes inside an object: `toast({ text })`, `sure({ title, detail })`. */
  function saying(x, o) { if (!x || typeof x !== 'object' || x.type || Array.isArray(x)) return [x, o || {}]; var rest = Object.assign({}, x, o || {}); delete rest.text; delete rest.title; return [x.text || x.title || x.message || '', rest]; }
  function toast(text, o) {
    o = saying(text, o); text = o[0]; o = o[1]; var t = { n: ++tn, text: text, bad: o.bad, undo: o.undo && undoStack.length, action: o.action, run: o.run }; toasts = toasts.slice(-2).concat([t]); if (drawToasts) drawToasts();
    setTimeout(function () { drop(t.n); }, o.ms || (o.undo ? 6000 : 4000)); return t;
  }
  function drop(n) { toasts = toasts.filter(function (t) { return t.n !== n; }); if (drawToasts) drawToasts(); }
  var audio = null;
  function beep(times, freq) {
    try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); range(times || 1).forEach(function (i) { var o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime + i * .28; o.frequency.value = freq || 660; g.gain.setValueAtTime(.0001, t); g.gain.exponentialRampToValueAtTime(.18, t + .015); g.gain.exponentialRampToValueAtTime(.0001, t + .22); o.connect(g).connect(audio.destination); o.start(t); o.stop(t + .24); }); } catch (e) { /* silent */ }
    try { if (navigator.vibrate && navigator.userActivation && navigator.userActivation.hasBeenActive) navigator.vibrate(60); } catch (e) { /* none */ }
  }
  function copyText(text) { var done = function () { toast(tr('Copiado', 'Copied')); }; return navigator.clipboard && window.isSecureContext ? navigator.clipboard.writeText(text).then(done) : new Promise(function (ok) { var a = document.createElement('textarea'); a.value = text; a.style.cssText = 'position:fixed;opacity:0'; document.body.appendChild(a); a.select(); document.execCommand('copy'); a.remove(); done(); ok(); }); }
  function saveFile(name, text, type) { var a = document.createElement('a'); a.href = URL.createObjectURL(text instanceof Blob ? text : new Blob([typeof text === 'string' ? text : JSON.stringify(text, null, 2)], { type: type || 'text/plain;charset=utf-8' })); a.download = name; document.body.appendChild(a); a.click(); a.remove(); setTimeout(function () { URL.revokeObjectURL(a.href); }, 4000); }
  function toCsv(rows, columns) { columns = (columns || Object.keys((rows || [])[0] || {})).map(function (c) { return typeof c === 'string' ? { key: c, label: c } : c; }); var q = function (v) { v = v === null || v === undefined ? '' : typeof v === 'number' && ES ? String(v).replace('.', ',') : typeof v === 'object' ? JSON.stringify(v) : String(v); return /[";\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; }; return '\ufeff' + [columns.map(function (c) { return q(c.label || c.key); })].concat((rows || []).map(function (r) { return columns.map(function (c) { return q(c.get ? c.get(r) : r[c.key]); }); })).map(function (r) { return r.join(';'); }).join('\r\n'); }

  /* dialogs: sure() and askFor() answer with a promise */
  var dialogs = [], drawDialogs = null;
  function open(d) { return new Promise(function (ok) { d.n = ++tn; d.from = document.activeElement; d.done = function (v) { dialogs = dialogs.filter(function (x) { return x !== d; }); drawDialogs(); if (d.from && d.from.focus) d.from.focus(); ok(v); }; dialogs = dialogs.concat([d]); if (drawDialogs) drawDialogs(); }); }
  function sure(text, o) { var s = saying(text, o); return open(Object.assign({}, s[1], { kind: 'sure', text: s[0] })); }
  function askFor(title, fields, o) { if (title && title.fields) { o = title; fields = title.fields; title = title.title; } return open(Object.assign({ kind: 'form', title: title, fields: fields }, o || {})); }

  /* ---------- pieces of the page ---------- */
  var cx = function () { return Array.prototype.filter.call(arguments, Boolean).join(' '); };
  var ALIAS = { trash: 'trash-2', edit: 'pencil', undo: 'undo-2', redo: 'redo-2', reset: 'rotate-ccw', more: 'ellipsis', delete: 'trash-2', remove: 'trash-2', add: 'plus', close: 'x', done: 'check', home: 'house', cart: 'shopping-cart', book: 'book-open', game: 'gamepad-2', gamepad: 'gamepad-2', tree: 'tree-pine', flower: 'flower-2', water: 'droplet', fire: 'flame', dice: 'dices', wheel: 'ferris-wheel', bag: 'luggage', suitcase: 'luggage', chart: 'chart-column', 'bar-chart': 'chart-column', 'bar-chart-3': 'chart-column', grid: 'layout-grid', stop: 'square', 'alert-triangle': 'circle-alert', 'alert-circle': 'circle-alert', 'check-circle': 'circle-check', filament: 'spool', washer: 'washing-machine', 'more-horizontal': 'ellipsis', 'help-circle': 'info', stopwatch: 'timer', alarm: 'alarm-clock', location: 'map-pin', print: 'printer', share: 'share-2', volume: 'volume-2', money: 'euro', food: 'utensils', write: 'pen-line', pen: 'pen-line', note: 'sticky-note', notes: 'notebook-pen', cook: 'chef-hat', clothes: 'shirt', person: 'user', people: 'users', photo: 'image', shop: 'store', train: 'train-front', shower: 'shower-head', light: 'lightbulb', random: 'shuffle', gem: 'sparkles', 'paint-brush': 'paintbrush', cube: 'cuboid' };
  function Icon(p) {
    var n = String(p.name || p.icon || ''), d = ICONS[n] || ICONS[ALIAS[n]]; if (!d) { if (n) console.warn('icon', n); return null; }
    return V.h('svg', { class: cx('k-ic', p.class), viewBox: '0 0 24 24', width: p.size || 16, height: p.size || 16, 'aria-hidden': 'true', dangerouslySetInnerHTML: { __html: d } });
  }
  function Button(p) {
    var st = useState(false), busy = st[0], alive = useRef(true); useEffect(function () { return function () { alive.current = false; }; }, []);
    var bare = !p.children || (Array.isArray(p.children) && !p.children.some(function (c) { return c !== null && c !== undefined && c !== false && c !== ''; }));
    var click = function (e) {
      var go = function () { var r = p.onClick && p.onClick(e); if (r && r.then) { st[1](true); var end = function () { if (alive.current) st[1](false); }; r.then(end, function (x) { end(); toast((x && x.message) || String(x), { bad: true }); problem('error', x && x.message || x); }); } };
      if (p.sure) sure(p.sure, { yes: typeof p.children === 'string' ? p.children : undefined, danger: p.danger }).then(function (y) { if (y) go(); }); else go();
    };
    useKey(p.keys, function () { if (!p.disabled && !busy) click({}); }, !p.keys);
    var label = p.label || (bare ? p.title : null);
    return h('button', { type: p.submit ? 'submit' : 'button', class: cx('h-btn', p.main && 'h-btn-1', p.danger && 'h-btn-x', p.quiet && 'h-btn-0', p.small && 'h-btn-s', bare && !p.label && 'h-btn-i', p.big && 'k-btn-g', p.wide && 'k-ancho', p.class), disabled: !!p.disabled || busy, 'aria-pressed': p.on === undefined ? undefined : String(!!p.on), 'aria-label': label || undefined, title: p.title || undefined, style: p.style, onClick: p.submit && !p.onClick ? undefined : click },
      p.icon && V.h(Icon, { name: p.icon, size: p.big ? 20 : 16 }), p.children || p.label, p.keys && !p.small ? V.h('kbd', { class: 'h-tecl' }, keyName(p.keys)) : null);
  }
  function keyName(k) { return { ' ': tr('Espacio', 'Space'), Enter: tr('Intro', 'Enter'), ArrowUp: '↑', ArrowDown: '↓', ArrowLeft: '←', ArrowRight: '→' }[k] || String(k).toUpperCase(); }
  function useKey(key, fn, off) {
    var f = useRef(fn); f.current = fn;
    useEffect(function () {
      if (off || !key) return; var on = function (e) { if (e.ctrlKey || e.metaKey || e.altKey || dialogs.length || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable) return; if ([].concat(key).some(function (k) { return k.length === 1 ? e.key.toLowerCase() === k.toLowerCase() : e.key === k; })) { if (e.target.tagName === 'BUTTON' && (e.key === ' ' || e.key === 'Enter')) return; e.preventDefault(); f.current(e); } };
      window.addEventListener('keydown', on); return function () { window.removeEventListener('keydown', on); };
    }, [key, off]);
  }
  function Row(p) { return h('div', { class: cx('k-fila', p.end && 'k-fin', p.between && 'k-entre', p.nowrap && 'k-junta', p.top && 'k-alto', p.class), style: p.style }, p.children); }
  function Stack(p) { return h('div', { class: cx('k-pila', p.tight && 'k-prieta', p.class), style: p.style }, p.children); }
  function Grid(p) { return h('div', { class: cx('k-rejilla', p.class), style: { '--min': (p.min || 160) + 'px' } }, p.children); }
  function Split(p) { return h('div', { class: 'k-dos', style: p.width ? { '--lado': p.width + 'px' } : undefined }, h('div', { class: 'k-pila' }, p.children), h('aside', { class: 'k-pila k-lado' }, p.side)); }
  function Section(p) {
    var st = p.fold ? useValue('fold:' + (p.id || p.title), p.fold === 'closed') : [false, null], shut = st[0];
    return h('section', { class: 'k-seccion' }, (p.title || p.action) && h('header', { class: 'k-cab' }, p.fold ? h('button', { class: 'k-pliega', 'aria-expanded': String(!shut), onClick: function () { st[1](!shut); } }, V.h(Icon, { name: shut ? 'chevron-right' : 'chevron-down', size: 14 }), h('h2', null, p.title)) : h('h2', null, p.title), p.count !== undefined ? h('small', null, num(p.count)) : null, p.detail ? h('small', null, p.detail) : null, h('span', { class: 'h-crece' }), p.action), shut ? null : p.children);
  }
  function Text(p) { return h('p', { class: cx('k-texto', p.quiet && 'k-flojo', p.small && 'k-chico', p.reading && 'k-lee', p.strong && 'k-fuerte'), 'data-look': p.reading ? 'content' : undefined }, p.children); }
  function Paper(p) { return h('div', { class: 'h-hoja k-papel', 'data-look': 'content' }, p.title && h('h2', null, p.title), p.children || p.text); }
  function Big(p) {
    return h('div', { class: cx('k-grande', p.tone && 'k-' + p.tone, p.center && 'k-centro'), 'data-look': 'content' }, h('b', { style: p.size ? { fontSize: p.size + 'px' } : undefined }, p.value === undefined ? p.children : typeof p.value === 'number' ? num(p.value) : p.value, p.unit && h('i', null, ' ' + p.unit)), p.label && h('span', null, p.label), p.detail && h('small', null, p.detail));
  }
  function Facts(p) { var rows = p.items || p.of || []; if (!Array.isArray(rows)) rows = Object.keys(rows).map(function (k) { return { label: k, value: rows[k] }; }); rows = rows.map(function (r) { return Array.isArray(r) ? { label: r[0], value: r[1] } : r; }); return h('dl', { class: cx('k-datos', p.wide && 'k-tira') }, rows.filter(Boolean).map(function (r, i) { return h('div', { key: i }, h('dt', null, r.label), h('dd', { class: r.tone ? 'k-' + r.tone : undefined }, typeof r.value === 'number' ? num(r.value) : r.value)); })); }
  function Badge(p) { return h('span', { class: cx('h-ins', { on: 'h-ins-on', wait: 'h-ins-on', bad: 'h-ins-x', danger: 'h-ins-x', good: 'h-ins-ok', ok: 'h-ins-ok' }[p.tone]) }, p.children || p.label); }
  function Empty(p) { return h('div', { class: 'h-vacio k-vacio' }, h('b', null, p.title || p.children), p.detail && h('span', null, p.detail), p.action); }
  function Notice(p) { return h('div', { class: cx('h-aviso', 'k-aviso', p.bad && 'k-aviso-x') }, h('span', { class: 'h-crece' }, p.children || p.text), p.action); }
  function Loading(p) { return h('span', { class: 'h-carga' }, p.children || p.text || tr('Leyendo', 'Reading')); }

  function ListView(p) {
    var of = p.of || p.items || [], draw = p.item || p.render || (typeof p.children === 'function' ? p.children : Array.isArray(p.children) && typeof p.children[0] === 'function' ? p.children[0] : null);
    var st = useState(p.limit || 60), shown = Array.from(of).slice(0, st[0]), drag = useRef(null);
    if (!of.length) return p.empty === undefined ? h(Empty, { title: tr('Nada todavía', 'Nothing yet') }) : typeof p.empty === 'string' ? h('p', { class: 'k-nada' }, p.empty) : p.empty;
    var rows = shown.map(function (x, i) {
      var node = draw ? draw(x, i) : h(Item, { title: typeof x !== 'object' || !x ? String(x) : x.title || x.text || x.name || x.titulo || x.nombre || x.texto || Object.keys(x).filter(function (k) { return !/^(id|at|pos)$/.test(k) && typeof x[k] === 'string'; }).map(function (k) { return x[k]; })[0] || '' }), key = x && x.id !== undefined ? x.id : i;
      if (!p.reorder || !of.move) return h('li', { key: key }, node);
      return h('li', { key: key, class: 'k-mueve', 'data-i': i }, h('button', { class: 'k-asa', 'aria-label': tr('Mover', 'Move'), title: tr('Arrastra para mover', 'Drag to move'), onPointerDown: function (e) { dragRow(e, of, x, drag); }, onKeyDown: function (e) { if (e.key === 'ArrowUp' || e.key === 'ArrowDown') { e.preventDefault(); of.move(x, i + (e.key === 'ArrowUp' ? -1 : 1)); } } }, V.h(Icon, { name: 'grip-vertical', size: 14 })), node);
    });
    return h('div', null, h('ul', { class: cx('k-lista', p.plain && 'k-lisa') }, rows), of.length > st[0] && h('button', { class: 'h-btn h-btn-0 k-mas', onClick: function () { st[1](st[0] + 100); } }, tr('Ver más', 'Show more') + ' (' + num(of.length - st[0]) + ')'));
  }
  function dragRow(e, list, item) {
    var li = e.currentTarget.closest('li'), ul = li.parentNode, y0 = e.clientY, to = null; e.preventDefault(); e.currentTarget.setPointerCapture(e.pointerId); li.classList.add('k-lleva');
    var move = function (ev) { li.style.transform = 'translateY(' + (ev.clientY - y0) + 'px)'; var rows = Array.from(ul.children), at = 0; rows.forEach(function (r) { if (r !== li) { var b = r.getBoundingClientRect(); if (ev.clientY > b.top + b.height / 2) at++; } }); to = at; };
    var up = function () { li.classList.remove('k-lleva'); li.style.transform = ''; window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); window.removeEventListener('pointercancel', up); if (to !== null) list.move(item, to); };
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', up); window.addEventListener('pointercancel', up);
  }
  function Item(p) {
    var body = [p.photo && h('img', { class: 'k-mini', src: fileUrl(p.photo), alt: '' }), p.icon && V.h(Icon, { name: p.icon }), h('span', { class: 'k-item-t' }, h('b', { class: p.done ? 'k-hecho' : undefined }, p.title), p.detail !== undefined && p.detail !== null && p.detail !== '' && h('small', null, p.detail))];
    return h('div', { class: cx('k-item', p.on && 'k-item-on'), 'aria-current': p.on ? 'true' : undefined },
      p.onCheck && h('input', { type: 'checkbox', class: 'h-cas', checked: !!(p.done || p.checked), 'aria-label': typeof p.title === 'string' ? p.title : tr('Hecho', 'Done'), onChange: function (e) { p.onCheck(e.target.checked); } }),
      p.onClick ? h('button', { class: 'k-item-c', onClick: p.onClick }, body) : h('div', { class: 'k-item-c' }, body),
      p.after !== undefined && p.after !== null && h('span', { class: 'k-item-d' }, p.after), p.actions,
      p.onEdit && h('button', { class: 'h-btn h-btn-0 h-btn-i k-tenue', 'aria-label': tr('Editar', 'Edit') + (typeof p.title === 'string' ? ' ' + p.title : ''), onClick: p.onEdit }, V.h(Icon, { name: 'pencil', size: 15 })),
      p.onRemove && h('button', { class: 'h-btn h-btn-0 h-btn-i k-tenue', 'aria-label': tr('Eliminar', 'Remove') + (typeof p.title === 'string' ? ' ' + p.title : ''), onClick: function () { p.onRemove(); } }, V.h(Icon, { name: 'trash-2', size: 15 })));
  }

  /* fields */
  function optionsOf(o) { return (Array.isArray(o) ? o : Object.keys(o || {}).map(function (k) { return { value: k, label: o[k] }; })).map(function (x) { return typeof x === 'object' && x !== null ? { value: x.value !== undefined ? x.value : x.id !== undefined ? x.id : x.label, label: x.label || x.title || x.name || String(x.value), icon: x.icon } : { value: x, label: String(x) }; }); }
  function NumberBox(p) {
    var show = function (v) { return v === null || v === undefined || v === '' ? '' : ES ? String(v).replace('.', ',') : String(v); }, st = useState(show(p.value)), last = useRef(p.value);
    if (last.current !== p.value) { last.current = p.value; if (toNumber(st[0]) !== p.value) st[1](show(p.value)); }
    return h('span', { class: 'k-num' }, h('input', { id: p.id, class: 'h-campo', inputmode: p.step && p.step % 1 === 0 ? 'numeric' : 'decimal', autocomplete: 'off', placeholder: p.placeholder, value: st[0], 'aria-label': p.aria, 'aria-invalid': p.invalid ? 'true' : undefined, onInput: function (e) { st[1](e.target.value); var n = toNumber(e.target.value); if (n !== null || !e.target.value.trim()) { last.current = n; p.onChange(n); } }, onKeyDown: function (e) { if (e.key === 'ArrowUp' || e.key === 'ArrowDown') { e.preventDefault(); var n = clamp(+((toNumber(st[0]) || 0) + (e.key === 'ArrowUp' ? 1 : -1) * (p.step || 1)).toFixed(6), p.min === undefined ? -Infinity : p.min, p.max === undefined ? Infinity : p.max); p.onChange(n); } }, onBlur: function () { var n = toNumber(st[0]); if (n !== null) { var c = clamp(n, p.min === undefined ? -Infinity : p.min, p.max === undefined ? Infinity : p.max); if (c !== n) p.onChange(c); st[1](show(c)); } } }), p.unit && h('i', null, p.unit));
  }
  function Control(p) {
    var t = p.type || (p.options ? 'choice' : typeof p.value === 'number' ? 'number' : typeof p.value === 'boolean' ? 'check' : 'text'), on = p.onChange || function () {}, base = { id: p.id, class: 'h-campo', value: p.value === undefined || p.value === null ? '' : p.value, placeholder: p.placeholder, 'aria-label': p.aria, 'aria-invalid': p.invalid ? 'true' : undefined, disabled: p.disabled };
    if (t === 'number' || t === 'money') return h(NumberBox, Object.assign({}, p, { onChange: on, unit: p.unit || (t === 'money' ? '€' : undefined) }));
    if (t === 'choice' || t === 'select') { var o = optionsOf(p.options); return h('select', Object.assign({}, base, { class: 'h-sel', onChange: function (e) { on(o[+e.target.value - 1] ? o[+e.target.value - 1].value : null); }, value: String(o.findIndex(function (x) { return x.value === p.value; }) + 1) }), (p.placeholder !== undefined || !o.some(function (x) { return x.value === p.value; })) && h('option', { value: '0' }, p.placeholder || tr('Elegir', 'Choose')), o.map(function (x, i) { return h('option', { key: i, value: String(i + 1) }, x.label); })); }
    if (t === 'check' || t === 'switch') return h('input', { id: p.id, type: 'checkbox', class: 'h-int', checked: !!p.value, 'aria-label': p.aria, disabled: p.disabled, onChange: function (e) { on(e.target.checked); } });
    if (t === 'long' || t === 'textarea') return h('textarea', Object.assign({}, base, { rows: p.rows || 3, onInput: function (e) { on(e.target.value); } }));
    if (t === 'photo') return h(Photo, { value: p.value, onChange: on });
    if (t === 'thing') return h(PickThing, { value: p.value, onChange: on, type: p.of || p.thing, app: p.app });
    if (t === 'color') return h('input', { id: p.id, type: 'color', class: 'k-color', value: p.value || '#c2c1bd', 'aria-label': p.aria, onInput: function (e) { on(e.target.value); } });
    if (t === 'tags') return h('input', Object.assign({}, base, { value: Array.isArray(p.value) ? p.value.join(', ') : p.value || '', onChange: undefined, onBlur: function (e) { on(e.target.value.split(',').map(function (x) { return x.trim(); }).filter(Boolean)); } }));
    return h('input', Object.assign({}, base, { type: { date: 'date', time: 'time', month: 'month', datetime: 'datetime-local', email: 'email', url: 'url', tel: 'tel', password: 'password' }[t] || 'text', autocomplete: 'off', onInput: function (e) { on(e.target.value); }, onKeyDown: p.onEnter ? function (e) { if (e.key === 'Enter') p.onEnter(e.target.value); } : undefined }));
  }
  function Field(p) {
    var id = useMemo(function () { return 'f' + uid(); }, []);
    return h('div', { class: cx('k-campo', p.wide && 'k-campo-a', p.type === 'check' && 'k-campo-c') }, p.label && h('label', { for: id }, p.label), h('div', { class: 'k-campo-v' }, h(Control, Object.assign({}, p, { id: id, invalid: !!p.error })), p.error && h('div', { class: 'h-error' }, p.error)));
  }
  function fieldList(f) { return (Array.isArray(f) ? f : Object.keys(f || {}).map(function (k) { return Object.assign({ name: k }, typeof f[k] === 'string' ? { label: f[k] } : f[k]); })).map(function (x) { return typeof x === 'string' ? { name: x, label: x } : Object.assign({}, x, { name: x.name || x.key || x.id || x.label }); }); }
  function blank(fields, value) { var o = {}; fields.forEach(function (f) { var v = value && value[f.name] !== undefined ? value[f.name] : f.value !== undefined ? f.value : f['default']; o[f.name] = typeof v === 'function' ? v() : v !== undefined ? v : f.type === 'check' ? false : f.type === 'date' && f.required ? dayKey() : f.type === 'number' || f.type === 'money' || f.options ? null : f.type === 'tags' ? [] : ''; }); return o; }
  function Form(p) {
    var fields = fieldList(p.fields), st = useState(function () { return blank(fields, p.value); }), v = st[0], er = useState({}), box = useRef(null);
    var submit = function (e) {
      if (e && e.preventDefault) e.preventDefault(); var bad = {};
      fields.forEach(function (f) { var x = v[f.name]; if (f.required && (x === '' || x === null || x === undefined || (Array.isArray(x) && !x.length))) bad[f.name] = f.type === 'choice' || f.options ? tr('Elige una opción', 'Choose one') : f.type === 'number' || f.type === 'money' ? tr('Escribe un número', 'Write a number') : tr('Falta esto', 'This is missing'); else if (f.check) { var m = f.check(x, v); if (m && m !== true) bad[f.name] = m; } });
      er[1](bad); if (Object.keys(bad).length) { var first = box.current.querySelector('[aria-invalid=true],.h-campo'); if (first) first.focus(); return; }
      var out = Object.assign({}, v); fields.forEach(function (f) { if (typeof out[f.name] === 'string') out[f.name] = out[f.name].trim(); });
      var r = (p.onSave || p.onSubmit || function () {})(out); if (r === false) return; if (!p.value || p.keep === false) st[1](blank(fields, p.value)); if (!p.value && box.current) { var f0 = box.current.querySelector('input:not([type=checkbox]),textarea,select'); if (f0 && !matchMedia('(pointer:coarse)').matches) f0.focus(); }
    };
    return h('form', { ref: box, class: cx('k-forma', p.inline && 'k-forma-l'), onSubmit: submit, noValidate: true }, fields.map(function (f) { return h(Field, Object.assign({ key: f.name }, f, { value: v[f.name], error: er[0][f.name], aria: p.inline ? f.label : undefined, onChange: function (x) { st[1](function (o) { var n = Object.assign({}, o); n[f.name] = x; return n; }); if (er[0][f.name]) er[1]({}); } })); }), p.children, h('div', { class: 'k-fila k-fin k-forma-p' }, p.onCancel && h(Button, { onClick: p.onCancel }, tr('Cancelar', 'Cancel')), h(Button, { main: p.main !== false, submit: true, icon: p.icon }, p.save || (p.value ? tr('Guardar', 'Save') : tr('Añadir', 'Add')))));
  }
  function Add(p) {
    var st = useState(''), go = function (e) { e.preventDefault(); var t = st[0].trim(); if (!t) return; st[1](''); p.onAdd(t); };
    return h('form', { class: 'k-anade', onSubmit: go }, h('input', { class: 'h-campo', value: st[0], placeholder: p.placeholder || tr('Añadir', 'Add'), 'aria-label': p.placeholder || p.label || tr('Añadir', 'Add'), autocomplete: 'off', enterkeyhint: 'done', onInput: function (e) { st[1](e.target.value); } }), p.children, h(Button, { submit: true, icon: 'plus', disabled: !st[0].trim() }, p.save || tr('Añadir', 'Add')));
  }
  /** A control that says what it is for above it; inside a row of a list the row says it. */
  function labelled(p, node) { return p.label ? h('div', { class: 'k-campo k-rotulo' }, h('span', { 'aria-hidden': 'true' }, p.label), node) : node; }
  function Choice(p) {
    var o = optionsOf(p.options), long = p.as === 'select' || o.length > 6 || o.reduce(function (t, x) { return t + String(x.label).length + 3; }, 0) > 52;
    if (long) return labelled(p, h(Control, { type: 'choice', options: p.options, value: p.value, onChange: p.onChange, aria: p.label }));
    return labelled(p, h('div', { class: 'h-seg k-seg', role: 'group', 'aria-label': p.label }, o.map(function (x) { return h('button', { key: String(x.value), 'aria-pressed': String(x.value === p.value), onClick: function () { p.onChange(p.clear && x.value === p.value ? null : x.value); } }, x.icon && V.h(Icon, { name: x.icon, size: 14 }), x.label); })));
  }
  function Check(p) { return h('label', { class: 'k-casilla' }, h('input', { type: 'checkbox', class: 'h-cas', checked: !!p.value, onChange: function (e) { p.onChange(e.target.checked); } }), h('span', { class: p.strike && p.value ? 'k-hecho' : undefined }, p.label || p.children)); }
  function Switch(p) { return h('label', { class: 'k-casilla k-entre' }, h('span', null, p.label || p.children), h('input', { type: 'checkbox', class: 'h-int', checked: !!p.value, onChange: function (e) { p.onChange(e.target.checked); } })); }
  function Slider(p) { var v = p.value === undefined || p.value === null ? p.min || 0 : p.value; return h('label', { class: 'k-desl' }, p.label && h('span', null, p.label), h('input', { type: 'range', class: 'h-des', min: p.min || 0, max: p.max === undefined ? 100 : p.max, step: p.step || 1, value: v, 'aria-label': p.label || p.aria, onInput: function (e) { p.onChange(Number(e.target.value)); } }), h('output', null, p.format ? p.format(v) : num(v) + (p.unit ? ' ' + p.unit : ''))); }
  function Stepper(p) {
    var v = Number(p.value) || 0, s = p.step || 1, go = function (d) { p.onChange(clamp(+(v + d).toFixed(6), p.min === undefined ? -Infinity : p.min, p.max === undefined ? Infinity : p.max)); };
    return labelled(p, h('div', { class: cx('k-paso', p.big && 'k-paso-g'), role: 'group', 'aria-label': p.label }, h('button', { class: 'h-btn h-btn-i', 'aria-label': tr('Quitar', 'Less') + ' ' + s + (p.label ? ' ' + p.label : ''), disabled: p.min !== undefined && v <= p.min, onClick: function () { go(-s); } }, V.h(Icon, { name: 'minus' })), h('output', { 'data-look': p.big ? 'content' : undefined }, p.format ? p.format(v) : num(v)), h('button', { class: 'h-btn h-btn-i', 'aria-label': tr('Sumar', 'More') + ' ' + s + (p.label ? ' ' + p.label : ''), disabled: p.max !== undefined && v >= p.max, onClick: function () { go(s); } }, V.h(Icon, { name: 'plus' }))));
  }
  function Search(p) { return h('input', { type: 'search', class: 'h-campo', value: p.value || '', placeholder: p.placeholder || tr('Buscar', 'Search'), 'aria-label': p.placeholder || tr('Buscar', 'Search'), onInput: function (e) { p.onChange(e.target.value); } }); }
  function matches(text, q) { var f = function (s) { return String(s === undefined || s === null ? '' : typeof s === 'object' ? Object.values(s).join(' ') : s).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase(); }, t = f(text); return f(q).split(/\s+/).every(function (w) { return t.indexOf(w) >= 0; }); }
  function Tabs(p) { var o = optionsOf(p.tabs || p.options); return h('div', { class: 'h-tabs', role: 'tablist' }, o.map(function (x) { return h('button', { key: String(x.value), role: 'tab', 'aria-selected': String(x.value === p.value), onClick: function () { p.onChange(x.value); } }, x.label); })); }
  function Photo(p) {
    var st = useState(false), pickFile = function (e) { var f = e.target.files[0]; e.target.value = ''; if (!f) return; st[1](true); savePhoto(f).then(function (v) { p.onChange(v); }, function (x) { toast(x.message, { bad: true }); }).then(function () { st[1](false); }); };
    return h('div', { class: 'k-foto' }, p.value && h('img', { src: fileUrl(p.value), alt: p.label || '' }), h('div', { class: 'k-fila' }, h('label', { class: 'h-btn' }, V.h(Icon, { name: 'camera' }), st[0] ? tr('Guardando', 'Saving') : p.value ? tr('Cambiar', 'Change') : p.label || tr('Foto', 'Photo'), h('input', { type: 'file', accept: 'image/*', hidden: true, onChange: pickFile })), p.value && h(Button, { quiet: true, onClick: function () { p.onChange(null); } }, tr('Quitar', 'Remove'))));
  }
  function Picture(p) { return h('img', { class: 'k-imagen', src: fileUrl(p.src || p.photo), alt: p.alt || '', loading: 'lazy', style: p.height ? { height: p.height + 'px' } : undefined }); }

  /* figures drawn */
  function useWidth() { var r = useRef(null), st = useState(0); useLayoutEffect(function () { if (!r.current) return; var f = function () { st[1](Math.floor(r.current ? r.current.clientWidth : 0)); }; f(); var o = new ResizeObserver(f); o.observe(r.current); return function () { o.disconnect(); }; }, []); return [r, st[0]]; }
  var TONES = [82, 226, 145, 20, 300, 188, 50, 260].map(function (H) { return 'oklch(var(--k-serie-l) .09 ' + H + ')'; });
  function nice(max) { if (max <= 0) return 1; var p = Math.pow(10, Math.floor(Math.log10(max))), k = [1, 2, 2.5, 5, 10].find(function (x) { return x * p >= max; }); return k * p; }
  function Chart(p) {
    var w = useWidth(), W = w[1], H = p.height || 150, flat = !(Array.isArray(p.data) ? p.data : Object.values(p.data || {})).some(function (x) { return Number(Array.isArray(x) ? x[1] : typeof x === 'object' && x ? x.value !== undefined ? x.value : x.y : x); });
    if (flat && !p.goal && (p.kind || p.type) !== 'parts') H = 44; var kind = p.kind || p.type || 'bars', fmtv = p.format || function (v) { return num(v) + (p.unit ? ' ' + p.unit : ''); }, hot = useState(null);
    var rows = (Array.isArray(p.data) ? p.data : Object.keys(p.data || {}).map(function (k) { return { label: k, value: p.data[k] }; })).map(function (x, i) { if (Array.isArray(x)) x = { label: x[0], value: x[1] }; return typeof x === 'number' ? { label: (p.labels || [])[i] || '', value: x } : { label: x.label !== undefined ? x.label : x.name || '', value: Number(x.value !== undefined ? x.value : x.y) || 0, on: x.on, tone: x.tone }; });
    if (!rows.length) return h(Empty, { title: p.empty || tr('Sin datos todavía', 'No data yet') });
    if (kind === 'parts' || kind === 'pie' || kind === 'donut') { var total = sum(rows, 'value') || 1; return h('div', { class: 'k-partes', role: 'img', 'aria-label': rows.map(function (r) { return r.label + ' ' + fmtv(r.value); }).join(', ') }, h('div', { class: 'k-partes-b', 'data-look': 'data' }, rows.map(function (r, i) { return r.value > 0 && h('i', { key: i, title: r.label + ': ' + fmtv(r.value), style: { flexGrow: r.value, background: TONES[i % TONES.length] } }); })), h('ul', null, rows.map(function (r, i) { return h('li', { key: i }, h('i', { 'data-look': 'data', style: { background: TONES[i % TONES.length] } }), h('span', null, r.label), h('b', null, fmtv(r.value)), h('small', null, pct(r.value / total))); }))); }
    var min = Math.min(0, Math.min.apply(null, rows.map(function (r) { return r.value; }))), max = nice(Math.max(p.goal || 0, Math.max.apply(null, rows.map(function (r) { return r.value; })) || 0)), L = Math.max(26, String(num(max)).length * 7 + 8), B = 20, T = 14, iw = Math.max(10, W - L - 4), ih = H - B - T, y = function (v) { return T + ih - (v - min) / ((max - min) || 1) * ih; }, bw = iw / rows.length, x = function (i) { return L + bw * i + bw / 2; };
    var empty = max === 1 && !rows.some(function (r) { return r.value; }), whole = rows.every(function (r) { return r.value % 1 === 0; });
    var every = Math.max(1, Math.ceil(rows.reduce(function (m, r) { return Math.max(m, String(r.label).length); }, 1) * 6.6 / bw)), line = rows.map(function (r, i) { return (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(r.value).toFixed(1); }).join('');
    return h('figure', { ref: w[0], class: 'k-graf', style: { height: H + 'px' } }, W > 0 && V.h('svg', { width: W, height: H, role: 'img', 'aria-label': (p.label ? p.label + ': ' : '') + rows.map(function (r) { return r.label + ' ' + fmtv(r.value); }).slice(0, 40).join(', '), 'data-look': 'data', onPointerLeave: function () { hot[1](null); } },
      (empty ? [0] : [0, .5, 1]).map(function (k) { var v = min + (max - min) * k; return V.h('g', { key: k }, V.h('line', { x1: L, x2: W - 2, y1: y(v), y2: y(v), class: k ? 'k-guia' : 'k-suelo' }), V.h('text', { x: L - 6, y: y(v) + 4, class: 'k-eje', 'text-anchor': 'end' }, v % 1 && (whole || max >= 5 && max < 50) ? '' : num(v, max < 5 && !whole ? 1 : 0))); }),
      kind === 'bars' ? rows.map(function (r, i) { var a = y(Math.max(0, r.value)), b = y(Math.min(0, r.value)), bwid = Math.min(bw * .72, 34); return V.h('rect', { key: i, x: x(i) - bwid / 2, y: a, width: bwid, height: Math.max(r.value ? 1.5 : 0, b - a), rx: 1.5, class: cx('k-vara', (r.on || hot[0] === i) && 'k-vara-on'), style: r.tone ? { fill: TONES[r.tone % TONES.length] } : undefined }); }) : V.h('g', null, kind === 'area' && V.h('path', { class: 'k-area', d: line + 'L' + x(rows.length - 1).toFixed(1) + ' ' + y(min) + 'L' + x(0).toFixed(1) + ' ' + y(min) + 'Z' }), V.h('path', { class: 'k-linea', d: line }), rows.length < 40 && rows.map(function (r, i) { return V.h('circle', { key: i, cx: x(i), cy: y(r.value), r: hot[0] === i ? 4 : 2.5, class: 'k-punto' }); })),
      p.goal ? V.h('line', { x1: L, x2: W - 2, y1: y(p.goal), y2: y(p.goal), class: 'k-meta' }) : null,
      rows.map(function (r, i) { return i % every === 0 && V.h('text', { key: 't' + i, x: x(i), y: H - 5, class: cx('k-eje', r.on && 'k-eje-on'), 'text-anchor': 'middle' }, r.label); }),
      hot[0] !== null && rows[hot[0]] && V.h('text', { class: 'k-valor', x: clamp(x(hot[0]), L + 24, W - 28), y: Math.max(11, y(Math.max(0, rows[hot[0]].value)) - 5), 'text-anchor': 'middle' }, fmtv(rows[hot[0]].value)),
      rows.map(function (r, i) { return V.h('rect', { key: 'h' + i, x: L + bw * i, y: 0, width: bw, height: H, fill: 'transparent', onPointerEnter: function () { hot[1](i); }, onPointerDown: function () { hot[1](i); } }, V.h('title', null, r.label + ': ' + fmtv(r.value))); })));
  }
  function Meter(p) { var v = Number(p.value) || 0, m = Number(p.max === undefined ? 1 : p.max) || 1, f = clamp(v / m, 0, 1); return h('div', { class: 'k-medida' }, (p.label || p.detail) && h('div', { class: 'k-fila k-entre' }, h('span', null, p.label), h('small', null, p.detail !== undefined ? p.detail : num(v) + ' / ' + num(m))), h('div', { class: cx('h-prog', !p.active && 'h-neutro', p.tone && 'k-' + p.tone), role: 'meter', 'aria-valuenow': v, 'aria-valuemin': 0, 'aria-valuemax': m, 'aria-label': p.label || p.aria || tr('Medida', 'Measure'), style: { '--v': f } })); }
  function Month(p) {
    var st = useState(function () { return monthKey(p.month); }), m = st[0], days = monthDays(m), first = (toDate(days[0]).getDay() + 6) % 7, marks = p.marks || {}, top = Math.max.apply(null, [1].concat(Object.keys(marks).map(function (k) { return Number(marks[k]) || 0; }))), t = dayKey();
    return h('div', { class: 'k-mes' }, h('div', { class: 'k-fila k-entre' }, h('b', null, day(m, 'month')), h('span', { class: 'k-fila k-junta' }, h(Button, { quiet: true, icon: 'chevron-left', title: tr('Mes anterior', 'Previous month'), onClick: function () { st[1](addMonths(m, -1)); } }), h(Button, { quiet: true, icon: 'chevron-right', title: tr('Mes siguiente', 'Next month'), onClick: function () { st[1](addMonths(m, 1)); } }))),
      h('div', { class: 'k-mes-d' }, range(7).map(function (i) { return h('small', { key: 'w' + i }, day(addDays('2026-01-05', i), 'week').slice(0, 2)); }), range(first).map(function (i) { return h('span', { key: 'e' + i }); }), days.map(function (d) { var v = marks[d], n = v === true ? top : Number(v) || 0, label = day(d, 'long') + (v ? ': ' + (v === true ? tr('sí', 'yes') : typeof v === 'number' ? num(v) : v) : ''); return h(p.onPick ? 'button' : 'span', { key: d, class: cx('k-dia', d === t && 'k-hoy', p.value === d && 'k-dia-on'), 'data-look': n ? 'data' : undefined, title: label, 'aria-label': label, style: n ? { '--n': (.25 + .75 * n / top).toFixed(2) } : undefined, onClick: p.onPick ? function () { p.onPick(d); } : undefined }, String(+d.slice(8))); })));
  }
  function Table(p) {
    var of = p.of || p.rows || [], cols = (Array.isArray(p.columns) ? p.columns : p.columns ? Object.keys(p.columns).map(function (k) { return typeof p.columns[k] === 'object' ? Object.assign({ key: k, label: k }, p.columns[k]) : { key: k, label: p.columns[k] }; }) : Object.keys(of[0] || {}).filter(function (k) { return !/^(id|at|pos)$/.test(k); })).map(function (c) { return typeof c === 'string' ? { key: c, label: c } : c; }), st = useState(typeof p.sort === 'string' ? p.sort : p.sort && p.sort.key ? (/^desc/.test(p.sort.dir || p.sort.order || '') || p.sort.desc ? '-' : '') + p.sort.key : null), s = st[0], can = p.edit !== false && !!of.update;
    var val = function (r, c) { return c.get ? c.get(r) : r[c.key]; }, rows = s ? sortBy(of, function (r) { return val(r, cols.find(function (c) { return c.key === s.replace(/^-/, ''); }) || {}); }, s[0] === '-') : Array.from(of), isNum = function (c) { return c.type === 'number' || c.type === 'money' || c.type === 'percent'; };
    var show = function (c, v) { return v === null || v === undefined || v === '' ? '' : c.format ? c.format(v) : c.type === 'money' ? money(v) : c.type === 'percent' ? pct(v) : c.type === 'number' ? num(v) + (c.unit ? ' ' + c.unit : '') : c.type === 'date' ? day(v) : c.type === 'check' ? (v ? tr('Sí', 'Yes') : '') : v; };
    if (!of.length && !p.add) return typeof p.empty === 'object' && p.empty ? p.empty : h(Empty, { title: p.empty || tr('Nada todavía', 'Nothing yet') });
    return h('div', { class: 'k-tabla' }, h('table', { class: 'h-tabla' }, h('thead', null, h('tr', null, cols.map(function (c) { var on = s && s.replace(/^-/, '') === c.key; return h('th', { key: c.key, class: isNum(c) ? 'h-num' : undefined, style: c.width ? { width: c.width + 'px' } : undefined, 'aria-sort': on ? (s[0] === '-' ? 'descending' : 'ascending') : undefined }, h('button', { class: 'k-orden', onClick: function () { st[1](on && s[0] !== '-' ? '-' + c.key : c.key); } }, c.label || c.key, on ? (s[0] === '-' ? ' ↓' : ' ↑') : '')); }), of.remove && p.remove !== false && h('th', { class: 'k-col-x' }))),
      h('tbody', null, rows.map(function (r, i) { return h('tr', { key: r.id !== undefined ? r.id : i, 'aria-selected': p.value !== undefined ? String(p.value === r.id) : undefined, onClick: p.onPick ? function () { p.onPick(r); } : undefined }, cols.map(function (c) { return h('td', { key: c.key, class: cx(isNum(c) && 'h-num', can && c.edit !== false && !c.get && 'k-edita') }, c.draw ? c.draw(r) : can && c.edit !== false && !c.get ? h(Cell, { c: c, v: r[c.key], show: show, onChange: function (v) { var o = {}; o[c.key] = v; of.update(r.id, o); } }) : show(c, val(r, c))); }), of.remove && p.remove !== false && h('td', { class: 'k-col-x' }, h('button', { class: 'h-btn h-btn-0 h-btn-i k-tenue', 'aria-label': tr('Eliminar fila', 'Remove row'), onClick: function (e) { e.stopPropagation(); of.remove(r); } }, V.h(Icon, { name: 'trash-2', size: 15 })))); })),
      cols.some(function (c) { return c.total; }) && h('tfoot', null, h('tr', null, cols.map(function (c, i) { return h('td', { key: c.key, class: isNum(c) ? 'h-num' : undefined }, c.total ? show(c, typeof c.total === 'function' ? c.total(rows) : sum(rows, function (r) { return val(r, c); })) : i === 0 ? tr('Total', 'Total') : ''); }), of.remove && p.remove !== false && h('td', null)))), p.add && of.add && h('button', { class: 'h-btn h-btn-0 k-mas', onClick: function () { var o = {}; cols.forEach(function (c) { if (!c.get) o[c.key] = c['default'] !== undefined ? c['default'] : c.type === 'check' ? false : isNum(c) ? null : c.type === 'date' ? dayKey() : c.options ? optionsOf(c.options)[0].value : ''; }); of.add(o); } }, V.h(Icon, { name: 'plus' }), typeof p.add === 'string' ? p.add : tr('Añadir fila', 'Add a row')));
  }
  function Cell(p) {
    var c = p.c, st = useState(false), box = useRef(null); useEffect(function () { if (st[0] && box.current) { var f = box.current.querySelector('input,select,textarea'); if (f) { f.focus(); if (f.select) f.select(); } } }, [st[0]]);
    if (c.type === 'check') return h('input', { type: 'checkbox', class: 'h-cas', checked: !!p.v, 'aria-label': c.label || c.key, onChange: function (e) { p.onChange(e.target.checked); } });
    if (!st[0]) return h('button', { class: 'k-celda', onClick: function (e) { e.stopPropagation(); st[1](true); }, 'aria-label': (c.label || c.key) + ': ' + (p.show(c, p.v) || tr('vacío', 'empty')) }, p.show(c, p.v) || '\u00a0');
    return h('span', { ref: box, class: 'k-celda-e', onClick: function (e) { e.stopPropagation(); }, onFocusOut: function () { st[1](false); }, onKeyDown: function (e) { if (e.key === 'Enter' || e.key === 'Escape') { e.preventDefault(); st[1](false); } } }, h(Control, { type: c.type, options: c.options, value: p.v, step: c.step, unit: undefined, onChange: p.onChange, aria: c.label || c.key }));
  }
  function Board(p) {
    var of = p.of || [], by = p.by || 'state', cols = optionsOf(p.columns), over = useState(null), draw = p.card || (typeof p.children === 'function' ? p.children : function (x) { return h('b', null, x.title || x.text || x.name || x.titulo || x.nombre); }), put = function (x, v) { var o = {}; o[by] = v; if (p.onMove) p.onMove(x, v); else of.update(x.id, o); };
    var place = function (x) { var i = cols.findIndex(function (c) { return c.value === x[by]; }); return i < 0 ? 0 : i; };
    return h('div', { class: 'k-tablero', style: { '--n': cols.length } }, cols.map(function (c, ci) {
      var mine = Array.from(of).filter(function (x) { return place(x) === ci; });
      return h('section', { key: String(c.value), class: cx('k-col', over[0] === ci && 'k-col-on'), onDragOver: function (e) { e.preventDefault(); if (over[0] !== ci) over[1](ci); }, onDragLeave: function (e) { if (!e.currentTarget.contains(e.relatedTarget)) over[1](null); }, onDrop: function (e) { e.preventDefault(); over[1](null); var x = Array.from(of).find(function (o) { return String(o.id) === e.dataTransfer.getData('text/plain'); }); if (x) put(x, c.value); } },
        h('header', { class: 'k-cab' }, h('h2', null, c.label), h('small', null, num(mine.length))), mine.map(function (x) {
          return h('article', { key: x.id, class: 'k-ficha', draggable: true, onDragStart: function (e) { e.dataTransfer.setData('text/plain', String(x.id)); e.dataTransfer.effectAllowed = 'move'; } }, h('div', { class: 'k-ficha-c', onClick: p.onPick ? function () { p.onPick(x); } : undefined }, draw(x)), h('div', { class: 'k-ficha-p' }, ci > 0 && h('button', { class: 'h-btn h-btn-0 h-btn-i k-tenue', 'aria-label': tr('Pasar a ', 'Move to ') + cols[ci - 1].label, title: cols[ci - 1].label, onClick: function () { put(x, cols[ci - 1].value); } }, V.h(Icon, { name: 'arrow-left', size: 14 })), ci < cols.length - 1 && h('button', { class: 'h-btn h-btn-0 h-btn-i k-tenue', 'aria-label': tr('Pasar a ', 'Move to ') + cols[ci + 1].label, title: cols[ci + 1].label, onClick: function () { put(x, cols[ci + 1].value); } }, V.h(Icon, { name: 'arrow-right', size: 14 })), h('span', { class: 'h-crece' }), of.remove && p.remove !== false && h('button', { class: 'h-btn h-btn-0 h-btn-i k-tenue', 'aria-label': tr('Eliminar', 'Remove'), onClick: function () { of.remove(x); } }, V.h(Icon, { name: 'trash-2', size: 14 }))));
        }), !mine.length && h('p', { class: 'k-texto k-flojo k-chico' }, tr('Vacía', 'Empty')));
    }));
  }
  function Wheel(p) {
    var given = Array.from(p.options || p.of || []), st = useState({ turn: 0, on: false, at: null, held: null }), s = st[0], alive = useRef(true), sign = JSON.stringify(given.map(function (x) { return x && typeof x === 'object' ? [x.id, x.title, x.label, x.name, x.weight] : x; })), said = useRef(0);
    useEffect(function () { return function () { alive.current = false; }; }, []);
    // The app often takes the winner out of the options: what was spun stays drawn until the next spin or the next edit.
    useEffect(function () { if (s.held && !s.on && Date.now() - said.current > 1000) st[1](Object.assign({}, s, { held: null, at: null })); }, [sign]);
    var raw = s.held || given, o = optionsOf(raw), n = o.length, R = 150;
    if (n < 1) return h(Empty, { title: p.empty || tr('No hay opciones para girar', 'There is nothing to spin') });
    var layout = function (raw, o) { var w = raw.map(function (x) { return x && typeof x === 'object' && x.weight !== undefined ? Math.max(0, Number(x.weight) || 0) : 1; }), total = sum(w) || 1, acc = 0; return o.map(function (x, i) { var a = acc / total * 360; acc += w[i]; return { a: a, b: acc / total * 360, w: w[i], label: String(x.label) }; }); };
    var arcs = layout(raw, o), pt = function (deg, r) { var t = (deg - 90) * Math.PI / 180; return (R + r * Math.cos(t)).toFixed(2) + ' ' + (R + r * Math.sin(t)).toFixed(2); };
    var ms = matchMedia('(prefers-reduced-motion:reduce)').matches ? 10 : boot.mode === 'memory' ? 80 : p.ms || 3400;
    var spin = function () {
      if (s.on || !given.length) return; var arcs = layout(given, optionsOf(given)), arc = pick(arcs, 'w'), i = arcs.indexOf(arc), mid = arc.a + (arc.b - arc.a) * (.2 + .6 * rnd()), turn = s.turn + 360 * 5 + ((360 - mid - s.turn) % 360 + 360) % 360;
      st[1]({ turn: turn, on: true, at: null, held: given }); setTimeout(function () { if (!alive.current) return; said.current = Date.now(); st[1]({ turn: turn, on: false, at: i, held: given }); if (p.onPick) p.onPick(given[i], i); }, ms + 60);
    };
    var cut = function (t, k) { return t.length > k ? t.slice(0, k - 1).trim() + '…' : t; }, base = clamp(Math.round(230 / Math.max(n, 9)), 7, 14);
    return h('div', { class: 'k-ruleta' }, h('div', { class: 'k-ruleta-r' }, V.h('i', { class: 'k-ruleta-p' }), V.h('svg', { viewBox: '0 0 300 300', role: 'img', 'aria-label': tr('Ruleta con ', 'Wheel with ') + plural(n, tr('opción', 'option'), tr('opciones', 'options')), 'data-look': 'content', style: { transform: 'rotate(' + s.turn + 'deg)', transition: s.on ? 'transform ' + ms + 'ms cubic-bezier(.12,.7,.08,1)' : 'none' } }, arcs.map(function (a, i) {
      var m = (a.a + a.b) / 2, fs = clamp(114 / (a.label.length * .55), Math.min(base, 9.5), base);
      return V.h('g', { key: i, class: s.at === i ? 'k-sector-on' : undefined }, n === 1 ? V.h('circle', { cx: R, cy: R, r: R - 2, class: 'k-sector' }) : V.h('path', { class: cx('k-sector', i % 2 && 'k-sector-b', n % 2 && i === n - 1 && 'k-sector-c'), d: 'M' + R + ' ' + R + 'L' + pt(a.a, R - 2) + 'A' + (R - 2) + ' ' + (R - 2) + ' 0 ' + (a.b - a.a > 180 ? 1 : 0) + ' 1 ' + pt(a.b, R - 2) + 'Z' }), n <= 40 && V.h('text', { transform: 'rotate(' + (m - 90) + ' ' + R + ' ' + R + ')', x: R + R - 11, y: R + fs * .35, 'text-anchor': 'end', style: { fontSize: fs + 'px' } }, cut(a.label, Math.floor(118 / (fs * .55)))));
    }), V.h('circle', { cx: R, cy: R, r: 15, class: 'k-eje-c' }))),
      p.result !== false && h('div', { class: 'k-ruleta-s', 'aria-live': 'polite' }, s.at !== null && arcs[s.at] ? h('b', null, arcs[s.at].label) : h('span', null, s.on ? '\u00a0' : plural(n, tr('opción', 'option'), tr('opciones', 'options')))), h(Button, { main: true, onClick: function () { spin(); }, disabled: s.on || !given.length, icon: p.icon || 'shuffle' }, p.label || tr('Girar', 'Spin')));
  }
  function Clock(p) {
    var t = p.of || p.timer; return h('div', { class: 'k-reloj' }, h('div', { class: cx('k-reloj-n', t.running && 'k-vivo'), 'data-look': 'content', role: 'timer' }, clock(t.total && p.up !== true ? Math.ceil(t.left) : t.elapsed)), t.total > 0 && h('div', { class: 'h-prog', style: { '--v': clamp(t.elapsed / t.total, 0, 1) } }),
      p.controls !== false && h('div', { class: 'k-fila' }, h(Button, { main: !t.running, icon: t.running ? 'pause' : 'play', onClick: function () { t.toggle(); } }, t.running ? tr('Pausa', 'Pause') : t.ended ? tr('Otra vez', 'Again') : t.started ? tr('Seguir', 'Go on') : tr('Empezar', 'Start')), t.started && h(Button, { icon: 'rotate-ccw', onClick: function () { t.reset(); } }, tr('Reiniciar', 'Reset'))));
  }
  function Deck(p) {
    var of = Array.from(p.of || []), x = of[0], draw = p.card || (typeof p.children === 'function' ? p.children : null);
    if (!x) return typeof p.empty === 'object' && p.empty ? p.empty : h(Empty, { title: p.empty || tr('No quedan', 'None left') });
    return h('div', { class: 'k-baraja' }, h('div', { class: 'k-carta', key: x.id }, draw ? draw(x) : x.title || x.text), h('div', { class: 'k-fila' }, h(Button, { icon: 'x', keys: 'x', onClick: function () { p.onDiscard(x); } }, p.no || tr('Descartar', 'Discard')), h(Button, { main: true, icon: 'check', keys: 'a', onClick: function () { p.onKeep(x); } }, p.yes || tr('Conservar', 'Keep')), h('span', { class: 'h-crece' }), h('small', { class: 'k-flojo' }, ES ? (of.length === 1 ? 'queda 1' : 'quedan ' + num(of.length)) : num(of.length) + ' left')));
  }
  function UndoButton(p) { var u = useUndo(); return h(Button, { icon: 'undo-2', disabled: !u.canUndo, quiet: p.quiet, onClick: function () { undo(); } }, p.children || tr('Deshacer', 'Undo')); }

  /* things of the other apps */
  function ThingView(p) {
    var uri = p.uri || p.of && p.of.uri, got = useLoad(function () { return uri && boot.mode !== 'local' ? http(boot.api + '/preview', { query: { uri: uri } }) : null; }, [uri]), b = got.value && got.value.blocks && got.value.blocks[0];
    if (got.loading) return h('div', { class: 'h-esq', style: { height: '60px' } }); if (!b) return h('p', { class: 'k-texto k-flojo k-chico' }, got.error || tr('Sin vista previa', 'No preview'));
    if (b.as === 'image' || b.as === 'gallery') { var im = b.as === 'image' ? b : b.images[0]; return im ? h('img', { class: 'k-imagen', src: im.src, alt: im.alt || '', loading: 'lazy' }) : null; }
    if (b.as === 'text' || b.as === 'code') return h('p', { class: 'k-texto k-recorte' }, b.text); if (b.as === 'facts') return h(Facts, { items: b.items.map(function (i) { return { label: i.label && i.label[LANG] || i.label && i.label.es || i.label, value: i.value }; }) });
    if (b.as === 'table') return h(Table, { rows: b.rows.map(function (r) { var o = {}; b.columns.forEach(function (c, i) { o[c] = r[i]; }); return o; }), columns: b.columns }); if (b.as === 'audio') return h('audio', { controls: true, src: b.src }); if (b.as === 'link') return h('a', { href: b.url, target: '_blank', rel: 'noopener' }, b.title || b.url);
    return b.image ? h('img', { class: 'k-imagen', src: b.image, alt: '' }) : null;
  }
  function ThingItem(p) { var x = p.of || p; return h(Item, { title: x.title, detail: p.detail !== undefined ? p.detail : x.summary, after: p.after, onClick: p.onClick || function () { openThing(x.uri); }, on: p.on, actions: p.actions }); }
  function PickThing(p) {
    var st = useState(false), q = useState(''), list = useThings({ type: p.type, app: p.app }), v = p.value;
    return h('div', { class: 'k-elige' }, h('button', { class: 'h-btn k-ancho', onClick: function () { st[1](!st[0]); }, 'aria-expanded': String(st[0]) }, h('span', { class: 'h-crece k-izq' }, v && v.title || p.placeholder || tr('Elegir', 'Choose')), V.h(Icon, { name: 'chevron-down', size: 14 })), st[0] && h('div', { class: 'k-elige-l' }, list.length > 8 && h(Search, { value: q[0], onChange: q[1] }), list.loading ? h(Loading) : list.error ? h('p', { class: 'k-texto k-flojo' }, list.error) : h('div', { class: 'k-elige-r' }, list.filter(function (x) { return !q[0] || matches(x.title + ' ' + (x.summary || ''), q[0]); }).slice(0, 80).map(function (x) { return h('button', { key: x.uri, class: 'h-fila', 'aria-pressed': String(!!v && v.uri === x.uri), onClick: function () { p.onChange({ uri: x.uri, title: x.title }); st[1](false); } }, h('span', { class: 'h-crece' }, x.title), h('small', null, x.app_name || '')); }))));
  }

  /* ---------- the app itself ---------- */
  var shown = null;
  function App(p) {
    var st = useStore('v:tab'), u = useUndo(), tabs = p.tabs && optionsOf(p.tabs), name = p.title || boot.name, dark = useState(root.getAttribute('data-theme') !== 'light');
    useEffect(function () { document.title = name; tell('title', { title: name }); }, [name]);
    useEffect(function () { var s = p.summary === undefined || p.summary === null ? '' : String(p.summary); if (shown !== s) { shown = s; tell('summary', { summary: s }); if (boot.mode === 'server' && s !== (boot.summary || '')) http(boot.api + '/summary', { body: { summary: s } }).catch(function () { /* next time */ }); boot.summary = s; } }, [p.summary]);
    var bar = p.actions || tabs, own = !hosted;
    return h('div', { class: cx('k-app', p.wide && 'k-app-a', own && 'k-app-s') },
      own && h('header', { class: 'k-barra' }, h('b', { class: 'h-crece h-corta' }, name), p.actions && !tabs && h('div', { class: 'k-fila k-barra-a' }, p.actions), h(Button, { quiet: true, icon: 'undo-2', title: tr('Deshacer', 'Undo'), disabled: !u.canUndo, onClick: function () { undo(); } }), h(Button, { quiet: true, icon: dark[0] ? 'sun' : 'moon', title: tr('Claro u oscuro', 'Light or dark'), onClick: function () { dark[1](!dark[0]); setTheme(dark[0] ? 'light' : 'dark', true); } }), boot.mode === 'local' && h(Button, { quiet: true, icon: 'download', title: tr('Guardar en un fichero', 'Save to a file'), onClick: saveSelf })),
      bar && (tabs || !own) && h('div', { class: 'k-herr' }, tabs && h(Tabs, { tabs: p.tabs, value: p.tab !== undefined ? p.tab : tabs[0].value, onChange: p.onTab || function () {} }), h('span', { class: 'h-crece' }), p.actions && h('div', { class: 'k-fila' }, p.actions)),
      h('main', { class: 'k-main' }, p.children), p.footer && h('footer', { class: 'k-pie' }, p.footer));
  }
  function Layer() {
    var f = useReducer(function (n) { return n + 1; }, 0)[1]; drawToasts = f; drawDialogs = f;
    return h(V.Fragment, null, dialogs.map(function (d) { return h(DialogBox, { key: d.n, d: d }); }), toasts.length > 0 && h('div', { class: 'k-avisos' }, toasts.map(function (t) { return h('div', { key: t.n, class: cx('h-toast h-suelto', t.bad && 'k-mal'), role: 'status' }, h('span', { class: 'h-crece' }, t.text), t.undo ? h('button', { class: 'h-btn h-btn-0 h-btn-s', onClick: function () { undo(); drop(t.n); } }, tr('Deshacer', 'Undo')) : t.action ? h('button', { class: 'h-btn h-btn-0 h-btn-s', onClick: function () { drop(t.n); if (t.run) t.run(); } }, t.action) : null); })));
  }
  function DialogBox(p) {
    var d = p.d, box = useRef(null); useEffect(function () { var f = box.current.querySelector('input:not([type=checkbox]),textarea,select') || box.current.querySelector('.h-pie button:last-child,button'); if (f) f.focus(); }, []);
    var keys = function (e) { if (e.key === 'Escape') { e.preventDefault(); d.done(d.kind === 'form' ? null : false); } if (e.key === 'Tab') { var a = Array.from(box.current.querySelectorAll('button,input,select,textarea,[tabindex]')).filter(function (x) { return !x.disabled; }), i = a.indexOf(document.activeElement); if (e.shiftKey ? i <= 0 : i === a.length - 1) { e.preventDefault(); (e.shiftKey ? a[a.length - 1] : a[0]).focus(); } } };
    return h('div', { class: 'k-capa', onKeyDown: keys }, h('div', { class: 'h-velo', onClick: function () { d.done(d.kind === 'form' ? null : false); } }), h('div', { ref: box, class: 'h-dialogo h-suelto k-dialogo', role: 'dialog', 'aria-modal': 'true', 'aria-label': d.title || d.text }, h('h2', null, d.title || d.text), d.kind === 'form' ? h(Form, { fields: d.fields, value: d.value || {}, save: d.yes || tr('Guardar', 'Save'), onCancel: function () { d.done(null); }, onSave: function (v) { d.done(v); } }) : h(V.Fragment, null, d.detail && h('p', { class: 'k-texto' }, d.detail), h('div', { class: 'h-pie' }, h(Button, { onClick: function () { d.done(false); } }, tr('Cancelar', 'Cancel')), h('button', { class: cx('h-btn', d.danger ? 'h-btn-x h-lleno' : 'h-btn-1'), onClick: function () { d.done(true); } }, d.yes || tr('Sí', 'Yes'))))));
  }
  function Dialog(p) {
    var box = useRef(null), from = useRef(null); useEffect(function () { if (!p.open) return; from.current = document.activeElement; var f = box.current && box.current.querySelector('input:not([type=checkbox]),textarea,select,button'); if (f) f.focus(); return function () { if (from.current && from.current.focus) from.current.focus(); }; }, [p.open]);
    if (!p.open) return null; var shut = p.onClose || function () {};
    return h('div', { class: 'k-capa', onKeyDown: function (e) { if (e.key === 'Escape') { e.stopPropagation(); shut(); } } }, h('div', { class: 'h-velo', onClick: shut }), h('div', { ref: box, class: 'h-dialogo h-suelto k-dialogo', role: 'dialog', 'aria-modal': 'true', 'aria-label': p.title }, h('header', { class: 'k-fila k-entre' }, h('h2', null, p.title), h(Button, { quiet: true, icon: 'x', title: tr('Cerrar', 'Close'), onClick: shut })), p.children, p.actions && h('div', { class: 'h-pie' }, p.actions)));
  }
  function setTheme(mode, own) { root.setAttribute('data-theme', mode); if (own) try { localStorage.setItem('miniapp-theme', mode); } catch (e) { /* private */ } }
  function ErrorView(p) { return h('div', { class: 'k-app' + (hosted ? '' : ' k-app-s') }, h('main', { class: 'k-main' }, h(Empty, { title: tr('Esta app ha fallado', 'This app failed'), detail: String(p.error && p.error.message || p.error), action: h(Button, { onClick: function () { location.reload(); } }, tr('Abrir otra vez', 'Open again')) }))); }
  var started = false, main = null;
  function Guard(p) { var e = V.useErrorBoundary(function (x) { problem('error', x && x.message || x, { stack: x && String(x.stack || '').slice(0, 900) }); }); return e[0] ? h(ErrorView, { error: e[0] }) : h(p.app, null); }
  function fail(e) { started = true; V.render(h(ErrorView, { error: e }), mount()); tell('ready', { ok: false }); }
  function mount() { var m = document.getElementById('app'); if (!m) { m = document.createElement('div'); m.id = 'app'; document.body.appendChild(m); } return m; }
  function run(app) {
    if (typeof app === 'string') app = lookup(app); main = app; if (started) return; started = true; document.body.classList.add('h'); if (FIT) document.body.classList.add('k-justo');
    var first = boot.mode === 'server' || boot.mode === 'local' ? Promise.race([kvGet(KEY), new Promise(function (ok) { setTimeout(ok, 700); })]) : Promise.resolve(null);
    first.catch(function () { return null; }).then(function (kept) {
      var data = boot.data || {}; if (boot.mode === 'memory') { try { var s = sessionStorage.getItem(KEY); if (s) data = JSON.parse(s); } catch (e) { /* none */ } }
      if (kept && kept.data && (boot.mode === 'local' ? kept.at > (boot.saved || 0) : (kept.data.seq || 0) > (data.seq || 0))) data = kept.data;
      load(data); if (kept && kept.queue && kept.queue.length && boot.mode === 'server') { queue = kept.queue; queue.forEach(apply); }
      V.render(h(V.Fragment, null, h(Guard, { app: main }), h(Layer, null)), mount()); tell('ready', { ok: true }); if (boot.mode === 'server') schedule(queue.length ? 50 : 3000);
      if (hosted) { var el = mount(), tellH = function () { tell('height', { height: Math.ceil(el.scrollHeight) }); }; new ResizeObserver(tellH).observe(el); tellH(); }
    });
  }
  /** The page calls this after the app's code, from inside it: that is the only place where its own names can be reached. */
  function scope(fn) { scopeOf = fn; setTimeout(function () { if (!started) fail(tr('La app no arranca: falta run(…)', 'The app does not start: run(…) is missing')); }, 0); }
  /** A page saved to a file writes itself again with today's data inside. */
  function saveSelf() {
    var page = '<!doctype html>\n' + root.cloneNode(true).outerHTML, d = plain(), next = JSON.stringify(Object.assign({}, boot, { data: d, saved: Date.now() })).replace(/</g, '\\u003c');
    page = page.replace(/(<script id="miniapp-data">)[\s\S]*?(<\/script>)/, function (_, a, b) { return a + 'window.__MINIAPP__=' + next + ';' + b; }).replace(/(<div id="app"[^>]*>)[\s\S]*?(<!--app-->)/, '$1$2'); saveFile((boot.name || 'app') + '.html', page, 'text/html');
  }
  window.addEventListener('message', function (e) {
    if (e.source !== window.parent || !e.data || e.data.to !== 'miniapp') return; var m = e.data;
    if (m.type === 'undo') undo(); else if (m.type === 'redo') redo(); else if (m.type === 'theme') setTheme(m.theme); else if (m.type === 'sync') { idle = 0; sync(); } else if (m.type === 'hello') { tell('undo', { undo: undoStack.length, redo: redoStack.length }); problems.forEach(function (p) { tell('problem', { problem: p }); }); }
  });
  window.addEventListener('keydown', function (e) { if ((e.ctrlKey || e.metaKey) && !e.altKey && /^[zyZY]$/.test(e.key) && !/^(INPUT|TEXTAREA)$/.test(e.target.tagName)) { e.preventDefault(); if (e.key.toLowerCase() === 'y' || e.shiftKey) redo(); else undo(); } });
  window.addEventListener('pointermove', function (e) { var b = e.target.closest && e.target.closest('.h-btn'); if (b) b.style.setProperty('--x', e.clientX - b.getBoundingClientRect().x + 'px'); }, { passive: true });
  (function () { var t = (location.search.match(/[?&]theme=(light|dark)/) || [])[1], kept = null; try { kept = localStorage.getItem('miniapp-theme'); } catch (e) { /* private */ } setTheme(t || (hosted ? boot.theme || 'dark' : kept || boot.theme || (matchMedia('(prefers-color-scheme:light)').matches ? 'light' : 'dark'))); })();

  parts = { App: App, Section: Section, Row: Row, Stack: Stack, Grid: Grid, Split: Split, Text: Text, Paper: Paper, Big: Big, Facts: Facts, Badge: Badge, Empty: Empty, Notice: Notice, Loading: Loading, List: ListView, Item: Item, Table: Table, Board: Board, Deck: Deck,
    Button: Button, Icon: Icon, Field: Field, Form: Form, Add: Add, Choice: Choice, Check: Check, Switch: Switch, Slider: Slider, Stepper: Stepper, Search: Search, Tabs: Tabs, Photo: Photo, Picture: Picture, Image: Picture, Dialog: Dialog, Chart: Chart, Meter: Meter, Month: Month, Wheel: Wheel, Clock: Clock, UndoButton: UndoButton, Thing: ThingView, ThingItem: ThingItem, PickThing: PickThing };
  var names = { html: html, h: h, Fragment: V.Fragment, useState: useState, useEffect: useEffect, useMemo: useMemo, useRef: useRef, useCallback: useCallback, useReducer: useReducer, useLayoutEffect: useLayoutEffect,
    useList: useList, useValue: useValue, useUndo: useUndo, undo: undo, redo: redo, useTimer: useTimer, useTick: useTick, useKey: useKey, useLoad: useLoad, useThings: useThings, useThing: useThing,
    things: things, readThing: readThing, callApp: callApp, sendTo: sendTo, openThing: openThing, askModel: askModel, notify: notify, remind: remind, toast: toast, sure: sure, askFor: askFor, beep: beep, copyText: copyText, saveFile: saveFile, toCsv: toCsv, fileUrl: fileUrl,
    now: now, today: function () { return dayKey(); }, dayKey: dayKey, monthKey: monthKey, addDays: addDays, addMonths: addMonths, daysBetween: daysBetween, weekStart: weekStart, lastDays: lastDays, monthDays: monthDays, sameDay: sameDay, sameWeek: sameWeek, sameMonth: sameMonth, sameYear: sameYear, day: day, time: time, when: when, ago: ago, num: num, money: money, pct: pct, dur: dur, clock: clock, plural: plural, toNumber: toNumber,
    range: range, sum: sum, avg: avg, groupBy: groupBy, countBy: countBy, sortBy: sortBy, pick: pick, shuffle: shuffle, roll: roll, clamp: clamp, uid: uid, matches: matches, run: run };
  Object.keys(names).forEach(function (k) { window[k] = names[k]; });
  Object.keys(parts).forEach(function (k) { if (k !== 'Image' && k !== 'Text') window[k] = parts[k]; });
  window.kit = Object.assign({ version: 1, scope: scope, loop: loop, problems: problems, data: plain, parts: parts, boot: boot }, names);
})();
