import { capabilities, capture, playSpeech } from '../voice/audio';
import { locale } from '../i18n';
import { playSharedVoice, SHARED_VOICE_PROVIDER, SharedVoiceFallback } from './sharedVoice';

/** Dictation and read-aloud share Jarvis's explicit provider and cleanup rules. */
export interface Dictation { done: Promise<string>; stop(): void; cancel(): void }

export async function startDictation(lang = 'auto', signal?: AbortSignal, project?: string, /** It ends by itself when the person stops talking. */ autoStop = false): Promise<Dictation> {
  const controller = new AbortController();
  const combined = signal ? AbortSignal.any([signal, controller.signal]) : controller.signal;
  const config = await capabilities('stt', combined);
  const recording = await capture(config, { signal: combined, lang, autoStop, natural: true, project });
  return { done: recording.done, stop: recording.stop, cancel: () => controller.abort() };
}

let current: AbortController | null = null;

export interface ReadSpeechOptions {
  sessionId?: string | null;
  signal?: AbortSignal;
  onStart?: () => void;
  onUnavailable?: (message: string) => void;
}

/** Resolves when playback ends, including a handled fallback to the visible reply. */
export async function readSpeech(text: string, options: ReadSpeechOptions = {}): Promise<void> {
  stopSpeaking();
  const controller = new AbortController();
  current = controller;
  const signal = options.signal ? AbortSignal.any([options.signal, controller.signal]) : controller.signal;
  const onAudio = (_: AnalyserNode | null, playing: boolean) => { if (playing) options.onStart?.(); };
  try {
    const config = await capabilities('tts', signal);
    if (config.provider === SHARED_VOICE_PROVIDER) {
      try {
        await playSharedVoice(text, config.language || locale(), options.sessionId ?? '', signal, { onAudio });
      } catch (error) {
        if (!(error instanceof SharedVoiceFallback)) throw error;
        options.onUnavailable?.(error.message);
      }
    } else {
      await playSpeech(text, config, signal, onAudio);
    }
  } finally {
    if (current === controller) current = null;
  }
}

/** Keep the existing start-of-playback contract for shortcut callers. */
export async function speak(text: string, options: ReadSpeechOptions = {}): Promise<() => void> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([options.signal, controller.signal]) : controller.signal;
  await new Promise<void>((resolve, reject) => {
    void readSpeech(text, { ...options, signal, onStart: () => { options.onStart?.(); resolve(); } })
      .then(resolve, reject);
  });
  return () => controller.abort();
}

export function stopSpeaking(): void { current?.abort(); current = null; }
