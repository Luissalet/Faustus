import { useEffect, useImperativeHandle, useRef, useState, type Ref } from 'react';
import { AudioLines, Mic, Paperclip, Square, X } from 'lucide-react';
import { t } from '../../i18n';
import { recordNote, transcribeNote, voiceNoteStore, type VoiceNote } from '../../lib/voice-note';
import './voice-note.css';

type Props = {
  ref: Ref<{ open(): void }>;
  session: string | null;
  onInsert: (text: string) => void;
};

/** Keyed by conversation and privacy mode. Never auto-send or automatically re-upload a restored clip. */
export function VoiceNoteTray({ ref, session, onInsert }: Props) {
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState<VoiceNote>();
  const [url, setUrl] = useState('');
  const [status, setStatus] = useState<'loading' | 'saving' | 'recording' | 'transcribing' | 'ready'>('loading');
  const [warning, setWarning] = useState('');
  const [stored, setStored] = useState(false);
  const life = useRef(new AbortController());
  const stop = useRef<() => void>(undefined);
  const picker = useRef<HTMLInputElement>(null);
  const nativeRecorder = useRef<HTMLInputElement>(null);
  useImperativeHandle(ref, () => ({ open: () => setOpen(true) }), []);

  useEffect(() => {
    const controller = new AbortController();
    life.current = controller;
    if (session) {
      void voiceNoteStore(session, 'load').then(saved => {
        if (controller.signal.aborted || !saved) return;
        setStored(true);
        setNote(saved);
        setOpen(true);
      }).catch(() => undefined).finally(() => {
        if (!controller.signal.aborted) setStatus('ready');
      });
    } else setStatus('ready');
    return () => controller.abort();
  }, [session]);

  const file = note?.file;
  useEffect(() => {
    if (!file) return;
    const source = URL.createObjectURL(file);
    setUrl(source);
    return () => URL.revokeObjectURL(source);
  }, [file]);

  async function save(file: File | null) {
    if (!file?.size) {
      setWarning(t('No audio was recorded. Try again or choose a file.'));
      setStatus('ready');
      return;
    }
    const clip = { file, id: crypto.getRandomValues(new Uint32Array(4)).join('-') };
    setStatus('saving');
    setWarning('');
    setNote(clip);
    if (session) {
      try {
        const saved = await voiceNoteStore(session, 'save', clip);
        setStored(saved?.id === clip.id);
      } catch {
        setStored(false);
      }
    }
    setStatus('ready');
  }

  async function record() {
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      nativeRecorder.current?.click();
      return;
    }
    setStatus('loading');
    setWarning('');
    try {
      stop.current = await recordNote(life.current.signal, file => void save(file));
      setStatus('recording');
    } catch {
      setWarning(t('Could not start the microphone. Choose an audio file instead.'));
      setStatus('ready');
    }
  }

  async function transcribe(clip: VoiceNote) {
    setWarning('');
    setStatus('transcribing');
    const signal = life.current.signal;
    try {
      const text = await transcribeNote(clip.file, signal);
      if (signal.aborted) return;
      if (!text) return setWarning(t('I did not hear anything.'));
      const result = { ...clip, text };
      setNote(result);
      if (session && stored) await voiceNoteStore(session, 'save', result).catch(() => undefined);
    } catch (error) {
      setWarning(error instanceof Error && error.message === '413'
        ? t('This audio is too large. Choose a shorter clip.')
        : t('Could not transcribe. The recording is still here. Check your connection and voice settings, then retry.'));
    } finally {
      setStatus('ready');
    }
  }

  async function clear(insert = false) {
    setStatus('saving');
    if (session && stored && note) {
      try {
        // Claim the take once, even if the same conversation is open in another tab.
        if (!await voiceNoteStore(session, 'discard', note, life.current.signal)) insert = false;
      } catch {
        setWarning(t('Could not remove the recording from this device. Try again.'));
        setStatus('ready');
        return;
      }
    }
    if (life.current.signal.aborted) return;
    if (insert && note?.text) onInsert(note.text);
    setNote(undefined);
    setUrl('');
    setStored(false);
    setWarning('');
    setOpen(false);
    setStatus('ready');
  }

  if (!open) return null;
  const busy = status !== 'ready';
  return (
    <section className="fs-voice-note" aria-label={t('Voice note')} data-testid="voice-note">
      <header>
        <AudioLines size={16} aria-hidden="true" />
        <strong>{t('Voice note')}</strong>
        <button type="button" className="fs-studio__chip" disabled={busy} onClick={() => void clear()}>
          <X size={14} />{note ? t('Discard') : t('Close')}
        </button>
      </header>
      {note ? <>
        <audio controls src={url || undefined} aria-label={t('Voice note')} />
        {note.text && <p className="fs-voice-note__text">{note.text}</p>}
        <footer>
          <span role="status">{status === 'transcribing' ? t('Transcribing…') : stored
            ? t('Saved on this device') : t('In this tab only')}</span>
          {note.text
            ? <button type="button" className="fs-studio__chip" disabled={busy}
                onClick={() => void clear(true)}>{t('Add to draft')}</button>
            : <button type="button" className="fs-studio__chip" disabled={busy}
                onClick={() => void transcribe(note)}>{warning ? t('Retry') : t('Transcribe')}</button>}
        </footer>
      </> : status === 'recording' ? (
        <button type="button" className="fs-studio__chip" onClick={() => stop.current?.()}>
          <Square size={14} />{t('Stop recording')}
        </button>
      ) : (
        <footer>
          <button type="button" className="fs-studio__chip" disabled={busy} onClick={() => void record()}>
            <Mic size={14} />{t('Record audio')}
          </button>
          <button type="button" className="fs-studio__chip" disabled={busy} onClick={() => picker.current?.click()}>
            <Paperclip size={14} />{t('Choose audio')}
          </button>
          <input ref={nativeRecorder} hidden type="file" accept="audio/*" capture="user"
            onChange={event => void save(event.target.files?.[0] ?? null)} />
          <input ref={picker} hidden type="file" accept="audio/*" data-testid="voice-note-file"
            onChange={event => void save(event.target.files?.[0] ?? null)} />
        </footer>
      )}
      {warning && <p role="alert">{warning}</p>}
    </section>
  );
}
