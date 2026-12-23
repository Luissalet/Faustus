// The first letter written in a chat asks for it to be read ahead
// (src/read_ahead.py): once every 90 seconds per chat, and a failure is silent.
//
//   node studio/checks/read-ahead.check.mjs
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const out = join(mkdtempSync(join(tmpdir(), 'faustus-read-ahead-')), 'chat.mjs');
await build({ entryPoints: ['studio/src/adapters/chat.ts'], bundle: true, platform: 'node', format: 'esm', outfile: out });
const { prepareChat } = await import(pathToFileURL(out).href);

const calls = [];
let fail = false;
globalThis.fetch = async (url, options) => {
  calls.push(`${options.method} ${url}`);
  if (fail) throw new TypeError('Failed to fetch');
  return new Response('{"reading":"reading"}');
};
let now = 1_000_000;
Date.now = () => now;

for (let letter = 0; letter < 40; letter += 1) prepareChat('a/b');
assert.deepEqual(calls, ['POST /api/chat/prepare/a%2Fb'], 'one request for a whole message');
prepareChat('other');
assert.equal(calls.length, 2, 'each chat has its own');
now += 91_000;
fail = true;
prepareChat('other');
await new Promise((done) => setTimeout(done, 0));
assert.equal(calls.length, 3, 'and it is asked again later');

const composer = readFileSync(new URL('../src/screens/studio/Composer.tsx', import.meta.url), 'utf8');
const typed = composer.slice(composer.indexOf('const onChange = (event: ChangeEvent<HTMLTextAreaElement>)'));
assert.ok(typed.slice(0, typed.indexOf('\n  };')).includes('if (sessionId && el.value) prepareChat(sessionId);'), 'the message box asks for it');
console.log('read-ahead: ok');
