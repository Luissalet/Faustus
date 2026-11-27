import { locale, t } from '../i18n';
import { heardMs, parseMarks, type Playback } from './visemes';
import { BARGE_IN_MS, BARGE_IN_THRESHOLD, SpeculativeTranscript, TurnDetector, spokenText, isStopPhrase, isHallucination, dictationEditTimeout, canCaptureSpeech } from './engine';

export interface SpeechCapabilities {
  provider: string;
  configured: boolean;
  dependency_installed: boolean;
  execution: 'local' | 'browser' | 'endpoint' | 'disabled';
  model: string;
  language: string;
  voice: string;
  /** Extra whole-utterance stop phrases from the `voice_stop_phrases` setting, only set on the stt capabilities. */
  stop_phrases?: string[];
}
export async function capabilities(kind: 'stt' | 'tts', signal?: AbortSignal): Promise<SpeechCapabilities> {
  const response = await fetch(`/api/${kind}/capabilities`, { credentials: 'same-origin', signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(15000)]) : AbortSignal.timeout(15000) });
  if (!response.ok) throw new Error(t('Could not load voice settings. Refresh or check the server.'));
  return response.json();
}

export function audioLevel(analyser: AnalyserNode): number {
  const data = new Uint8Array(analyser.fftSize);
  analyser.getByteTimeDomainData(data);
  return Math.sqrt(data.reduce((sum, n) => sum + ((n - 128) / 128) ** 2, 0) / data.length);
}

type Recognition = {
  lang: string; interimResults: boolean; continuous: boolean;
  onresult: ((event: { results: ArrayLike<ArrayLike<{ transcript: string }> & { isFinal: boolean }> }) => void) | null;
  onerror: ((event: { error: string }) => void) | null;
  onend: (() => void) | null;
  onspeechend?: (() => void) | null;
  start(): void; stop(): void; abort(): void;
};
function recognitionConstructor() {
  const w = window as unknown as { SpeechRecognition?: new () => Recognition; webkitSpeechRecognition?: new () => Recognition };
  return w.SpeechRecognition ?? w.webkitSpeechRecognition;
}
export interface Capture {
  readonly language?: string;
  readonly rawText?: string;
  /** How long the server spent transcribing the last recording (its own clock), when it said. */
  readonly sttServerMs?: number;
  done: Promise<string>;
  stop(): void;
  cancel(): void;
  analyser: AnalyserNode | null;
}
export interface OpenMic {
  stream: MediaStream;
  ctx: AudioContext;
  analyser: AnalyserNode;
  close(): void;
}
/** Opens the microphone once and keeps it hot: reused across an entire
 * hands-free session (listening turns and the barge-in watch while Faustus
 * speaks) so a new turn never waits on a fresh permission/device round trip,
 * and the first words of a barge-in are not lost to setup latency. */
export async function openMic(deviceId?: string): Promise<OpenMic> {
  if (!navigator.mediaDevices?.getUserMedia) throw new Error(t('Microphone access needs HTTPS or localhost and a supported browser.'));
  const stream = await navigator.mediaDevices.getUserMedia({ audio: {
    echoCancellation: true, noiseSuppression: true, autoGainControl: true,
    ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
  } });
  const ctx = new AudioContext();
  await ctx.resume();
  const source = ctx.createMediaStreamSource(stream);
  const analyser = ctx.createAnalyser(); analyser.fftSize = 512;
  source.connect(analyser);
  let closed = false;
  return {
    stream, ctx, analyser,
    close() {
      if (closed) return; closed = true;
      stream.getTracks().forEach(track => track.stop());
      source.disconnect();
      if (ctx.state !== 'closed') void ctx.close();
    },
  };
}

/** Polls `analyser` and fires `onSpeech` once energy stays above
 * BARGE_IN_THRESHOLD for BARGE_IN_MS straight (debounced by any dip below
 * threshold). Used both to detect barge-in while Faustus is speaking and,
 * more generally, as a cheap "someone started talking" watcher. */
export function watchForSpeech(analyser: AnalyserNode, signal: AbortSignal, onSpeech: () => void): void {
  let voicedSince = 0;
  const timer = window.setInterval(() => {
    if (signal.aborted) { clearInterval(timer); return; }
    const level = audioLevel(analyser);
    const now = performance.now();
    if (level > BARGE_IN_THRESHOLD) {
      if (!voicedSince) voicedSince = now;
      if (now - voicedSince >= BARGE_IN_MS) { clearInterval(timer); onSpeech(); }
    } else {
      voicedSince = 0;
    }
  }, 30);
  signal.addEventListener('abort', () => clearInterval(timer), { once: true });
}

export interface CaptureOptions {
  signal: AbortSignal;
  /** Clean fillers and spoken self-corrections after recognition. */
  natural?: boolean;
  project?: string;
  deviceId?: string;
  autoStop?: boolean;
  lang?: string;
  /** 'silence' duration (ms) the built-in TurnDetector waits before ending the turn. Defaults to TurnDetector's own default. */
  silenceMs?: number;
  /** Pause (ms) after which the recording so far is transcribed speculatively while the end of the turn is confirmed; 0 turns it off. */
  eagerMs?: number;
  /** Reuse an already-open microphone (see `openMic`) instead of requesting a fresh one: skips the permission/device round trip. Not applicable to browser speech recognition. */
  mic?: OpenMic;
  /** Recent conversation language, used only for uncertain short local audio. */
  languageHint?: string;
  onPartial?: (text: string) => void;
  onTranscribing?: () => void;
  /** Another recorder with the same contract (the streaming voice session, ./stream.ts); default: record and POST. */
  raw?: (options: CaptureOptions) => Promise<Capture>;
}
const aborted = () => new DOMException('Cancelled', 'AbortError');

type Transcription = { text?: string; language?: string; raw_text?: string; server_ms?: number };

export async function capture(config: SpeechCapabilities, options: CaptureOptions): Promise<Capture> {
  const controller = new AbortController();
  const signal = AbortSignal.any([options.signal, controller.signal]);
  let transcribing = false;
  const onTranscribing = () => { if (!transcribing) { transcribing = true; options.onTranscribing?.(); } };
  const recording = options.raw
    ? await options.raw({ ...options, signal, onTranscribing })
    : await captureRaw(config, { ...options, signal, onTranscribing });
  let rawText = '';
  const done = recording.done.then(async text => {
    signal.throwIfAborted();
    rawText = recording.rawText || text;
    if (!options.natural || !text || isStopPhrase(text, config.stop_phrases) || isHallucination(text)) return text;
    onTranscribing();
    try {
      const response = await fetch('/api/stt/polish', {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, mode: 'clean', language: recording.language || options.lang || '',
          ...(options.project ? { project: options.project } : {}),
          ...(rawText !== text ? { raw_text: rawText } : {}) }),
        signal: AbortSignal.any([signal, AbortSignal.timeout(dictationEditTimeout(text) + 2000)]),
      });
      signal.throwIfAborted();
      if (!response.ok) return text;
      const result = await response.json() as { text?: string; status?: string };
      signal.throwIfAborted();
      return ['edited', 'unchanged'].includes(result.status || '') && typeof result.text === 'string' ? result.text.trim() : text;
    } catch {
      signal.throwIfAborted();
      return text;
    }
  });
  done.catch(() => undefined);
  return {
    done, stop: recording.stop, cancel: () => { controller.abort(); recording.cancel(); },
    analyser: recording.analyser, get language() { return recording.language; }, get rawText() { return rawText; },
    get sttServerMs() { return recording.sttServerMs; },
  };
}

async function captureRaw(config: SpeechCapabilities, options: CaptureOptions): Promise<Capture> {
  const { signal } = options;
  signal.throwIfAborted();
  if (!canCaptureSpeech(config, options.natural)) throw new Error(t('Enable a speech recognition provider in Settings → Voice.'));
  if (config.execution === 'browser') {
    const Ctor = recognitionConstructor();
    if (!Ctor) throw new Error(t('This browser cannot transcribe speech. Choose local Whisper in Settings → Voice.'));
    const rec = new Ctor();
    rec.lang = options.lang && options.lang !== 'auto' ? options.lang : config.language || locale();
    rec.interimResults = true; rec.continuous = false;
    let resolve!: (text: string) => void, reject!: (e: Error) => void, text = '';
    const done = new Promise<string>((yes, no) => { resolve = yes; reject = no; });
    const cancel = () => { rec.abort(); reject(aborted()); };
    const timer = window.setTimeout(() => rec.stop(), 60000);
    const cleanup = () => { clearTimeout(timer); signal.removeEventListener('abort', cancel); };
    rec.onresult = e => {
      text = Array.from(e.results, r => r[0]?.transcript || '').join(' ').trim();
      options.onPartial?.(text);
    };
    rec.onerror = e => { cleanup(); reject(new Error(e.error)); };
    // The person stopped talking: mark it for the voice timeline whether or not the
    // optional dictation clean-up runs afterwards (`capture` ignores repeat calls).
    rec.onspeechend = () => { if (!signal.aborted) options.onTranscribing?.(); };
    rec.onend = () => {
      cleanup();
      if (signal.aborted) { reject(aborted()); return; }
      if (text) options.onTranscribing?.();
      resolve(text);
    };
    signal.addEventListener('abort', cancel, { once: true });
    done.catch(() => undefined);
    try { rec.start(); } catch (e) { cleanup(); throw e; }
    return { done, stop: () => rec.stop(), cancel, analyser: null, language: rec.lang };
  }
  if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) throw new Error(t('Microphone access needs HTTPS or localhost and a supported browser.'));
  const reused = options.mic;
  const stream = reused?.stream ?? await navigator.mediaDevices.getUserMedia({ audio: {
    echoCancellation: true, noiseSuppression: true, autoGainControl: true,
    ...(options.deviceId ? { deviceId: { exact: options.deviceId } } : {}),
  } });
  if (signal.aborted) { if (!reused) stream.getTracks().forEach(t => t.stop()); throw aborted(); }
  let ctx: AudioContext | null = null;
  try {
    let analyser: AnalyserNode;
    let source: MediaStreamAudioSourceNode | null = null;
    if (reused) {
      analyser = reused.analyser;
    } else {
      ctx = new AudioContext();
      await ctx.resume();
      signal.throwIfAborted();
      source = ctx.createMediaStreamSource(stream);
      analyser = ctx.createAnalyser(); analyser.fftSize = 512;
      source.connect(analyser);
    }
    const mime = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4'].find(x => MediaRecorder.isTypeSupported(x));
    const recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    const chunks: Blob[] = [];
    let bytes = 0, resolve!: (s: string) => void, reject!: (e: Error) => void;
    const done = new Promise<string>((yes, no) => { resolve = yes; reject = no; });
    done.catch(() => undefined);
    const detector = new TurnDetector(options.silenceMs);
    const speculation = new SpeculativeTranscript<Transcription>(options.autoStop ? options.eagerMs ?? 350 : 0);
    const start = performance.now();
    let voiced = false, cancelled = false, detectedLanguage = '';
    const stop = () => { if (recorder.state !== 'inactive') recorder.stop(); };
    const cancel = () => { cancelled = true; speculation.drop(); stop(); reject(aborted()); cleanup(); };
    const cleanup = () => {
      clearInterval(timer); signal.removeEventListener('abort', cancel);
      if (!reused) { stream.getTracks().forEach(t => { t.onended = null; t.stop(); }); source?.disconnect(); }
      if (ctx?.state !== 'closed') void ctx?.close();
    };
    const timer = window.setInterval(() => {
      const now = performance.now();
      const level = audioLevel(analyser); if (level > 0.025) { voiced = true; speculation.voice(now); }
      if ((options.autoStop && detector.push(level, now) !== 'continue') || now - start > 60000) { stop(); return; }
      if (recorder.state === 'recording' && speculation.shouldSnapshot(detector, now)) {
        speculation.want(now);
        try { recorder.requestData(); } catch { speculation.voice(now + 1); }
      }
    }, 50);
    // One STT request for the recording so far; its own controller so a
    // withdrawn guess stops costing anything.
    let serverMs: number | undefined;
    let rawText: string | undefined;
    const transcribe = async (blob: Blob, extra: AbortSignal): Promise<Transcription> => {
      const fd = new FormData();
      fd.append('file', blob, recorder.mimeType.includes('mp4') ? 'voice.mp4' : 'voice.webm');
      fd.append('expected_provider', config.provider);
      if (options.natural) {
        fd.append('natural', 'true');
        // Check stop phrases before polishing the final capture and saving it to history.
        fd.append('defer_cleanup', 'true');
        if (options.project) fd.append('project', options.project);
      }
      if (options.lang) fd.append('language', options.lang);
      const hint = options.languageHint?.split('-')[0];
      if (hint === 'es' || hint === 'en') fd.append('language_hint', hint);
      const response = await fetch('/api/stt/transcribe', { method: 'POST', body: fd, credentials: 'same-origin', signal: AbortSignal.any([signal, extra, AbortSignal.timeout(120000)]) });
      if (!response.ok) throw new Error(t('Transcription failed. Check Settings → Voice and try again.'));
      return await response.json() as Transcription;
    };
    const finishTranscript = (result: Transcription) => {
      signal.throwIfAborted();
      serverMs = typeof result.server_ms === 'number' ? result.server_ms : undefined;
      detectedLanguage = result.language || (options.lang === 'auto' ? '' : options.lang || config.language);
      rawText = result.raw_text;
      resolve(result.text?.trim() || '');
    };
    recorder.ondataavailable = e => {
      bytes += e.data.size;
      if (bytes > 16 * 1024 * 1024) { reject(new Error(t('Recording is too large. Try a shorter message.'))); cancel(); }
      else if (e.data.size) chunks.push(e.data);
      if (speculation.wantedAt && recorder.state === 'recording' && chunks.length) {
        const guess = new AbortController();
        speculation.start(transcribe(new Blob(chunks.slice(), { type: recorder.mimeType }), guess.signal), () => guess.abort());
      }
    };
    recorder.onerror = () => { reject(new Error(t('Recording failed. Reconnect your microphone and retry.'))); cancel(); };
    for (const track of stream.getTracks()) track.onended = () => { reject(new Error(t('Microphone disconnected. Reconnect it and retry.'))); cancel(); };
    recorder.onstop = async () => {
      cleanup();
      if (signal.aborted || cancelled) { reject(aborted()); return; }
      const early = speculation.take();
      if (!voiced || !bytes) { resolve(''); return; }
      options.onTranscribing?.();
      if (early) {
        // Nothing was said after the snapshot: its transcript is the turn's.
        try {
          finishTranscript(await early);
          console.debug('[voice] speculative transcript used');
          return;
        } catch (e) {
          if (signal.aborted) { reject(e as Error); return; }
          // The guess failed: transcribe the whole recording as before.
        }
      }
      try {
        finishTranscript(await transcribe(new Blob(chunks, { type: recorder.mimeType }), new AbortController().signal));
      } catch (e) { reject(e as Error); }
    };
    signal.addEventListener('abort', cancel, { once: true });
    recorder.start(250);
    return { done, stop, cancel, analyser, get language() { return detectedLanguage; },
      get rawText() { return rawText; }, get sttServerMs() { return serverMs; } };
  } catch (e) {
    if (!reused) stream.getTracks().forEach(t => t.stop());
    if (ctx?.state !== 'closed') void ctx?.close();
    throw e;
  }
}

/** Resolves at playback END. Abort stops audio and invalidates pending synthesis. */
let outputLease: AbortController | null = null;
/** `onSynth` fires once the speech provider returned the audio, before it plays (the "first speech chunk ready" mark). */
export type OnSynth = (info: { serverMs: number | null }) => void;
/** `onPlayback` fires with what is being said and where the audio is (see ./visemes) while it plays, and with null when it stops. */
export type OnPlayback = (playback: Playback | null) => void;
export async function playSpeech(text: string, config: SpeechCapabilities, signal: AbortSignal, onAudio?: (analyser: AnalyserNode | null, playing: boolean) => void, onSynth?: OnSynth, onPlayback?: OnPlayback): Promise<void> {
  outputLease?.abort();
  const lease = new AbortController(); outputLease = lease;
  try {
    await playSegment(text, config, AbortSignal.any([signal, lease.signal]), onAudio, onSynth, onPlayback);
  } finally { if (outputLease === lease) outputLease = null; }
}

function base64Blob(data: unknown, mime: unknown): Blob | null {
  if (typeof data !== 'string' || !data) return null;
  try {
    const binary = atob(data), bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return new Blob([bytes], { type: typeof mime === 'string' && mime ? mime : 'audio/wav' });
  } catch { return null; }
}

async function playSegment(text: string, config: SpeechCapabilities, signal: AbortSignal, onAudio?: (analyser: AnalyserNode | null, playing: boolean) => void, onSynth?: OnSynth, onPlayback?: OnPlayback): Promise<void> {
  signal.throwIfAborted();
  const clean = spokenText(text).slice(0, 5000);
  if (!clean) return;
  if (!config.configured || !config.dependency_installed) throw new Error(t('Enable a speech output provider in Settings → Voice.'));
  if (config.execution === 'browser') {
    if (!window.speechSynthesis) throw new Error(t('This browser has no speech output.'));
    await new Promise<void>((resolve, reject) => {
      const utter = new SpeechSynthesisUtterance(clean); utter.lang = config.language || locale();
      // Only installed device voices: never silently send response text to a cloud voice.
      const voices = speechSynthesis.getVoices().filter(v => v.localService);
      const voice = voices.find(v => v.lang.startsWith(utter.lang.split('-')[0]));
      if (!voice) { reject(new Error(t('No local browser voice for this language. Configure a speech output provider.'))); return; }
      utter.voice = voice;
      const cancel = () => { speechSynthesis.cancel(); finish(aborted()); };
      const finish = (error?: Error) => { clearTimeout(timer); signal.removeEventListener('abort', cancel); onAudio?.(null, false); error ? reject(error) : resolve(); };
      const timer = window.setTimeout(() => { speechSynthesis.cancel(); finish(new Error(t('Speech playback timed out.'))); }, 120000);
      signal.addEventListener('abort', cancel, { once: true });
      onSynth?.({ serverMs: null });   // the browser voice has no synthesis step to wait for
      utter.onstart = () => onAudio?.(null, true);
      utter.onend = () => finish(); utter.onerror = e => finish(new Error(e.error));
      speechSynthesis.speak(utter);
    });
    return;
  }
  const response = await fetch('/api/tts/synthesize', {
    method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
    // `marks`: when each word starts and which mouth shape each sound has, in the same JSON body as the audio (docs/api/tts-marks.md).
    body: JSON.stringify({ text: clean, format: 'base64', marks: true, use_cache: false, expected_provider: config.provider, language: config.language || locale() }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(120000)]),
  });
  if (!response.ok) throw new Error(t('Speech output failed. The full response is still in the chat.'));
  let blob: Blob, marks = null as ReturnType<typeof parseMarks>;
  if ((response.headers?.get?.('content-type') || '').includes('application/json')) {
    const body = await response.json() as { audio?: unknown; mime?: unknown; marks?: unknown };
    signal.throwIfAborted();
    const decoded = base64Blob(body.audio, body.mime);
    if (!decoded) throw new Error(t('Speech output failed. The full response is still in the chat.'));
    blob = decoded; marks = parseMarks(body.marks, clean);
  } else blob = await response.blob();
  signal.throwIfAborted();
  const synthHeader = Number(response.headers?.get?.('X-Faustus-Synth-Ms'));
  onSynth?.({ serverMs: Number.isFinite(synthHeader) && response.headers?.get?.('X-Faustus-Synth-Ms') != null ? synthHeader : null });
  const url = URL.createObjectURL(blob), audio = new Audio(url);
  let ctx: AudioContext | null = null;
  try {
    ctx = new AudioContext(); await ctx.resume(); signal.throwIfAborted();
    const source = ctx.createMediaElementSource(audio), analyser = ctx.createAnalyser();
    analyser.fftSize = 512; source.connect(analyser); analyser.connect(ctx.destination);
    await new Promise<void>((resolve, reject) => {
      const finish = (error?: Error) => { clearTimeout(timer); signal.removeEventListener('abort', cancel); error ? reject(error) : resolve(); };
      const cancel = () => { audio.pause(); finish(aborted()); };
      const timer = window.setTimeout(() => { audio.pause(); finish(new Error(t('Speech playback timed out.'))); }, 120000);
      signal.addEventListener('abort', cancel, { once: true });
      audio.onended = () => finish(); audio.onerror = () => finish(new Error(t('Could not play speech audio.')));
      audio.onplaying = () => {
        onAudio?.(analyser, true);
        onPlayback?.({ text: clean, marks, currentMs: () => heardMs(audio.currentTime, ctx?.outputLatency) });
      };
      void audio.play().catch(e => finish(e));
    });
  } finally {
    audio.pause(); audio.removeAttribute('src'); audio.load(); URL.revokeObjectURL(url);
    if (ctx?.state !== 'closed') void ctx?.close();
    onAudio?.(null, false);
    onPlayback?.(null);
  }
}
