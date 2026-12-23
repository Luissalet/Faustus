import { ArrowLeft, Pencil, Play, Plus, ScanSearch, Square, Undo2 } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router';
import { Button } from '../../components/Button';
import { t, useLang, type Lang } from '../../i18n';
import { ErrandForm } from './ErrandForm';
import {
  fileUrl, getOverview, getSession, getSignals, post, stateLabel, stepWords, type AppRow, type Errand, type Overview, type Session, type Signals,
} from './data';
import './testUsers.css';

const LEVELS = { 1: 'Serious', 2: 'Medium#severity', 3: 'Slight' } as const;

const when = (seconds: number, lang: Lang) =>
  new Intl.DateTimeFormat(lang === 'es' ? 'es-ES' : 'en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }).format(new Date(seconds * 1000));
const problem = (error: unknown) => (error instanceof Error ? error.message : t('That could not be done.'));

function counts(session: Session): string {
  const m = session.measures;
  if (!m) return '';
  return [t('{n} steps', { n: m.steps }), m.extra ? t('{n} more than needed', { n: m.extra }) : '', m.dead ? t('{n} without effect', { n: m.dead }) : '',
    m.back ? t('{n} times back', { n: m.back }) : ''].filter(Boolean).join(', ');
}

function Visit({ id, lang, onBack }: { id: string; lang: Lang; onBack: () => void }) {
  const [session, setSession] = useState<Session | null>(null);
  const [error, setError] = useState('');
  const [at, setAt] = useState(0);
  const live = !session || !['done', 'failed', 'stopped'].includes(session.state);

  useEffect(() => {
    const abort = new AbortController();
    let timer = 0;
    const load = async () => {
      try {
        const next = await getSession(id, abort.signal);
        setSession(next); setError('');
        if (!['done', 'failed', 'stopped'].includes(next.state)) timer = window.setTimeout(() => void load(), 2000);
      } catch (err) { if (!abort.signal.aborted) setError(problem(err)); }
    };
    void load();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [id]);

  const steps = session?.diary?.steps ?? [];
  const snag = session?.snag ?? null;
  const shown = steps.find(step => step.n === at) ?? steps.find(step => step.n === snag?.focus) ?? steps[steps.length - 1];
  return <section className="tu-visit" data-testid="test-users-visit">
    <header className="tu-head">
      <Button icon={ArrowLeft} size="sm" variant="ghost" label={t('Back to the app')} onClick={onBack} />
      {session && live && <Button icon={Square} size="sm" label={t('Stop')} onClick={() => void post(`/sessions/${id}/stop`).catch(err => setError(problem(err)))} />}
    </header>
    {error && <p className="tu-notice" role="alert">{error}</p>}
    {!session && !error && <p role="status">{t('Loading…')}</p>}
    {session && <>
      <h2>{session.text}</h2>
      <p className="tu-quiet">{session.app_name ?? session.app}, {when(session.created, lang)}, {session.by === 'words' ? t('without a model') : session.by}</p>
      <p role="status"><strong>{stateLabel(session)}</strong>{counts(session) && <span className="tu-quiet">{counts(session)}</span>}</p>
      {session.error && <p className="tu-notice">{session.error}</p>}
      {session.film && <video className="tu-film" controls preload="metadata" poster={fileUrl(id, session.film.poster)} src={fileUrl(id, session.film.video)} aria-label={t('Video of the visit')} />}
      {snag && <p className="tu-snag"><strong>{t('The snag')}</strong>{snag.text[lang]}</p>}
      {steps.length > 0 && <div className="tu-diary">
        <ol aria-label={t('Steps of the visit')}>{steps.map(step => <li key={step.n}>
          <button type="button" aria-pressed={step === shown} data-snag={snag && step.n >= snag.first && step.n <= snag.last ? '' : undefined} onClick={() => setAt(step.n)}>
            <span className="tu-n">{step.n}</span>
            <span>{stepWords(step)}{!step.effect && !['done', 'give_up', 'wait'].includes(step.action) && <em>{t('Nothing happens')}</em>}</span>
          </button></li>)}</ol>
        {shown && <figure>
          <img src={fileUrl(id, shown.shot)} alt={t('What they saw at step {n}', { n: shown.n })} />
          <figcaption>
            {shown.saw && <span>{t('Sees: {text}', { text: shown.saw })}</span>}
            {shown.expects && <span>{t('Expects: {text}', { text: shown.expects })}</span>}
            {!!shown.unclear?.length && <span>{t('Does not understand: {text}', { text: shown.unclear.join(', ') })}</span>}
          </figcaption>
        </figure>}
      </div>}
    </>}
  </section>;
}

function Walk({ app, stamp, lang }: { app: string; stamp: number; lang: Lang }) {
  const [report, setReport] = useState<Signals | null>(null);
  const [level, setLevel] = useState<0 | 1 | 2 | 3>(0);
  const [error, setError] = useState('');
  useEffect(() => {
    const abort = new AbortController();
    getSignals(app, abort.signal).then(setReport).catch(err => { if (!abort.signal.aborted) setError(problem(err)); });
    return () => abort.abort();
  }, [app, stamp]);
  if (error) return <p className="tu-notice" role="alert">{error}</p>;
  if (!report) return <p role="status">{t('Loading…')}</p>;
  const rows = report.findings.filter(row => !level || row.severity === level);
  return <>
    <div className="tu-filter" role="group" aria-label={t('Severity')}>
      {([0, 1, 2, 3] as const).map(value => <button key={value} type="button" aria-pressed={level === value} onClick={() => setLevel(value)}>
        {value ? t(LEVELS[value]) : t('All#f')} <small>{value ? report.findings.filter(row => row.severity === value).length : report.findings.length}</small></button>)}
    </div>
    {report.error && <p className="tu-notice">{t('The walk was cut short: {error}', { error: report.error })}</p>}
    {rows.length === 0 && <p>{t('Nothing found in the {n} sections walked.', { n: report.sections.length })}</p>}
    <ul className="tu-findings">{rows.map((row, index) => <li key={index} data-level={row.severity}>
      <strong>{lang === 'es' ? row.title : row.title_en}</strong>{row.new && <span className="tu-new">{t('new#finding')}</span>}
      <p>{lang === 'es' ? row.what : row.what_en ?? row.what}</p>
      <p className="tu-quiet">{t('To see it, at {width} px: {how}', { width: row.width, how: lang === 'es' ? row.how : row.how_en ?? row.how })}</p>
    </li>)}</ul>
  </>;
}

export function TestUsersScreen() {
  const lang = useLang();
  const [params, setParams] = useSearchParams();
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState('');
  const [undo, setUndo] = useState<{ app: string; id: string; before: Partial<Errand> | null } | null>(null);
  const [editing, setEditing] = useState<{ errand?: Errand } | null>(null);
  const [device, setDevice] = useState('desktop');
  const [persona, setPersona] = useState('calm');
  const [by, setBy] = useState('model');
  const alive = useRef(true);

  const refresh = useCallback(async () => {
    try { const next = await getOverview(); if (alive.current) setData(next); } catch (err) { if (alive.current) setError(problem(err)); }
  }, []);
  useEffect(() => { alive.current = true; void refresh(); return () => { alive.current = false; }; }, [refresh]);
  const working = data?.live.length ?? 0;
  useEffect(() => {
    if (!working) return;
    const timer = window.setInterval(() => void refresh(), 2500);
    return () => window.clearInterval(timer);
  }, [working, refresh]);

  const visit = params.get('visit');
  const chosen = useMemo(() => data?.apps.find(row => row.app === params.get('app')) ?? data?.apps.find(row => row.errands.some(errand => errand.last)) ?? data?.apps[0], [data, params]);
  const go = (next: Record<string, string>) => { setEditing(null); setError(''); setParams(next); };
  const act = async (work: () => Promise<unknown>) => { setError(''); try { await work(); await refresh(); } catch (err) { setError(problem(err)); } };
  const send = (errand: Errand) => act(async () => {
    const started = await post<Session>('/sessions', { app: chosen?.app, errand: errand.id, device, persona, by, lang });
    go({ app: chosen?.app ?? '', visit: started.id });
  });
  const save = async (app: string, errand: Record<string, unknown>) => {
    const answer = await post<{ undo: { app: string; id: string; before: Partial<Errand> | null } }>(`/errands/${app}`, errand);
    setUndo(answer.undo); setEditing(null); await refresh();
  };
  const walk = data?.recent.find(row => row.kind === 'signals' && row.app === chosen?.app && row.state !== 'stopped');
  const cut = walk?.state === 'failed' && walk.created > (chosen?.signals?.at ?? 0) ? walk : undefined;
  const walking = data?.live.find(row => row.kind === 'signals' && row.app === chosen?.app);

  return <section className="tu" data-testid="test-users" data-detail={params.has('app') || visit ? 'open' : 'closed'}>
    <aside aria-label={t('Apps')}>
      <h1>{t('Test users')}</h1>
      {!data && !error && <p role="status">{t('Loading…')}</p>}
      {data?.apps.map((row: AppRow) => <button key={row.app} type="button" aria-pressed={row.app === chosen?.app} onClick={() => go({ app: row.app })}>
        <span>{row.name}</span>
        <small>{data.live.some(item => item.app === row.app) ? t('working#test_users') : row.signals ? t('{n} serious', { n: row.signals.counts['1'] }) : ''}</small>
      </button>)}
    </aside>
    <div className="tu-main">
      {error && <p className="tu-notice" role="alert">{error}</p>}
      {undo && <p className="tu-notice" role="status">{t('Errand saved.')}
        <Button icon={Undo2} size="sm" label={t('Undo')} onClick={() => void act(async () => {
          if (undo.before) await post(`/errands/${undo.app}`, undo.before); else await post(`/errands/${undo.app}/${undo.id}/reset`);
          setUndo(null);
        })} /></p>}
      {visit ? <Visit key={visit} id={visit} lang={lang} onBack={() => { go({ app: chosen?.app ?? '' }); void refresh(); }} /> : chosen && <>
        <header className="tu-head">
          <span className="tu-back"><Button icon={ArrowLeft} size="sm" variant="ghost" label={t('Apps')} onClick={() => go({})} /></span>
          <h2>{chosen.name}</h2>
          <Button icon={Plus} size="sm" label={t('New errand')} onClick={() => setEditing({})} />
        </header>
        {editing && <ErrandForm key={editing.errand?.id ?? 'new'} errand={editing.errand} onCancel={() => setEditing(null)} onSave={errand => save(chosen.app, errand)}
          onReset={editing.errand && editing.errand.origin !== 'shipped' ? () => void act(async () => { await post(`/errands/${chosen.app}/${editing.errand?.id}/reset`); setEditing(null); }) : undefined} />}
        <div className="tu-send">
          <label>{t('On#device')}<select value={device} onChange={event => setDevice(event.target.value)}><option value="desktop">{t('Computer#device')}</option><option value="phone">{t('Phone#device')}</option></select></label>
          <label>{t('Pace')}<select value={persona} onChange={event => setPersona(event.target.value)}><option value="calm">{t('Unhurried')}</option><option value="hurry">{t('In a hurry')}</option></select></label>
          <label>{t('Decides')}<select value={by} onChange={event => setBy(event.target.value)}><option value="model">{t('The model')}</option><option value="words">{t('By the labels, without a model')}</option></select></label>
        </div>
        {chosen.errands.length === 0 && <p>{t('This app has no errands yet.')}</p>}
        <ul className="tu-errands">{chosen.errands.map(errand => <li key={errand.id} data-off={errand.off || undefined}>
          <div><p>{errand[lang]}</p>
            {errand.last && <button type="button" className="tu-link" onClick={() => go({ app: chosen.app, visit: errand.last?.id ?? '' })}>
              {stateLabel(errand.last)}{counts(errand.last) && <span className="tu-quiet">{counts(errand.last)}</span>}</button>}
            {errand.off && <span className="tu-quiet">{t('Put aside')}</span>}</div>
          <Button icon={Pencil} size="sm" variant="ghost" label={t('Edit')} onClick={() => setEditing({ errand })} />
          <Button icon={Play} size="sm" label={t('Send somebody')} disabled={errand.off} onClick={() => void send(errand)} />
        </li>)}</ul>
        <header className="tu-head tu-walk"><h2>{t('What can be measured')}</h2>
          {chosen.signals && <span className="tu-quiet">{when(chosen.signals.at, lang)}</span>}
          {walking ? <><span role="status" className="tu-quiet">{stateLabel(walking)}{walking.section && `, ${walking.section}`}</span>
            <Button icon={Square} size="sm" label={t('Stop')} onClick={() => void act(() => post(`/sessions/${walking.id}/stop`))} /></>
            : <Button icon={ScanSearch} size="sm" label={t('Walk the app')} onClick={() => void act(() => post('/sessions', { app: chosen.app, kind: 'signals', lang }))} />}
        </header>
        {cut && !walking && <p className="tu-notice" role="alert">{[stateLabel(cut), cut.error].filter(Boolean).join('. ')}</p>}
        {chosen.signals ? <Walk key={chosen.app} app={chosen.app} stamp={chosen.signals.at} lang={lang} /> : <p>{t('Not walked yet.')}</p>}
      </>}
    </div>
  </section>;
}
