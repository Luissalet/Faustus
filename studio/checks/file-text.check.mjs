/** A text keeps its accents whoever wrote it. node studio/checks/file-text.check.mjs */
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const { build } = await import(pathToFileURL(join(root, 'node_modules/esbuild/lib/main.js')).href);
const dir = mkdtempSync(join(tmpdir(), 'fs-file-text-'));
try {
  const out = join(dir, 'check.mjs');
  await build({ entryPoints: [join(root, 'studio/src/lib/file-text.ts')], bundle: true, format: 'esm', platform: 'node', outfile: out, logLevel: 'silent' });
  const { fileText } = await import(pathToFileURL(out).href);
  const said = 'Mañana, 12 €';
  for (const [name, bytes] of [
    ['utf-8', Buffer.from(said, 'utf8')], ['utf-8 with its mark', Buffer.from('\ufeff' + said, 'utf8')],
    ['utf-16', Buffer.from('\ufeff' + said, 'utf16le')], ['windows-1252', Buffer.from([...said].map((c) => (c === '€' ? 0x80 : c.codePointAt(0))))],
  ]) assert.equal(await fileText(new Blob([bytes])), said, name);
  assert.equal(await fileText(new Blob([])), '');
  console.log('ALL OK');
} finally {
  rmSync(dir, { recursive: true, force: true });
}
