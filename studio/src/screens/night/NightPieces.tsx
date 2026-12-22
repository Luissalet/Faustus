import { Check, X } from 'lucide-react';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router';
import { Button, Dialog } from '../../components';
import {
  decideNight,
  decideSuggestion,
  markTonight,
  NIGHT_CHANGED_EVENT,
  nightDeliveries,
  nightPiece,
  type Both,
  type NightDecision,
  type NightDeliveries,
  type NightPiece,
} from '../../adapters/nightTurn';
import { getLang, t } from '../../i18n';
import './night.css';

const said = (text?: Partial<Both> | null) => (text ? (getLang() === 'es' ? text.es : text.en) || text.es || '' : '');

function openResult(result: NightPiece['result'], navigate: (to: string) => void) {
  if (result?.url) navigate(result.url);
  else if (result?.uri) void fetch('/api/family/open', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ uri: result.uri }) });
}

/** One piece whole: how it looks, each change with its before and after, and the decision. */
function PieceDialog({ id, onClose, onDecide }: { id: string; onClose: () => void; onDecide: (d: NightDecision, extra?: { reason?: string; changes?: number[] }) => Promise<void> }) {
  const [piece, setPiece] = useState<NightPiece | null>(null);
  const [out, setOut] = useState<Set<number>>(new Set());
  const [reason, setReason] = useState('');
  const [discarding, setDiscarding] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState<NightDecision | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    nightPiece(id, controller.signal)
      .then(setPiece)
      .catch((e: Error) => { if (!controller.signal.aborted) setError(e.message); });
    return () => controller.abort();
  }, [id]);

  const decide = async (what: NightDecision, extra?: { reason?: string; changes?: number[] }) => {
    setBusy(what);
    setError('');
    try {
      await onDecide(what, extra);
      onClose();
    } catch (e) {
      setError((e as Error).message);
      setBusy(null);
    }
  };

  const toggle = (n: number) => setOut((was) => {
    const next = new Set(was);
    if (!next.delete(n)) next.add(n);
    return next;
  });
  // A new text is kept whole; only a list of changes to something that exists can be split.
  const splits = !!piece && piece.changes.length > 1 && piece.changes.some((c) => c.kind !== 'added' || c.why);
  const kept = piece ? piece.changes.filter((c) => !out.has(c.n)).map((c) => c.n) : [];

  return (
    <Dialog
      open
      onOpenChange={(open) => { if (!open) onClose(); }}
      title={piece?.title ?? t('Loading…')}
      description={piece?.summary}
      className="fs-night__dialog"
      testId="night-piece"
      footer={piece?.state === 'ready' ? (discarding ? (
        <form className="fs-night__why" onSubmit={(e: FormEvent) => { e.preventDefault(); void decide('discard', { reason: reason.trim() }); }}>
          <input className="fs-field" autoFocus value={reason} onChange={(e) => setReason(e.target.value)} placeholder={t('Why, if you want to say')} aria-label={t('Why, if you want to say')} />
          <Button variant="ghost" label={t('Cancel')} onClick={() => setDiscarding(false)} />
          <Button type="submit" variant="danger" label={t('Discard')} loading={busy === 'discard'} testId="night-discard-confirm" />
        </form>
      ) : (
        <>
          <Button variant="ghost" label={t('Discard')} onClick={() => setDiscarding(true)} testId="night-discard" />
          <Button label={t('Carry on in a chat')} loading={busy === 'continue'} onClick={() => void decide('continue')} testId="night-continue" />
          <Button
            variant="primary"
            icon={Check}
            label={splits && out.size ? t('Keep {n} of {total}', { n: kept.length, total: piece.changes.length }) : t('Keep#night')}
            disabled={piece.changes.length > 0 && !kept.length}
            loading={busy === 'keep'}
            onClick={() => void decide('keep', splits && out.size ? { changes: kept } : {})}
            testId="night-keep"
          />
        </>
      )) : undefined}
    >
      {error && <p className="fs-notice" data-tone="warning" role="alert">{error}</p>}
      {piece && (
        <div className="fs-night__body">
          {piece.preview.url && <iframe className="fs-night__page" title={piece.title} src={piece.preview.url} sandbox="allow-scripts" />}
          <div className="fs-night__side">
            <p className="fs-night__reason">{said(piece.why)}</p>
            {piece.kind === 'conversion' && piece.thing.uri && (
              <Button label={t('Open in {app}', { app: piece.thing.app_name })} onClick={() => openResult({ uri: piece.thing.uri ?? undefined }, () => {})} testId="night-open" />
            )}
            <ul className="fs-night__changes">
              {piece.changes.map((c) => (
                <li key={c.n} data-out={out.has(c.n) || undefined}>
                  <label className="fs-night__change">
                    {splits && piece.state === 'ready' && <input type="checkbox" checked={!out.has(c.n)} onChange={() => toggle(c.n)} />}
                    <strong>{c.where || piece.title}</strong>
                    <small>{t('{n} words', { n: c.words })}</small>
                  </label>
                  {c.before && <del>{c.before}</del>}
                  {splits && c.after && <p>{c.after}</p>}
                </li>
              ))}
            </ul>
            <ul className="fs-night__checks">
              {piece.checks.map((c) => <li key={c.name} data-ok={String(c.ok)}>{said(c)}</li>)}
            </ul>
          </div>
        </div>
      )}
    </Dialog>
  );
}

function Question({ row }: { row: NightDeliveries['questions'][number] }) {
  const [answer, setAnswer] = useState('');
  const [error, setError] = useState('');
  const send = async (e: FormEvent) => {
    e.preventDefault();
    try {
      await markTonight({ answer_to: row.id, instruction: answer.trim() });
    } catch (err) {
      setError((err as Error).message);
    }
  };
  return (
    <form className="fs-night__row" onSubmit={(e) => void send(e)} data-testid="night-question">
      <span className="fs-night__text"><strong>{row.title}</strong><small>{error || row.question}</small></span>
      <input className="fs-field" value={answer} onChange={(e) => setAnswer(e.target.value)} aria-label={row.question} placeholder={t('Answer')} />
      <Button size="sm" type="submit" label={t('Finish it')} disabled={!answer.trim()} />
    </form>
  );
}

/** What the night left finished, on the start screen. Nothing at all when there is nothing to decide. */
export function NightPieces() {
  const navigate = useNavigate();
  const [data, setData] = useState<NightDeliveries | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [error, setError] = useState('');

  const load = useCallback((signal?: AbortSignal) => {
    nightDeliveries(signal).then(setData).catch(() => { /* the start screen goes on without this block */ });
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    const again = () => load(controller.signal);
    again();
    window.addEventListener(NIGHT_CHANGED_EVENT, again);
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') again(); }, 60000);
    return () => { controller.abort(); window.removeEventListener(NIGHT_CHANGED_EVENT, again); window.clearInterval(timer); };
  }, [load]);

  const decide = async (piece: NightPiece, what: NightDecision, extra?: { reason?: string; changes?: number[] }) => {
    const done = await decideNight(piece.id, what, extra);
    if (what === 'continue') openResult(done.result, navigate);
  };
  const quick = async (work: () => Promise<unknown>) => {
    setError('');
    try { await work(); } catch (e) { setError((e as Error).message); }
  };

  if (!data) return null;
  const offer = data.suggestion?.state === 'open' ? data.suggestion : null;
  const shown = (data.pieces ?? []).filter((p) => p.state === 'ready' || !p.older);
  if (!shown.length && !(data.questions ?? []).length && !offer) return null;
  const chosen = shown.find((p) => p.id === open);

  return (
    <section className="fs-night" aria-label={t('Finished overnight')} data-testid="night-pieces">
      {(shown.length > 0 || (data.questions ?? []).length > 0) && <h2>{t('Finished overnight')}</h2>}
      {error && <p className="fs-notice" data-tone="warning" role="alert">{error}</p>}
      {shown.map((p) => (
        <div className="fs-night__row" key={p.id} data-state={p.state} data-testid="night-row">
          <button type="button" className="fs-night__open" onClick={() => setOpen(p.id)}>
            {p.preview.image && <img src={p.preview.image} alt="" loading="lazy" onError={(e) => { e.currentTarget.hidden = true; }} />}
            <span className="fs-night__text"><strong>{p.title}</strong><small>{said(p.changes_text) || p.summary}</small></span>
          </button>
          {p.state === 'ready' ? (
            <>
              <Button size="sm" label={t('Keep#night')} onClick={() => void quick(() => decide(p, 'keep'))} />
              <Button size="sm" variant="ghost" label={t('Discard')} onClick={() => void quick(() => decide(p, 'discard'))} />
            </>
          ) : (
            <>
              <small className="fs-night__done">{p.state === 'kept' ? t('Kept') : p.state === 'discarded' ? t('Discarded') : t('In a chat')}</small>
              {(p.result?.url || p.result?.uri) && p.state !== 'discarded' && <Button size="sm" variant="ghost" label={t('Open')} onClick={() => openResult(p.result, navigate)} />}
              {p.actions.includes('undo') && <Button size="sm" variant="ghost" label={t('Undo')} onClick={() => void quick(() => decide(p, 'undo'))} />}
            </>
          )}
        </div>
      ))}
      {(data.questions ?? []).map((q) => <Question key={q.id} row={q} />)}
      {offer && (
        <div className="fs-night__row" data-testid="night-suggestion">
          <span className="fs-night__text">{said(offer.text)}</span>
          <Button size="sm" label={said(offer.action)} onClick={() => void quick(() => decideSuggestion(offer.id, 'order'))} />
          <Button size="sm" variant="ghost" icon={X} label={t('No')} onClick={() => void quick(() => decideSuggestion(offer.id, 'dismiss'))} />
        </div>
      )}
      {chosen && <PieceDialog key={chosen.id} id={chosen.id} onClose={() => setOpen(null)} onDecide={(what, extra) => decide(chosen, what, extra)} />}
    </section>
  );
}
