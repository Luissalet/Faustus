/** With no server, the worker answers a conversation from the copy kept on this device (static/sw.js). Opening one may
 *  show it; re-reading the one on screen may not: the older copy took away the question and the answer so far. */
import { build } from 'esbuild';
import { readFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const dir = mkdtempSync(path.join(tmpdir(), 'kept-'));
let bad = 0;
const check = (name, ok) => { console.log(`${ok ? 'ok' : 'FAIL'} ${name}`); if (!ok) bad += 1; };
try {
  const outfile = path.join(dir, 'chat.mjs');
  await build({ entryPoints: [path.join(root, 'studio/src/adapters/chat.ts')], bundle: true, format: 'esm', platform: 'node', outfile, logLevel: 'silent', loader: { '.css': 'empty' } });
  const { loadHistory } = await import(pathToFileURL(outfile).href);
  const answer = (kept) => { globalThis.fetch = async () => new Response(JSON.stringify({ name: 'N', history: [{ role: 'user', content: 'before' }] }), { headers: { 'content-type': 'application/json', ...(kept ? { 'X-Faustus-Kept': '1700000000000' } : {}) } }); };
  answer(true);
  check('opening shows the kept copy', (await loadHistory('s')).history.length === 1);
  check('re-reading refuses it, as with no line', await loadHistory('s', undefined, true).then(() => false, (e) => e instanceof TypeError));
  answer(false);
  check('re-reading takes the server\'s answer', (await loadHistory('s', undefined, true)).history.length === 1);
  const studio = readFileSync(path.join(root, 'studio/src/screens/Studio.tsx'), 'utf8');
  check('Studio re-reads fresh unless it opens', studio.includes('loadHistory(sid, signal, !opening)') && studio.split('controller.signal, true)').length === 2);
} finally { rmSync(dir, { recursive: true, force: true }); }
if (bad) process.exit(1);
console.log('ALL OK');
