// Family memory citations in Studio: hoard:// links in a reply's text, the family sources of a turn (badge with
// the app, title, kind, date, excerpt), and opening the exact place through Faustus's relay (/api/family/open),
// asking before a stopped app is started and saying «home page» when there is no deep link.
//
// Run by tests/test_family_memory_js.py, or by hand:
//   node studio/checks/family-memory.check.mjs
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { Window } from 'happy-dom';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const harness = `import React from 'react'; import {createRoot} from 'react-dom/client'; import {flushSync} from 'react-dom';
import {Rich} from './studio/src/screens/rich'; import {ResponseSources} from './studio/src/components/ResponseSources';
export {toWebSource, decode} from './studio/src/adapters/chat';
export {apply, blankTurn} from './studio/src/screens/studio/model';
export {familyUri, familyLocator, sourceKey, findResponseSource} from './studio/src/lib/responsePresentation';
export {safeHref, safeSrc} from './studio/src/lib/markdown';
export {parseOpenAnswer} from './studio/src/adapters/family';
export function mount(text,sources){const r=createRoot(document.getElementById('root'));flushSync(()=>r.render(<><Rich text={text} sources={sources}/><ResponseSources sources={sources} expanded allowDraft/></>));return r;}`;
const bundled = await build({ stdin: { contents: harness, resolveDir: root, loader: 'tsx' }, bundle: true, platform: 'browser', format: 'esm', write: false, loader: { '.css': 'empty' }, define: { 'process.env.NODE_ENV': '"production"' }, logLevel: 'silent' });
const dir = mkdtempSync(join(tmpdir(), 'family-memory-'));
writeFileSync(join(dir, 'check.mjs'), bundled.outputFiles[0].text);
const win = new Window({ url: 'http://127.0.0.1:63349' });
for (const key of ['window','document','HTMLElement','SVGElement','Node','Element','Event','CustomEvent','MouseEvent','localStorage','sessionStorage','MutationObserver','getComputedStyle','requestAnimationFrame','cancelAnimationFrame']) {
  if (key in win) globalThis[key] = win[key];
}
document.body.innerHTML = '<div id="root"></div>';

// A scripted relay: every request is recorded; answers come from `relay`.
const requests = [];
let relay = {};
globalThis.fetch = async (path, init = {}) => {
  const method = init.method || 'GET';
  // Link labels (/describe) are checked in family-describe.check.mjs; here they are not part of opening.
  if (String(path).startsWith('/api/family/open/describe')) return { ok: false, status: 404, json: async () => ({ ok: false }) };
  requests.push({ method, path: String(path), body: init.body ? JSON.parse(init.body) : null });
  const key = `${method} ${String(path).split('?')[0]}`;
  const answer = typeof relay[key] === 'function' ? relay[key](init.body ? JSON.parse(init.body) : null) : relay[key];
  const [status, body] = answer || [404, { ok: false }];
  return { ok: status < 400, status, json: async () => body };
};
const settle = async () => { for (let i = 0; i < 6; i++) await new Promise((r) => setTimeout(r, 0)); };
let n = 0;
const ok = (msg) => { n += 1; console.log('ok:', msg); };

const mod = await import(pathToFileURL(join(dir, 'check.mjs')).href);

// ── the source rows ──
const row = { url: 'hoard://kafka/document/7#page%3A3', title: 'Boiler invoice', kind: 'family', uri: 'hoard://kafka/document/7',
  locator: 'page:3', app: 'kafka', app_name: "Kafka's Hoard", item_kind: 'document', snippet: 'Invented excerpt about the boiler.', date: '2026-11-03' };
const fam = mod.toWebSource(row);
assert.equal(fam.url, row.url); assert.equal(fam.family.appName, "Kafka's Hoard"); assert.equal(fam.family.locator, 'page:3');
assert.equal(fam.favicon, undefined); ok('toWebSource keeps a family row with its app, kind, date, excerpt and locator');
const secondPassage = mod.toWebSource({ ...row, url: row.uri + '#page:8', locator: 'page:8', title: 'Amber appendix' });
assert.equal(mod.findResponseSource(row.uri + '#page%3A8', [fam, secondPassage]), secondPassage);
const web = mod.toWebSource({ url: 'https://www.example.com/a', title: 'A page' });
assert.equal(web.domain, 'example.com'); assert.equal(web.family, undefined); ok('a web row is unchanged');
const ev = mod.decode({ type: 'web_sources', data: [row, { url: 'hoard://links/link/2', title: 'No kind' }] });
assert.equal(ev.sources.length, 2); assert.ok(ev.sources[0].family); ok('the web_sources event carries family sources');
let turn = mod.apply(mod.blankTurn('assistant'), ev);
turn = mod.apply(turn, ev);
assert.equal(turn.sources.length, 2); ok('apply() keeps one copy of each family source');

// ── URIs ──
assert.equal(mod.familyUri('hoard://Kafka/document/7#page:3'), 'hoard://kafka/document/7');
assert.equal(mod.familyLocator('hoard://kafka/document/7#page%3A3'), 'page:3');
assert.equal(mod.familyUri('hoard://../x'), null); assert.equal(mod.familyUri('https://x.com/a'), null);
assert.equal(mod.sourceKey('hoard://kafka/document/7#page:9'), 'hoard://kafka/document/7');
assert.equal(mod.safeHref('hoard://kafka/document/7'), 'hoard://kafka/document/7');
assert.equal(mod.safeHref('javascript:alert(1)'), '#'); assert.equal(mod.safeSrc('hoard://kafka/document/7'), '#');
ok('family URIs: canonical form, locator from the fragment, other schemes still refused, never an image');

// ── the reply's text ──
const text = 'The invoice is in hoard://kafka/document/7. See also [the saved link](hoard://links/link/2) and hoard://people/person/9.\n\n'
  + 'Inline `hoard://kafka/document/8` stays code.\n\n```\nhoard://kafka/document/9\n```';
const mounted = mod.mount(text, [fam]);
const links = [...document.querySelectorAll('.fs-rich a[data-family-uri]')];
assert.deepEqual(links.map((a) => a.dataset.familyUri), ['hoard://kafka/document/7', 'hoard://links/link/2', 'hoard://people/person/9']);
ok('bare and Markdown hoard:// links become family links');
assert.ok(links[0].classList.contains('fs-response-source--family')); assert.match(links[0].textContent, /Kafka's Hoard/);
ok('a link to an observed family source is a chip with its app badge');
assert.equal(links[2].textContent, 'hoard://people/person/9'); assert.equal(links[2].getAttribute('href'), 'hoard://people/person/9');
assert.ok(!/[.]$/.test(links[0].dataset.familyUri)); ok('an unobserved link keeps the URI as its text and href (copying gives the URI)');
assert.equal(document.querySelector('.fs-rich code').querySelector('a'), null);
assert.equal(document.querySelector('.fs-rich__code').querySelector('a'), null); ok('code spans and code blocks never become links');
const item = document.querySelector('[data-testid="family-source"]');
assert.match(item.querySelector('[data-testid="family-badge"]').textContent, /Kafka's Hoard/);
assert.match(item.textContent, /Boiler invoice/); assert.match(item.querySelector('small').textContent, /document · page 3 · 3 Nov 2026/);
assert.match(item.querySelector('.fs-response-sources__snippet').textContent, /Invented excerpt/);
const draft = new URL(item.querySelector('a[href^="/studio?"]').href);
assert.equal(draft.searchParams.get('draft'), row.snippet + '\n\n' + row.url);
assert.equal(draft.searchParams.has('send'), false);
ok('a chat draft keeps the passage and its exact address');
ok('the sources list shows the app badge, title, kind, date and excerpt');

// ── opening: running app, exact place ──
relay = { 'GET /api/family/open': [200, { ok: true, app: 'kafka', app_name: "Kafka's Hoard", state: 'running', action: 'open', exact: true, url: 'http://127.0.0.1:5200/#/documentos/7?p=3' }],
  'POST /api/family/open': [200, { ok: true, opened: true, exact: true, app: 'kafka', app_name: "Kafka's Hoard" }] };
item.querySelector('a[data-family-uri]').click();
await settle();
assert.deepEqual(requests.map((r) => r.method), ['GET', 'POST']);
assert.equal(requests[0].path, '/api/family/open?uri=hoard%3A%2F%2Fkafka%2Fdocument%2F7&locator=page%3A3');
assert.deepEqual(requests[1].body, { uri: 'hoard://kafka/document/7', locator: 'page:3', start: false });
assert.match(item.querySelector('[data-testid="family-link-done"]').textContent, /Opened in Kafka's Hoard/);
ok('a source opens the exact place through the relay, with its locator');

// ── a stopped app: ask first ──
requests.length = 0;
relay = { 'GET /api/family/open': [200, { ok: true, app: 'people', app_name: "People's Hoard", state: 'stopped', action: 'start', exact: false }],
  'POST /api/family/open': (body) => body.start ? [200, { ok: true, opened: true, exact: false, app_name: "People's Hoard" }] : [200, { ok: false, error: 'not_running', needs_start: true }] };
links[2].click();
await settle();
const ask = links[2].parentElement.querySelector('[data-testid="family-link-confirm"]');
assert.ok(ask); assert.match(ask.textContent, /People's Hoard is not running/);
assert.deepEqual(requests.map((r) => r.method), ['GET']); ok('a stopped app is not started without asking');
ask.querySelector('[data-testid="family-link-start"]').click();
await settle();
assert.equal(requests[1].body.start, true);
const done = links[2].parentElement.querySelector('[data-testid="family-link-done"]');
assert.equal(done.dataset.exact, 'false'); assert.match(done.textContent, /home page/);
ok('after «Start and open» it opens, and says «home page» when there is no deep link');

// ── on a phone: Studio goes to where it is, when the phone reaches it ──
const went = []; const media = window.matchMedia, assign = window.location.assign;
window.matchMedia = () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
window.location.assign = (url) => went.push(url);
const asked = async (url) => {
  requests.length = 0;
  relay = { 'GET /api/family/open': [200, { ok: true, app: 'kafka', app_name: "Kafka's Hoard", state: 'running', action: 'open', exact: true }],
    'POST /api/family/open': [200, { ok: true, opened: false, mode: 'page', exact: true, app_name: "Kafka's Hoard", url }] };
  links[1].click();
  await settle();
  return requests.at(-1).body.mode;
};
assert.equal(await asked('https://pc.example.ts.net:5200/#/documentos/7'), 'page');
assert.deepEqual(went, ['https://pc.example.ts.net:5200/#/documentos/7']); ok('on a phone Studio goes to the address the phone reaches');
const here = window.location.hostname; window.location.href = 'https://spark.example.ts.net/';
await asked('http://127.0.0.1:5200/#/documentos/7');
assert.equal(went.length, 1); assert.match(links[1].parentElement.querySelector('[role="alert"]').textContent, /only opens on its own computer/); ok('and says so when the computer is not open to it');
window.location.href = `http://${here}/`; window.matchMedia = media; window.location.assign = assign;

// ── the Hub down ──
requests.length = 0;
relay = { 'GET /api/family/open': [200, { ok: false, error: 'hub unreachable' }] };
links[1].click();
await settle();
assert.match(links[1].parentElement.querySelector('[role="alert"]').textContent, /Hub is not answering/);
assert.deepEqual(requests.map((r) => r.method), ['GET']); ok('the Hub down is a readable note, nothing opens');
assert.equal(mod.parseOpenAnswer({ ok: true, url: 'javascript:alert(1)' }).url, undefined); ok('only web addresses are kept');
mounted.unmount();
console.log(`family memory: ALL OK (${n} checks)`);
win.happyDOM.abort();
