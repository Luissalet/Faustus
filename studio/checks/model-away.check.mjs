// What a person is told while the model of the Sparks is not there.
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
try {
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
  console.log('10 model away checks passed');
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
