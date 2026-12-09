// The label of a family link in a reply: a bare hoard:// URI shows «app · title», asked lazily from Faustus's relay
// (GET /api/family/open/describe) once per URI. The URI stays the link's text and href, so copying gives the URI; a
// link the model labelled itself, inline code and code blocks are left alone; a failure leaves the URI showing.
//
// Run by tests/test_family_describe_js.py, or by hand:
//   node studio/checks/family-describe.check.mjs
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { Window } from 'happy-dom';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const harness = `import React from 'react'; import {createRoot} from 'react-dom/client'; import {flushSync} from 'react-dom';
import {Rich} from './studio/src/screens/rich';
export {parseDescription, familyLabel} from './studio/src/adapters/family';
export function mount(text){const r=createRoot(document.getElementById('root'));flushSync(()=>r.render(<Rich text={text} sources={[]}/>));return r;}`;
const bundled = await build({ stdin: { contents: harness, resolveDir: root, loader: 'tsx' }, bundle: true, platform: 'browser', format: 'esm', write: false, loader: { '.css': 'empty' }, define: { 'process.env.NODE_ENV': '"production"' }, logLevel: 'silent' });
const dir = mkdtempSync(join(tmpdir(), 'family-describe-'));
writeFileSync(join(dir, 'check.mjs'), bundled.outputFiles[0].text);
const win = new Window({ url: 'http://127.0.0.1:63349' });
for (const key of ['window','document','HTMLElement','SVGElement','Node','Element','Event','CustomEvent','MouseEvent','localStorage','sessionStorage','MutationObserver','getComputedStyle','requestAnimationFrame','cancelAnimationFrame']) {
  if (key in win) globalThis[key] = win[key];
}
document.body.innerHTML = '<div id="root"></div>';

// A scripted relay: answers by URI; every request is recorded.
const requests = [];
const answers = {
  'hoard://kafka/document/41': [200, { ok: true, uri: 'hoard://kafka/document/41', app: 'kafka', app_name: "Kafka's Hoard",
    kind: 'document', id: '41', title: 'Invented boiler\u0007 invoice', known: true, reason: null }],
  'hoard://links/link/2': [200, { ok: true, uri: 'hoard://links/link/2', app: 'links', app_name: null, kind: 'link', id: '2',
    title: 'Invented saved page', known: true, reason: null }],
  'hoard://people/person/9': [200, { ok: true, uri: 'hoard://people/person/9', app: 'people', app_name: "People's Hoard",
    kind: 'person', id: '9', title: null, known: false, reason: 'not_found' }],
};
globalThis.fetch = async (path) => {
  requests.push(String(path));
  const uri = new URL(String(path), 'http://x').searchParams.get('uri');
  const [status, body] = answers[uri] || [503, { detail: 'down' }];
  return { ok: status < 400, status, json: async () => body };
};
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 0)); };
let n = 0;
const ok = (msg) => { n += 1; console.log('ok:', msg); };

const mod = await import(pathToFileURL(join(dir, 'check.mjs')).href);

// ── parsing ──
assert.equal(mod.parseDescription({ ok: false, uri: 'hoard://a/b/c', app: 'a' }), null);
assert.equal(mod.parseDescription(null), null);
assert.equal(mod.familyLabel(mod.parseDescription(answers['hoard://kafka/document/41'][1])), "Kafka's Hoard · Invented boiler invoice");
assert.equal(mod.familyLabel(mod.parseDescription(answers['hoard://links/link/2'][1])), 'links · Invented saved page');
assert.equal(mod.familyLabel(mod.parseDescription(answers['hoard://people/person/9'][1])), null);
ok('a description becomes «app · title» (control characters out, the app id when it has no name, nothing without a title)');

// ── the reply ──
const text = 'The invoice is hoard://kafka/document/41 and again hoard://kafka/document/41#page%3A2.\n\n'
  + 'Saved: hoard://links/link/2. Labelled: [my own words](hoard://kafka/document/41). Unknown: hoard://people/person/9. '
  + 'Down: hoard://argus/watch/3.\n\nInline `hoard://kafka/document/41` stays code.\n\n```\nhoard://kafka/document/41\n```';
const mounted = mod.mount(text);
await settle();
const links = [...document.querySelectorAll('.fs-rich a[data-family-uri]')];
assert.equal(links.length, 6);
const [first, second, saved, labelled, unknown, down] = links;

assert.equal(first.dataset.described, 'true');
assert.equal(first.getAttribute('aria-label'), "Kafka's Hoard · Invented boiler invoice");
assert.equal(first.querySelector('.fs-family-link__label').dataset.label, "Kafka's Hoard · Invented boiler invoice");
assert.equal(first.querySelector('.fs-family-link__label').getAttribute('aria-hidden'), 'true');
ok('a bare URI shows «app · title», drawn from data-label, with that as its accessible name');

assert.equal(first.textContent, 'hoard://kafka/document/41');
assert.equal(first.getAttribute('href'), 'hoard://kafka/document/41');
assert.equal(first.querySelector('.fs-family-link__raw').textContent, 'hoard://kafka/document/41');
ok('the URI stays the text and the href: copying the link or its text gives the URI');

assert.equal(second.dataset.described, 'true'); assert.equal(second.textContent, 'hoard://kafka/document/41#page%3A2');
const asked = requests.filter((p) => p.startsWith('/api/family/open/describe?'));
assert.equal(asked.filter((p) => p.includes(encodeURIComponent('hoard://kafka/document/41'))).length, 1);
ok('the same item is asked once, whatever its locator and however many links show it');

assert.equal(saved.dataset.described, 'true'); assert.equal(saved.getAttribute('aria-label'), 'links · Invented saved page');
assert.equal(labelled.dataset.described, undefined); assert.equal(labelled.textContent, 'my own words');
assert.equal(labelled.getAttribute('aria-label'), null);
ok('a link the model labelled keeps its words and asks nothing for itself');

assert.equal(unknown.dataset.described, undefined); assert.equal(unknown.textContent, 'hoard://people/person/9');
assert.equal(down.dataset.described, undefined); assert.equal(down.textContent, 'hoard://argus/watch/3');
assert.equal(asked.length, 4);
ok('an item the memory does not know, or a relay that does not answer, leaves the URI showing');

assert.equal(document.querySelector('.fs-rich code').querySelector('a'), null);
assert.equal(document.querySelector('.fs-rich__code').querySelector('a'), null);
assert.match(document.querySelector('.fs-rich__code').textContent, /hoard:\/\/kafka\/document\/41/);
ok('inline code and code blocks keep the URI as code, never a link or a label');

assert.ok(asked.every((p) => /^\/api\/family\/open\/describe\?uri=hoard%3A%2F%2F/.test(p)));
ok('labels are asked only from Faustus\'s own relay, by URI');

mounted.unmount();
console.log(`family describe: ALL OK (${n} checks)`);
win.happyDOM.abort();
