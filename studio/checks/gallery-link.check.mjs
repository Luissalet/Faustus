// node studio/checks/gallery-link.check.mjs
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const bundle = await build({
  entryPoints: [fileURLToPath(new URL('../src/adapters/gallery.ts', import.meta.url))],
  bundle: true, write: false, platform: 'node', format: 'esm',
});
const { getLinkedImage } = await import('data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].contents).toString('base64'));
const { signal } = new AbortController();
const id = 'g1 &+á';
const record = { id, is_active: true, filename: 'blue.jpg', user_tags: 'sea, sky', favorite: true };
let response = record;
let calls = 0;
const original = globalThis.fetch;
try {
  globalThis.fetch = async (path, options) => {
    calls++;
    assert.equal(path, '/api/gallery/g1%20%26%2B%C3%A1');
    assert.equal(options.signal, signal);
    return Response.json(response);
  };
  const image = await getLinkedImage(id, signal);
  assert.equal(image.id, id);
  assert.equal(image.url, '/api/generated-image/blue.jpg');
  assert.equal(image.favorite, true);
  assert.deepEqual(image.tags, ['sea', 'sky']);
  for (const patch of [{ is_active: false }, { is_active: undefined }, { id: 'other' }]) {
    response = { ...record, ...patch };
    assert.equal(await getLinkedImage(id, signal), null);
  }
  for (const invalid of ['', '.', '..']) assert.equal(await getLinkedImage(invalid, signal), null);
  assert.equal(calls, 4);
} finally {
  globalThis.fetch = original;
}
console.log('Gallery links verified');
