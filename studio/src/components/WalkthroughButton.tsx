import { useEffect, useId, useState } from 'react';
import { Video } from 'lucide-react';
import { Button } from './Button';
import { t } from '../i18n';
import { walkthrough, type Recording } from '../adapters/task-walkthrough';

/** A delivery action in the existing turn summary, using the normal Prospero job. */
export function WalkthroughButton({ answer }: { answer: string }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [url, setUrl] = useState(() => answer.match(/https?:\/\/[^\s<>\[\])]+/)?.[0] ?? '');
  const [captions, setCaptions] = useState(() => t('First view\nWhat the page has\nResult'));
  const [recording, setRecording] = useState<Recording | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = Boolean(recording && !['done', 'failed', 'cancelled'].includes(recording.state));

  useEffect(() => {
    if (!pending || !recording?.job_id) return;
    let active = true;
    const timer = window.setTimeout(() => {
      walkthrough({ job_id: recording.job_id }).then(result => {
        if (active) { setRecording(result); setError(result.error ?? ''); }
      }).catch(reason => {
        if (active) { setError((reason as Error).message); setRecording(current => current ? { ...current } : null); }
      });
    }, 2000);
    return () => { active = false; window.clearTimeout(timer); };
  }, [pending, recording]);

  async function start() {
    setBusy(true); setError('');
    try {
      const lines = captions.split('\n').map(line => line.trim()).filter(Boolean);
      const result = await walkthrough({
        url: url.trim(), title: lines[0] ?? '',
        steps: lines.slice(1).map(caption => ({ action: 'scroll', y: 520, caption })), hold_s: 3,
      });
      setRecording(result);
    } catch (reason) { setError((reason as Error).message); }
    finally { setBusy(false); }
  }

  return <div data-testid="turn-walkthrough">
    <Button icon={Video} size="sm" label={t('Video tour')} aria-expanded={open} onClick={() => setOpen(!open)} />
    {open && <div className="fs-studio__edit">
      <p>{t('Prospero opens the page, scrolls through it and records it with captions. It starts signed out.')}</p>
      <label htmlFor={`${id}-url`}>{t('Address of the app or page')}</label>
      <input id={`${id}-url`} type="url" className="fs-field" placeholder="http://127.0.0.1:…" value={url} disabled={busy || pending} onChange={event => setUrl(event.target.value)} />
      <label htmlFor={`${id}-captions`}>{t('Captions, one per view')}</label>
      <textarea id={`${id}-captions`} className="fs-field" style={{ height: 'auto', paddingBlock: 'var(--fs-space-2)' }} rows={3} value={captions} disabled={busy || pending} onChange={event => setCaptions(event.target.value)} />
      <div className="fs-studio__ask-actions">
        <Button label={recording?.state === 'done' ? t('Record another') : t('Record the tour')} loading={busy || pending} disabled={!url.trim()} onClick={() => void start()} />
      </div>
      <p role="status">{pending ? `${t('Recording in Prospero')}${recording?.progress ? ` · ${Math.round(recording.progress * 100)} %` : ''}` : recording?.state === 'failed' ? t('Could not record: {why}', { why: recording.message ?? t('check the address and try again.') }) : recording?.state === 'cancelled' ? t('Recording cancelled') : ''}</p>
      {error && <p role="alert" className="fs-notice" data-tone="danger">{error}</p>}
      {recording?.video_url && <>
        <video controls preload="metadata" src={recording.video_url} style={{ width: '100%', maxWidth: 800 }} aria-label={t('Video tour')} />
        <p><a className="fs-link" href={recording.video_url} download="recorrido.mp4">{t('Download the video')}</a></p>
      </>}
    </div>}
  </div>;
}
