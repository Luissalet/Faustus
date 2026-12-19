// Ctrl+K "Everywhere": the palette searches every kind of owned thing through
// GET /api/search/all once the query has two characters, debounced, with a
// filter row by type; results are force-mounted (cmdk must not filter the
// server's matches away) and open their own screen.
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';

const read = (p) => readFileSync(new URL(p, import.meta.url), 'utf8');
const adapter = read('../src/adapters/unifiedSearch.ts');
assert.match(adapter, /\/api\/search\/all\?/, 'the adapter calls GET /api/search/all');
assert.match(adapter, /'chats', 'brain', 'notes', 'documents', 'gallery', 'skills', 'board'/, 'the seven sources');
const pal = read('../src/shell/CommandPalette.tsx');
assert.match(pal, /q\.length < 2/, 'two characters before searching');
assert.match(pal, /setTimeout\([\s\S]*?250\)/, 'debounced');
assert.match(pal, /data-testid="palette-filters"/, 'the filter row');
assert.match(pal, /forceMount\s+onSelect=\{\(\) => go\(hit\.url\)\}/, 'server hits are force-mounted and navigate');
assert.match(pal, /value=\{query\} onValueChange=\{setQuery\}/, 'the input is controlled');
assert.match(pal, /data-testid="palette-search-warning"/, 'partial or failed searches expose a retry');
assert.match(pal, /!failed && !unavailable\.length/, 'partial results are not described as an empty search');
const board = read('../src/screens/board/BoardPanel.tsx');
assert.match(board, /get\('issue'\)/, '?issue=<id> opens that issue');

// Exercise the real React hook with deferred responses, including an API
// that completes an old request even after the caller cancelled it.
const { Window } = await import('happy-dom');
const { build } = await import('esbuild');
const { fileURLToPath } = await import('node:url');
const window = new Window({ url: 'http://localhost/studio' });
for (const key of ['window', 'document', 'navigator', 'HTMLElement', 'Node', 'Event']) {
  Object.defineProperty(globalThis, key, { configurable: true, value: key === 'window' ? window : window[key] });
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const pending = [];
globalThis.fetch = (url, init) => new Promise(resolve => pending.push({ url, init, resolve }));
const hook = pal.slice(pal.indexOf('function useEverywhere('), pal.indexOf('export function CommandPalette('));
const bundle = await build({
  stdin: {
    contents: `import { useState, useEffect } from 'react';
      import { SEARCH_SOURCES, searchAll } from '../adapters/unifiedSearch';
      export { createElement, act } from 'react';
      export { createRoot } from 'react-dom/client';
      export ${hook}`,
    resolveDir: fileURLToPath(new URL('../src/shell/', import.meta.url)), loader: 'tsx',
  },
  bundle: true, platform: 'node', format: 'esm', write: false,
  define: { 'process.env.NODE_ENV': '"development"' },
});
const m = await import('data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].contents).toString('base64'));
const mounted = m.createRoot(document.body.appendChild(document.createElement('div')));
let state;
function Probe({ q, types, before }) {
  state = m.useEverywhere(true, q, types, { before });
  return null;
}
const show = (q, types = [], before = '') => m.act(async () => mounted.render(m.createElement(Probe, { q, types, before })));
const request = async () => {
  await m.act(async () => new Promise(resolve => setTimeout(resolve, 270)));
  assert.equal(pending.length, 1);
  return pending.shift();
};
const finish = (req, data, status = 200) => m.act(async () => req.resolve(Response.json(data, { status })));
await show('first');
await finish(await request(), { results: [{ id: 'one' }], errors: { notes: 'error' } });
assert.equal(state.hits[0].id, 'one');
assert.deepEqual(state.unavailable, ['notes']);
await show('next');
assert.equal(state.hits.length, 0);
assert.deepEqual(state.unavailable, []);
const slow = await request();
await show('next', ['chats'], '2026-01-02');
assert.ok(slow.init.signal.aborted);
const current = await request();
assert.match(current.url, /types=chats.*before=2026-01-02/);
await finish(current, {}, 503);
assert.ok(state.failed && !state.loading && !state.hits.length);
await m.act(async () => state.retry());
const retry = await request();
assert.equal(retry.url, current.url);
await finish(retry, { results: [{ id: 'new' }] });
await finish(slow, { results: [{ id: 'old' }] });
assert.deepEqual(state.hits, [{ id: 'new' }]);
assert.ok(!state.failed && !state.loading);
await show('next', ['chats'], '2026-01-03');
assert.equal(state.hits.length, 0);
await m.act(async () => mounted.unmount());
await window.happyDOM.close();
console.log('palette-everywhere: ALL OK');
process.exit(0);
