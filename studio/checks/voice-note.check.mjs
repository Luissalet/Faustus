// node studio/checks/voice-note.check.mjs
import assert from 'node:assert/strict';
import { build } from 'esbuild';
const result = await build({ entryPoints: ['studio/src/lib/voice-note.ts'], bundle: true, format: 'esm', platform: 'node', write: false });
const { recordNote, transcribeNote } = await import(`data:text/javascript;base64,${Buffer.from(result.outputFiles[0].text).toString('base64')}`);

let stops = 0;
const stream = { getTracks: () => [{ stop: () => { stops++; } }] };
let grant;
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
  mediaDevices: { getUserMedia: () => new Promise(resolve => { grant = resolve; }) },
} });
const exit = new AbortController();
const late = recordNote(exit.signal, () => assert.fail('an abandoned permission prompt must not save a recording'));
exit.abort();
grant(stream);
await assert.rejects(late, { name: 'AbortError' });
assert.equal(stops, 1);

globalThis.MediaRecorder = class {
  mimeType = 'audio/mp4';
  start() { this.state = 'recording'; }
  stop() {
    this.state = 'inactive';
    this.ondataavailable({ data: new Blob(['one']) });
    this.ondataavailable({ data: new Blob(['two']) });
    this.onstop();
  }
};
let clip;
const controller = new AbortController();
const active = recordNote(controller.signal, file => { clip = file; });
grant(stream);
const stop = await active;
stop();
stop();
controller.abort();
assert.equal(stops, 2);
assert.equal(clip.name, 'voice.m4a');
assert.equal(await clip.text(), 'onetwo');

let uploads = 0;
globalThis.fetch = async (path, request) => {
  assert.equal(path, '/api/stt/transcribe');
  assert.equal(request.method, 'POST');
  assert.equal(request.body.get('natural'), 'true');
  assert.equal(request.body.get('defer_cleanup'), 'true');
  assert.equal(await request.body.get('file').text(), 'onetwo');
  uploads++;
  if (uploads === 1) throw new TypeError('offline');
  if (uploads === 2) return new Response('', { status: 413 });
  return Response.json({ text: '  A note.  ' });
};
const signal = new AbortController().signal;
await assert.rejects(transcribeNote(clip, signal), /offline/);
await assert.rejects(transcribeNote(clip, signal), /413/);
assert.equal(await transcribeNote(clip, signal), 'A note.');
assert.equal(uploads, 3);
console.log('PASS voice note capture, disposal and retry with identical audio');
