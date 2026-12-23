/**
 * The one connection of events a browser keeps with Faustus, for all its windows (`/api/live/events`, src/live_events.py).
 *
 *   listen(chat, from, fn)          fn(event, data) with what the server tells that chat: `dock` (the App Dock) or `surface`
 *                                   (whiteboard, sheet, annotations). `hello` when somebody begins to listen for it, with
 *                                   what it has docked, and `missed` when something could not be told: read it all again
 *   needWhileHidden(fn)             while fn() is true this window is needed though nobody looks at it: an app beside the
 *                                   chat answers the agent through its page
 *
 * A browser opens six connections to an address and no more, so a window keeps none of its own: one holds the lock, listens
 * for the chats of all and tells the rest. It passes to another when that one closes, hides or stops answering, and the next
 * asks from the last event it knew, so none is lost. With nobody looking and nobody needed there is no connection, and on
 * coming back the server tells what went by. Where there are no locks (neither https nor this computer) each window has its
 * own. It is the way of the Hub's own pages, with chats where those have the map.
 */
export type LiveSource = 'dock' | 'surface';
type Data = Record<string, any>;
type Listener = (event: string, data: Data) => void;
interface Told { id: number; chat: string; from: LiveSource; event: string; data: Data }
interface Window_ { at: number; chats: string[]; seen: boolean; needed: boolean }

const NAME = 'faustus-live', URL_ = '/api/live/events';
const BEAT = 2500, LOST = 8000, REST = 5000, QUIET = 40000, ASLEEP = 180000, GATHER = 60;
const me = Math.random().toString(36).slice(2);
const subs = new Set<{ chat: string; from: LiveSource; fn: Listener }>(), needs = new Set<() => boolean>();
const others = new Map<string, Window_>();

const able = typeof window !== 'undefined' && typeof EventSource !== 'undefined';
const shared = able && !!navigator.locks?.request && typeof BroadcastChannel !== 'undefined';
const air = shared ? new BroadcastChannel(NAME) : null;
let last = -1, boot = '', target = 0, live = false, leading = false, awake = false, filling = false, begun = false, behind = false;
let asking: AbortController | null = null, letGo: (() => void) | null = null, source: EventSource | null = null, served = '';
let resting = 0, retry = 0, again = 0, gather = 0, heard = 0, spoke = 0, looked = 0, hiddenAt = 0;

const run = (fn: () => void) => { try { fn(); } catch (error) { console.error(error); } };
const say = (k: string, more: Data = {}) => { try { air?.postMessage({ k, id: me, ...more }); } catch { /* the page is going */ } };
const mine = () => [...new Set([...subs].map(s => s.chat))].sort();
const needed = () => [...needs].some(fn => { try { return fn(); } catch { return false; } });
const here = () => say('hello', { chats: mine(), seen: !document.hidden, needed: needed() });
const now = (lost = false) => say('live', { live, last, boot, lost });
const wanted = () => [...new Set([...mine(), ...[...others.values()].flatMap(o => o.chats)])].sort();
/** Whose turn it can be: who is looked at, and who is needed though it is not. */
const fit = () => !document.hidden || needed();

function tell(chat: string, from: LiveSource | null, event: string, data: Data) {
  for (const s of [...subs]) if ((!chat || s.chat === chat) && (!from || s.from === from)) run(() => s.fn(event, data));
}
function take(e: Told) { if (e.id <= last) return; last = e.id; tell(e.chat, e.from, e.event, e.data); }
const missed = () => tell('', null, 'missed', {});

/* ── the window that listens ── */
function shut() { window.clearTimeout(retry); window.clearTimeout(gather); gather = 0; source?.close(); source = null; }
function open() {
  shut();
  const chats = wanted(); served = chats.join(','); spoke = Date.now();
  if (!chats.length) return;
  const one = source = new EventSource(`${URL_}?chats=${encodeURIComponent(served)}${last < 0 ? '' : `&since=${boot}.${last}`}`);
  const on = (name: string, fn: (d: any) => void) => one.addEventListener(name, m => {
    if (source !== one || !(m instanceof MessageEvent)) return;
    spoke = Date.now(); let d; try { d = JSON.parse(m.data); } catch { return; } fn(d);
  });
  on('live.stream', d => {
    const lost = last >= 0 && (d.gap || d.boot !== boot);
    again = 0; boot = d.boot; live = true; if (last < 0 || lost) last = d.from; now(lost); if (lost) missed();
  });
  on('live.hello', d => { say('hi', { chat: d.chat, data: d }); tell(d.chat, null, 'hello', d); });
  on('live.beat', d => { if (d.last > last) { last = d.last; now(); } });      // what is left up to there is for chats of nobody here
  on('message', (e: Told) => { const prev = last; if (e.id <= prev) return; say('event', { prev, event: e }); take(e); });
  one.onerror = () => {
    if (source !== one) return;
    shut(); live = false; now(); again = Math.min(3000, again * 2 || 400); retry = window.setTimeout(open, again);
  };
}
/** The chats that are listened for have changed: ask again for all of them, once for several that come together. */
function review() {
  if (!(leading || !shared) || !awake || gather || (source && wanted().join(',') === served)) return;
  gather = window.setTimeout(() => { gather = 0; if (awake && (leading || !shared)) open(); }, GATHER);
}
function lead() { leading = true; others.clear(); say('who'); gather = window.setTimeout(() => { gather = 0; if (leading) open(); }, GATHER); }
function follow() { leading = false; live = false; shut(); others.clear(); heard = Date.now(); }

/* ── whose turn it is ── */
function ask(steal = false) {
  if (!shared || (asking && !steal)) return;
  asking?.abort(); const turn = asking = new AbortController();
  navigator.locks.request(NAME, steal ? { steal: true } : { signal: turn.signal }, () => asking !== turn ? undefined : new Promise<void>(done => { letGo = done; lead(); }))
    .catch(() => {}).then(() => { if (asking !== turn) return; asking = null; if (leading) follow(); if (awake && fit()) ask(); });      // taken by another while this one did not answer
}
/** Leave the turn, or the queue, and go on hearing what another one tells. */
function pass() {
  const turn = asking; asking = null;
  if (leading) { follow(); letGo?.(); letGo = null; } else turn?.abort();
}
function wake() {
  if (awake || !subs.size) return; awake = true; behind = true; heard = Date.now();
  if (!shared) return open();
  here(); if (fit()) ask();
}
function sleep() {
  window.clearTimeout(resting); if (!awake) return; awake = false; live = false;
  if (!shared) return shut();
  say('gone'); pass();
}
/** Hidden for a while: another window takes it if one is looked at or needed, and if none is nobody listens. */
function rest() {
  if (!document.hidden || !awake) return;
  if (!shared) { if (needed()) resting = window.setTimeout(rest, REST); else sleep(); return; }
  if (leading) {
    const next = [...others.values()].some(o => o.seen || o.needed);
    if (needed() && ![...others.values()].some(o => o.seen)) return;
    pass(); if (next) here(); if (needed()) ask();
  } else if (!needed()) pass(); else ask();
}
function look() {
  window.clearTimeout(resting);
  if (document.hidden) { hiddenAt = Date.now(); if (shared && awake) here(); resting = window.setTimeout(rest, REST); return; }
  if (!awake) wake(); else if (shared) { here(); if (!asking) ask(); }
}
function tick() {
  const t = Date.now(); if (t - looked > BEAT * 3) { heard = t; behind = true; } looked = t;      // this page or the computer slept: what was not heard means nothing
  if (!awake) return;
  if (document.hidden && t - hiddenAt > REST) { rest(); if (!awake) return; }
  if (leading || !shared) {
    for (const [id, o] of others) if (t - o.at > (o.seen ? 2 * LOST : ASLEEP)) others.delete(id);
    if (source && t - spoke > QUIET) open(); else review();
    if (leading) now();
  } else { here(); if (t - heard > LOST && fit()) { heard = t; ask(true); } }
}

/* ── the rest ── */
/** What went by while this window did not listen. */
async function need(id: number) {
  target = Math.max(target, id); if (filling) return; filling = true;
  try {
    while (last < target) {
      const from = last, r = await (await fetch(`${URL_}/since?chats=${encodeURIComponent(mine().join(','))}&since=${boot}.${from}`, { credentials: 'same-origin' })).json();
      if (r.gap || r.boot !== boot) { last = target = r.last; boot = r.boot; missed(); break; }
      (r.events as Told[]).forEach(take); last = Math.max(last, target);
    }
  } catch { /* the next beat asks again */ }
  filling = false;
}
if (air) air.onmessage = ({ data: m }) => {
  if (m.k === 'hello' || m.k === 'gone') {
    if (!leading) return;
    const known = others.get(m.id);
    if (m.k === 'gone') others.delete(m.id); else others.set(m.id, { at: Date.now(), chats: m.chats, seen: m.seen, needed: m.needed });
    if (m.k === 'hello' && (!known || known.chats.join(',') !== m.chats.join(','))) served = '';      // it is told what its chat has docked, even if another one has it open
    if (m.k === 'hello' && !known) now();
    review(); return;
  }
  if (leading) return;
  heard = Date.now();
  if (m.k === 'who') { behind = true; if (awake) here(); }
  else if (!awake) return;
  else if (m.k === 'hi') tell(m.chat, null, 'hello', m.data);
  else if (m.k === 'event') { if (last >= 0 && m.prev > last) void need(m.event.id); else take(m.event); }
  else if (m.k === 'live') {
    live = m.live; if (!m.boot || m.last < 0) return;
    const was = behind; behind = false;
    if (last < 0) { last = m.last; boot = m.boot; } else if (m.lost || m.boot !== boot) { last = m.last; boot = m.boot; missed(); }
    else if (m.last > last) { if (was) void need(m.last); else last = m.last; }
  }
};

function begin() {
  if (begun) return; begun = true; hiddenAt = Date.now();
  document.addEventListener('visibilitychange', look); document.addEventListener('freeze', sleep); document.addEventListener('resume', () => { wake(); look(); });
  window.addEventListener('pagehide', sleep); window.addEventListener('pageshow', () => { wake(); look(); });
  window.setTimeout(() => window.setInterval(tick, BEAT), Math.random() * BEAT);      // not all of them at the same moment
}
export function listen(chat: string, from: LiveSource, fn: Listener): () => void {
  const sub = { chat, from, fn }; subs.add(sub);
  if (able) { begin(); if (!awake) wake(); else if (leading || !shared) { served = ''; review(); } else here(); }
  return () => { subs.delete(sub); window.setTimeout(() => { if (!subs.size) sleep(); else if (leading || !shared) review(); else here(); }, 0); };      // from one chat to another it is still the same window
}
export function needWhileHidden(fn: () => boolean): () => void {
  needs.add(fn);
  return () => { needs.delete(fn); };
}
/** How it is at this moment, for the checks. */
export const liveState = () => ({ live, leading, last, served, shared });
if (able) (window as any).__faustusLive = liveState;
