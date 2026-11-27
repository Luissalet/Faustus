import { locale } from '../i18n';
import type { Playback } from '../voice/visemes';

export const SHARED_VOICE_PROVIDER = 'shared';

const copy = {
  title: { en: 'Shared service voice', es: 'Voz del servicio común' },
  connection: { en: 'Voice connection', es: 'Conexión de voz' },
  gateway: { en: 'Through the Hub', es: 'A través del Hub' },
  direct: { en: 'Direct connection', es: 'Conexión directa' },
  url: { en: 'Voice service URL', es: 'URL del servicio de voz' },
  token: { en: 'Voice service token', es: 'Token del servicio de voz' },
  unavailable: { en: 'Voice unavailable. The reply is in the chat.', es: 'Voz no disponible. La respuesta está en el chat.' },
};

export function sharedVoiceText(key: keyof typeof copy): string {
  return copy[key][locale().startsWith('es') ? 'es' : 'en'];
}

export class SharedVoiceFallback extends Error {
  constructor() {
    super(sharedVoiceText('unavailable'));
    this.name = 'SharedVoiceFallback';
  }
}

type SharedEvent =
  | { type: 'start'; sample_rate: number; buffer_frames: number }
  | { type: 'audio'; offset_frames: number; frames: number; data_base64: string }
  | { type: 'end'; state: 'succeeded' | 'unavailable' };

type SharedPlayback = {
  onAudio?: (analyser: AnalyserNode | null, playing: boolean) => void;
  onFirstAudio?: () => void;
  onPlayback?: (playback: Playback | null) => void;
};

async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<SharedEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let pending = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      const lines = (pending + decoder.decode(value, { stream: true })).split('\n');
      pending = lines.pop() ?? '';
      for (const line of lines) if (line) yield JSON.parse(line) as SharedEvent;
    }
    if (pending + decoder.decode()) throw new SharedVoiceFallback();
  } finally {
    await reader.cancel().catch(() => {});
  }
}

export async function playSharedVoice(
  text: string, language: string, sessionId: string, signal: AbortSignal, callbacks: SharedPlayback = {},
): Promise<void> {
  let context: AudioContext | undefined;
  let analyser: AnalyserNode | undefined;
  const active = new Set<AudioBufferSourceNode>();
  let resolvePlayback: (() => void) | undefined;
  let firstAt: number | undefined;
  let nextAt = 0;
  const stop = () => {
    for (const source of active) source.stop();
    resolvePlayback?.();
  };
  signal.addEventListener('abort', stop, { once: true });

  try {
    signal.throwIfAborted();
    context = new AudioContext();
    await context.resume();
    const ctx = context;
    analyser = ctx.createAnalyser();
    analyser.fftSize = 512;
    analyser.connect(ctx.destination);
    const output = analyser;
    const schedule = (buffer: AudioBuffer) => {
      const source = ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(output);
      source.onended = () => {
        active.delete(source);
        source.disconnect();
        if (!active.size) resolvePlayback?.();
      };
      const now = ctx.currentTime;
      const startAt = Math.max(nextAt, now + (nextAt < now || firstAt === undefined ? 0.025 : 0));
      source.start(startAt);
      active.add(source);
      nextAt = startAt + buffer.duration;
      if (firstAt === undefined) {
        firstAt = startAt;
        callbacks.onAudio?.(output, true);
        callbacks.onPlayback?.({
          text, marks: null, currentMs: () => Math.max(0, (ctx.currentTime - startAt - (ctx.outputLatency || 0)) * 1000),
        });
      }
    };

    const response = await fetch('/api/tts/stream', {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, language, session_id: sessionId }), signal,
    });
    if (!response.ok || !response.body) throw new SharedVoiceFallback();
    let format: Extract<SharedEvent, { type: 'start' }> | undefined;
    let offset = 0;
    let succeeded = false;
    const buffered: AudioBuffer[] = [];
    for await (const event of readEvents(response.body)) {
      signal.throwIfAborted();
      if (event.type === 'end') {
        succeeded = event.state === 'succeeded' && offset > 0;
        break;
      }
      if (event.type === 'start' && !format && Number.isInteger(event.sample_rate) && event.sample_rate > 0
          && Number.isInteger(event.buffer_frames) && event.buffer_frames > 0) {
        format = event;
        continue;
      }
      if (!format || event.type !== 'audio' || event.offset_frames !== offset
          || !Number.isInteger(event.frames) || event.frames < 1) throw new SharedVoiceFallback();
      const bytes = atob(event.data_base64);
      if (bytes.length !== event.frames * 2) throw new SharedVoiceFallback();
      const buffer = ctx.createBuffer(1, event.frames, format.sample_rate);
      const pcm = buffer.getChannelData(0);
      for (let index = 0; index < pcm.length; index++) {
        const signed = bytes.charCodeAt(index * 2) | (bytes.charCodeAt(index * 2 + 1) << 8);
        pcm[index] = (signed >= 32768 ? signed - 65536 : signed) / 32768;
      }
      if (!offset) callbacks.onFirstAudio?.();
      offset += event.frames;
      if (firstAt === undefined) {
        buffered.push(buffer);
        if (offset >= format.buffer_frames) {
          for (const part of buffered) schedule(part);
          buffered.length = 0;
        }
      } else schedule(buffer);
    }
    if (!succeeded) throw new SharedVoiceFallback();
    for (const part of buffered) schedule(part);
    if (active.size) await new Promise<void>(resolve => { resolvePlayback = resolve; });
    signal.throwIfAborted();
  } catch {
    signal.throwIfAborted();
    throw new SharedVoiceFallback();
  } finally {
    signal.removeEventListener('abort', stop);
    stop();
    analyser?.disconnect();
    if (context && context.state !== 'closed') await context.close().catch(() => {});
    callbacks.onAudio?.(null, false);
    callbacks.onPlayback?.(null);
  }
}
