import assert from 'node:assert/strict';
import { build } from 'esbuild';

const result = await build({
  entryPoints: ['studio/src/adapters/speech.ts'],
  bundle: true, format: 'esm', platform: 'node', write: false,
});
globalThis.window = globalThis;
globalThis.document = { documentElement: {} };
globalThis.localStorage = { getItem: () => 'es' };
const { readSpeech, stopSpeaking } = await import('data:text/javascript;base64,' +
  Buffer.from(result.outputFiles[0].text).toString('base64'));

const encoder = new TextEncoder();
const text = 'Cuesta 1.500 €. Abre el plano del 27/11.';
const scheduled = [];
const closed = [];
globalThis.AudioContext = class {
  state = 'running';
  currentTime = 0;
  destination = {};
  async resume() {}
  async close() { this.state = 'closed'; closed.push(this); }
  createAnalyser() { return { connect() {}, disconnect() {} }; }
  createBuffer(_, frames, rate) {
    const pcm = new Float32Array(frames);
    return { duration: frames / rate, getChannelData: () => pcm };
  }
  createBufferSource() {
    return {
      connect() {}, disconnect() {},
      start(at) {
        scheduled.push({ at, pcm: Array.from(this.buffer.getChannelData(0)) });
        queueMicrotask(() => this.onended());
      },
      stop() { this.onended?.(); },
    };
  }
};

const capability = { provider: 'shared', configured: true, dependency_installed: true };
const start = { type: 'start', sample_rate: 24000, buffer_frames: 2 };
const frameA = { type: 'audio', offset_frames: 0, frames: 2, data_base64: 'AQACAA==' };
const frameB = { type: 'audio', offset_frames: 2, frames: 2, data_base64: 'AwAEAA==' };
const end = { type: 'end', state: 'succeeded' };
let requests = [];
let wire;
function send(...frames) {
  wire.enqueue(encoder.encode(frames.map(frame => JSON.stringify(frame) + '\n').join('')));
}

let onStream;
globalThis.fetch = async (url, options) => {
  requests.push(url);
  if (url === '/api/tts/capabilities') return Response.json(capability);
  assert.equal(url, '/api/tts/stream');
  assert.deepEqual(JSON.parse(options.body), { text, language: 'es-ES', session_id: 'chat-qa' });
  assert.equal(options.headers.Authorization, undefined);
  return new Response(new ReadableStream({ start(controller) { wire = controller; onStream?.(); } }));
};

let entered;
const requested = new Promise(resolve => { onStream = resolve; });
const started = new Promise(resolve => { entered = resolve; });
const playback = readSpeech(text, { sessionId: 'chat-qa', onStart: entered, onUnavailable: assert.fail });
await requested;
send(start, frameA);
await started;
assert.equal(scheduled.length, 1, 'first PCM played before the second frame and terminal event');
send(frameB, end);
wire.close();
await playback;
assert.deepEqual(scheduled.map(item => item.pcm), [[1 / 32768, 2 / 32768], [3 / 32768, 4 / 32768]]);
assert.equal(scheduled[1].at, scheduled[0].at + 2 / 24000);
assert.deepEqual(requests, ['/api/tts/capabilities', '/api/tts/stream']);

requests = [];
let notify;
const failureStarted = new Promise(resolve => { onStream = resolve; });
const failure = readSpeech(text, { sessionId: 'chat-qa', onStart: assert.fail, onUnavailable: message => { notify = message; } });
await failureStarted;
send({ type: 'end', state: 'unavailable', reason: 'timeout' });
wire.close();
await failure;
assert.equal(notify, 'Voz no disponible. La respuesta está en el chat.');
assert.equal(scheduled.length, 2);
assert.deepEqual(requests, ['/api/tts/capabilities', '/api/tts/stream']);

const lateStarted = new Promise(resolve => { onStream = resolve; });
let lateNotices = 0;
const late = readSpeech(text, { sessionId: 'chat-qa', onUnavailable: () => lateNotices++ });
await lateStarted;
send(start, frameA, { type: 'end', state: 'unavailable', reason: 'service_unreachable' });
wire.close();
await late;
assert.equal(lateNotices, 1);
assert.equal(scheduled.length, 3);

const cancelStarted = new Promise(resolve => { onStream = resolve; });
const cancelled = readSpeech(text, { sessionId: 'chat-qa', onStart: assert.fail, onUnavailable: assert.fail });
await cancelStarted;
stopSpeaking();
send(start, frameA, end);
wire.close();
await assert.rejects(cancelled, { name: 'AbortError' });
assert.equal(scheduled.length, 3);
assert.equal(closed.length, 4);
console.log('ALL OK: shared read-aloud, progressive PCM, quiet fallback before/after starting, cancellation');
