// What a person is told while the model of the Sparks is not there, and in which language, without having chosen one.
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const tmp = mkdtempSync(join(tmpdir(), 'model-away-'));
const load = async (entry, name) => {
  const out = join(tmp, `${name}.mjs`);
  await build({ entryPoints: [entry], bundle: true, format: 'esm', platform: 'node', external: ['react'], outfile: out, logLevel: 'error',
    alias: { react: join(process.cwd(), 'node_modules/react/index.js') } });
  return import(`${pathToFileURL(out).href}?${name}`);
};
const speaks = async (languages, stored, name) => {
  Object.defineProperty(globalThis, 'navigator', { value: { languages, language: languages[0] }, configurable: true });
  globalThis.window = { localStorage: { getItem: () => stored, setItem: () => {} } };
  return (await load('studio/src/i18n/index.ts', name)).getLang();
};
try {
  assert.equal(await speaks(['es-ES', 'en'], null, 'a'), 'es', 'nothing chosen: the browser says');
  assert.equal(await speaks(['fr-FR', 'es'], null, 'b'), 'es', 'the first one Studio speaks');
  assert.equal(await speaks(['de-DE'], null, 'c'), 'en');
  assert.equal(await speaks(['es-ES'], 'en', 'd'), 'en', 'what was chosen stays');

  Object.defineProperty(globalThis, 'navigator', { value: { languages: ['es-ES'], userAgent: 'Node.js/24' }, configurable: true });
  assert.equal((await load('studio/src/i18n/index.ts', 'e')).getLang(), 'en', 'outside a browser');

  const { modelOfSparks } = await load('studio/src/adapters/sparks.ts', 'sparks');
  const state = (deployments, more = {}) => ({ ok: true, deployments, endpoint_ids: { big: 'ep-1', router: 'ep-2' },
    effective: { endpoint_id: 'ep-1', model: 'm', on_sparks: true }, ...more });
  const dep = (state, recipe = 'big', served = ['m']) => ({ recipe, state, served });
  assert.equal(modelOfSparks(state([dep('stopped')]), 'ep-1', 'm'), 'away');
  assert.equal(modelOfSparks(state([]), 'ep-1', 'm'), 'away');
  assert.equal(modelOfSparks(state([dep('starting')]), 'ep-1', 'm'), 'loading');
  assert.equal(modelOfSparks(state([dep('running')]), 'ep-1', 'm'), null);
  assert.equal(modelOfSparks(state([dep('running')]), 'ep-2', 'm'), null, 'the line in front of a model that answers');
  assert.equal(modelOfSparks(state([dep('running', 'other', ['n'])]), 'ep-1', 'm'), 'away');
  assert.equal(modelOfSparks(state([dep('stopped')]), 'local', 'm'), null, 'a model of another place is not its business');
  assert.equal(modelOfSparks(state([dep('stopped')]), '', ''), 'away', 'the default one, when none is chosen');
  assert.equal(modelOfSparks(state([dep('stopped')], { ok: false }), 'ep-1', 'm'), null, 'nobody to ask: nothing is claimed');
  assert.equal(modelOfSparks(null, 'ep-1', 'm'), null);
  console.log('15 model away checks passed');
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
