/** A pending recording lives on this device. Only explicit insertion hands it to the conversation draft. */
export type VoiceNote = { id: string; file: File; text?: string };

const STORE = 'clips';

export async function voiceNoteStore(
  sessionId: string, operation: 'load' | 'save' | 'discard', note?: VoiceNote, signal?: AbortSignal,
): Promise<VoiceNote | undefined> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open('faustus-voice-notes', 1);
    open.onupgradeneeded = () => open.result.createObjectStore(STORE);
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });
  try {
    return await new Promise<VoiceNote | undefined>((resolve, reject) => {
      signal?.throwIfAborted();
      const tx = db.transaction(STORE, operation === 'load' ? 'readonly' : 'readwrite');
      const abort = () => { try { tx.abort(); } catch { /* already committed */ } };
      signal?.addEventListener('abort', abort);
      const store = tx.objectStore(STORE);
      let result: VoiceNote | undefined;
      const read = store.get(sessionId);
      read.onsuccess = () => {
        result = read.result;
        if (operation === 'load' || !note) return;
        // A late transcript or discard in another tab cannot replace a newer take.
        if (result ? result.id !== note.id : operation === 'discard' || note.text) {
          result = undefined;
          return;
        }
        if (operation === 'discard') store.delete(sessionId);
        else store.put(note, sessionId);
        result = note;
      };
      tx.oncomplete = () => {
        signal?.removeEventListener('abort', abort);
        resolve(result);
      };
      tx.onabort = () => {
        signal?.removeEventListener('abort', abort);
        reject(tx.error);
      };
    });
  } finally {
    db.close();
  }
}

export async function transcribeNote(file: File, signal: AbortSignal): Promise<string> {
  const body = new FormData();
  body.append('file', file);
  // Match Studio's dictation path, including the shared recognizer, without an LLM cleanup pass.
  body.append('natural', 'true');
  body.append('defer_cleanup', 'true');
  const response = await fetch('/api/stt/transcribe', {
    method: 'POST', credentials: 'same-origin', body,
    signal: AbortSignal.any([signal, AbortSignal.timeout(120000)]),
  });
  if (!response.ok) throw new Error(String(response.status));
  const result = await response.json();
  return typeof result.text === 'string' ? result.text.trim() : '';
}

/** The OS audio picker still works on a LAN origin without getUserMedia. */
export async function recordNote(signal: AbortSignal, finish: (file: File | null) => void) {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  const release = () => stream.getTracks().forEach(track => track.stop());
  try {
    signal.throwIfAborted();
    const recorder = new MediaRecorder(stream);
    const chunks: Blob[] = [];
    let failed = false;
    const stop = () => { if (recorder.state !== 'inactive') recorder.stop(); };
    signal.addEventListener('abort', stop, { once: true });
    recorder.ondataavailable = ({ data }) => { if (data.size) chunks.push(data); };
    recorder.onerror = () => { failed = true; };
    recorder.onstop = () => {
      release();
      signal.removeEventListener('abort', stop);
      const type = recorder.mimeType || chunks[0]?.type;
      const ext = type?.includes('mp4') ? 'm4a' : type?.includes('ogg') ? 'ogg' : 'webm';
      finish(!failed && chunks.length ? new File(chunks, `voice.${ext}`, { type }) : null);
    };
    recorder.start();
    return stop;
  } catch (error) {
    release();
    throw error;
  }
}
