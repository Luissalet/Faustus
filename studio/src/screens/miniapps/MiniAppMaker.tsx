import { Upload } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router';
import * as api from '../../adapters/miniapps';
import { refreshPanels } from '../../adapters/panels';
import { Button } from '../../components';
import { t } from '../../i18n';
import { MiniAppGlyph } from './MiniAppCard';
import './miniapps.css';

/** One sentence and the app is made; and the ones that come made, which start with a press. */
export default function MiniAppMaker() {
  const navigate = useNavigate();
  const [text, setText] = useState('');
  const [job, setJob] = useState<api.MiniAppJob | null>(null);
  const [error, setError] = useState('');
  const [examples, setExamples] = useState<api.MiniAppExample[]>([]);
  const [first, setFirst] = useState(false);          // with none of their own yet, the ready-made ones are what there is to see
  const alive = useRef(true);
  const go = async (app: api.MiniApp) => { await refreshPanels(); navigate(`/panels/${app.id}`); };

  async function follow(started: api.MiniAppJob) {
    let now = started;
    setJob(now);
    while (now.state === 'running' && alive.current) {
      await new Promise((r) => setTimeout(r, 1200));
      try { now = await api.miniAppJob(now.id); } catch (e) {
        if ((e as { status?: number }).status === 404) { setJob(null); setError(t('Faustus restarted halfway. Ask for it again.')); return; }
      }
      if (alive.current) setJob(now);
    }
    if (!alive.current) return;
    setJob(null);
    if (now.state === 'done' && now.result) { setText(''); await go(now.result); } else if (now.state === 'failed') setError(now.error || t('It did not work'));
  }
  useEffect(() => {
    alive.current = true;
    api.listExamples().then((rows) => { if (alive.current) setExamples(rows); }, () => undefined);
    api.listMiniApps().then((r) => { if (alive.current) setFirst(!r.apps.some((a) => a.state !== 'draft')); const going = r.running.find((j) => j.kind === 'make'); if (going && alive.current) void follow(going); }, () => undefined);
    return () => { alive.current = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const make = async () => {
    if (!text.trim() || job) return;
    setError('');
    try { await follow(await api.makeMiniApp(text.trim())); } catch (e) { setError((e as Error).message); }
  };
  const bring = async (file: File | undefined) => {
    if (!file) return;
    setError('');
    try { await go(await api.bringMiniApp(await file.text())); } catch (e) { setError((e as Error).message); }
  };
  return (
    <section className="fs-miniapps" data-testid="miniapp-maker" aria-label={t('Mini apps')}>
      <h2 className="fs-pnl__bar-title">{t('Mini apps')}</h2>
      <form className="fs-miniapps__ask" onSubmit={(e) => { e.preventDefault(); void make(); }}>
        <input className="fs-field" value={text} onChange={(e) => setText(e.target.value)} disabled={Boolean(job)} data-testid="miniapp-request"
          aria-label={t('What app do you need?')} placeholder={t('A laundry counter, a wheel with my recipes, the score of a game')} />
        {job ? <Button variant="secondary" label={t('Stop')} onClick={() => { void api.stopMiniAppJob(job.id); alive.current = false; setJob(null); setTimeout(() => { alive.current = true; }, 1500); }} />
          : <Button variant="primary" label={t('Make it')} testId="miniapp-make" disabled={!text.trim()} onClick={() => { void make(); }} />}
        <label className="fs-miniapps__bring" title={t('Bring one from a file')}>
          <Upload size={15} aria-hidden="true" /><span className="fs-sr-only">{t('Bring one from a file')}</span>
          <input type="file" accept=".html,text/html" hidden onChange={(e) => { void bring(e.target.files?.[0]); e.target.value = ''; }} />
        </label>
      </form>
      {job && <p className="fs-miniapps__now" role="status">{job.text}{job.step !== 'wait' && <small>{job.seconds} s</small>}</p>}
      {error && <p className="fs-pnl__why" data-tone="bad" role="alert">{error}</p>}
      {examples.length > 0 && (
        <details className="fs-miniapps__ready" open={first}><summary>{t('Ready-made')}<small>{examples.length}</small></summary><ul className="fs-miniapps__made" aria-label={t('Ready-made')}>
          {examples.map((x) => (
            <li key={x.id}>
              <button type="button" title={x.request} data-testid={`miniapp-example-${x.id}`} onClick={() => { api.useExample(x.id).then(go, (e) => setError((e as Error).message)); }}>
                <MiniAppGlyph name={x.icon} /><b>{x.name}</b><span>{x.about}</span>
              </button>
            </li>
          ))}
        </ul></details>
      )}
    </section>
  );
}
