import { Mic, MicOff, Undo2 } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router';
import { doTalk, readTalk, said, TalkError, undoTalk, type TalkDone, type TalkPlan, type TalkStep } from '../adapters/familyTalk';
import { startDictation, type Dictation } from '../adapters/speech';
import { Button, Dialog, IconButton } from '../components';
import { FamilyLink } from '../components/FamilyLink';
import { t } from '../i18n';
import { usePlatform } from './platform';
import { DESTINATIONS, TOOLS } from './routes';
import { useShell } from './store';
import './family-talk.css';

const problem = (error: unknown) => (error instanceof TalkError ? (error.away ? t('The Hub does not answer.') : error.message || t('That could not be done.')) : (error as Error).message);

/** Say something to any app of the family: what was understood, a yes for what changes something, and the way back. */
export default function FamilyTalk() {
  const navigate = useNavigate();
  const open = useShell((state) => state.talkOpen);
  const setOpen = useShell((state) => state.setTalkOpen);
  const platform = usePlatform();
  const [text, setText] = useState('');
  const [mic, setMic] = useState<'off' | 'listening' | 'transcribing'>('off');
  const [busy, setBusy] = useState(false);
  const [plan, setPlan] = useState<TalkPlan | null>(null);
  const [without, setWithout] = useState<Set<number>>(new Set());
  const [choose, setChoose] = useState<Record<string, number>>({});
  const [done, setDone] = useState<(TalkDone & { undone?: boolean }) | null>(null);
  const [error, setError] = useState('');
  const turn = useRef<{ away: AbortController; recorder: Dictation | null } | null>(null);

  const hush = useCallback(() => { turn.current?.away.abort(); turn.current?.recorder?.cancel(); turn.current = null; setMic('off'); }, []);
  const read = useCallback(async (words: string) => {
    if (!words.trim()) return;
    setBusy(true); setError(''); setPlan(null); setDone(null); setWithout(new Set()); setChoose({});
    try { setPlan(await readTalk(words.trim(), [...DESTINATIONS, ...TOOLS].map((page) => ({ id: page.path, title: t(page.label) })))); } catch (e) { setError(problem(e)); } finally { setBusy(false); }
  }, []);
  const listen = useCallback(async () => {
    if (turn.current) { turn.current.recorder?.stop(); setMic('transcribing'); return; }
    const mine = { away: new AbortController(), recorder: null as Dictation | null };
    turn.current = mine;
    setMic('listening'); setError('');
    try {
      const recorder = await startDictation(undefined, mine.away.signal, undefined, true);
      mine.recorder = recorder;
      const words = (await recorder.done).trim();
      if (mine.away.signal.aborted) return;
      setText(words);
      if (words) await read(words); else setError(t('I heard nothing'));
    } catch (e) {
      if (!mine.away.signal.aborted) setError((e as Error).message);
    } finally {
      if (turn.current === mine) { turn.current = null; setMic('off'); }
    }
  }, [read]);

  // Opened to talk: it listens at once. Closed, nothing of it stays.
  useEffect(() => {
    if (!open) { hush(); setText(''); setPlan(null); setDone(null); setError(''); return; }
    void listen();
    return hush;
  }, [open, hush, listen]);

  const go = (to: string) => { setOpen(false); void navigate(to); };
  const waits = (plan?.steps ?? []).filter((step) => step.ok && step.waits);
  const wanted = waits.filter((step) => !without.has(step.n));
  const work = async (job: () => Promise<void>) => { setBusy(true); setError(''); try { await job(); } catch (e) { setError(problem(e)); } finally { setBusy(false); } };
  const yes = () => work(async () => {
    if (!plan) return;
    const got = await doTalk(plan.id, wanted.map((step) => step.n), choose);
    const question = got.results?.find((row) => row.ask)?.ask;
    if (question) { go(`/studio?draft=${encodeURIComponent(question)}`); return; }
    setDone(got);
  });

  const line = (step: TalkStep) => {
    const pick = choose[step.n];
    const thing = pick === undefined ? step.with : step.others?.[pick];
    const app = thing?.app_name ?? '';
    const detail = said(step.detail);
    const title = pick === undefined || !step.with?.title ? said(step.title) : said(step.title).replace(step.with.title, thing?.title ?? '');
    const several = waits.length > 1 && step.ok && step.waits;
    return (
      <li key={step.n} data-ok={step.ok} data-testid="talk-step">
        {several && <input type="checkbox" checked={!without.has(step.n)} aria-label={title} disabled={busy || Boolean(done)}
          onChange={(e) => setWithout((was) => { const next = new Set(was); if (e.target.checked) next.delete(step.n); else next.add(step.n); return next; })} />}
        <div>
          <p>{title}</p>
          {(app || detail) && <small>{[app, detail !== app && !detail.startsWith(app + ',') ? detail : detail.slice(app.length).replace(/^, /, '')].filter(Boolean).join(' · ')}</small>}
          {step.ok && !done && (step.others?.length ?? 0) > 0 && (
            <select className="fs-field" aria-label={t('Which one')} value={pick ?? -1} onChange={(e) => setChoose((was) => { const next = { ...was }; const at = Number(e.target.value); if (at < 0) delete next[step.n]; else next[step.n] = at; return next; })}>
              <option value={-1}>{[step.with?.title, step.with?.app_name].filter(Boolean).join(' · ')}</option>
              {step.others?.map((other, i) => <option key={i} value={i}>{[other.title, other.app_name].filter(Boolean).join(' · ')}</option>)}
            </select>
          )}
          {(step.lines?.length ?? 0) > 0 && <ul className="fs-talk__lines">{step.lines?.map((row, i) => (
            <li key={i}>{row.uri ? <FamilyLink uri={row.uri}>{row.title}</FamilyLink>
              : row.titles ? <button type="button" className="fs-link" onClick={() => { const words = said(row.titles); setText(words); void read(words); }}>{said(row.titles)}</button> : <span>{row.title}</span>}
              {said(row.detail) && <small>{said(row.detail)}</small>}</li>))}</ul>}
        </div>
        {step.ok && !step.waits && ['open', 'look'].includes(step.do) && thing?.uri && <FamilyLink uri={thing.uri} className="fs-btn">{t('Open')}</FamilyLink>}
        {step.ok && !step.waits && step.do === 'row' && <Button size="sm" label={t('Go')} onClick={() => go(step.row || '/studio')} />}
        {step.ok && !step.waits && step.do === 'ask' && <Button size="sm" label={t('Ask in the chat')} onClick={() => go(`/studio?draft=${encodeURIComponent(step.text || plan?.text || text)}`)} />}
      </li>
    );
  };

  return (
    <Dialog open={open} onOpenChange={setOpen} title={t('Talk to the apps')} testId="family-talk" className="fs-talk"
      footer={plan && !done && waits.length > 0 ? <>
        <Button label={t('Cancel')} disabled={busy} onClick={() => { setPlan(null); setText(''); }} />
        <Button variant="primary" label={wanted.length > 1 ? t('Do the {n}', { n: wanted.length }) : t('Do it')} loading={busy} disabled={!wanted.length} onClick={() => void yes()} testId="talk-yes" />
      </> : undefined}>
      <form className="fs-talk__say" onSubmit={(e) => { e.preventDefault(); hush(); void read(text); }}>
        <input className="fs-field" value={text} onChange={(e) => setText(e.target.value)} aria-label={t('What you say')} data-testid="talk-text" autoFocus={platform !== 'mobile'}
          placeholder={mic === 'listening' ? t('Listening…') : mic === 'transcribing' ? t('Transcribing…') : t('Say it or write it')} />
        <span className="fs-studio__mic" data-recording={mic === 'listening' || undefined}>
          <IconButton icon={mic === 'listening' ? MicOff : Mic} size="sm" disabled={mic === 'transcribing' || busy} onClick={() => void listen()} testId="talk-mic"
            label={mic === 'transcribing' ? t('Transcribing…') : mic === 'listening' ? t('Stop dictating') : t('Dictate')} />
        </span>
      </form>
      {error && <p className="fs-notice" data-tone="danger" role="alert">{error}</p>}
      {busy && !plan && <p role="status" className="fs-studio__hint">{t('Reading it…')}</p>}
      {plan && <ul className="fs-talk__steps">{plan.steps.map(line)}</ul>}
      {done && <div className="fs-talk__done" role="status" data-testid="talk-done">
        <p>{done.undone ? t('Undone.') : said(done.said) || t('Done')}</p>
        {done.undo && !done.undone && <Button size="sm" icon={Undo2} label={t('Undo')} loading={busy} onClick={() => void work(async () => { if (plan) await undoTalk(plan.id); setDone({ ...done, undone: true }); })} testId="talk-undo" />}
      </div>}
    </Dialog>
  );
}
