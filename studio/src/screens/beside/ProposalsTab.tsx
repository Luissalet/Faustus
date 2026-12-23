import { ArrowLeft, SquarePen, Undo2 } from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Button, Skeleton } from '../../components';
import { FamilyLink } from '../../components/FamilyLink';
import { decideProposal, getProposal, listProposals, undoProposal, type Proposal } from '../../adapters/proposals';
import { relativeTime } from '../../adapters/home';
import { t, tn } from '../../i18n';
import { ChangeCard } from './ChangeCard';
import { ChangeKeys } from './ChangeKeys';

/** The proposals waiting, asked for now and then: more often while there are some. */
export function useProposals(): { list: Proposal[]; reload: () => void } {
  const [list, setList] = useState<Proposal[]>([]);
  const [turn, setTurn] = useState(0);
  const some = list.length > 0;
  useEffect(() => {
    let live = true;
    const load = () => {
      if (document.hidden) return;
      listProposals().then((next) => { if (live) setList(next); }).catch(() => { if (live) setList([]); });
    };
    load();
    const timer = window.setInterval(load, some ? 25_000 : 90_000);
    document.addEventListener('visibilitychange', load);
    return () => { live = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', load); };
  }, [some, turn]);
  return { list, reload: useCallback(() => setTurn((n) => n + 1), []) };
}

/** A value as it reads: text as it is, a number or a date in one line, a whole element by its fields. */
function said(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (Array.isArray(value)) return value.map(said).filter(Boolean).join('\n');
  if ('$blob' in (value as object)) return String((value as { name?: unknown }).name ?? t('File'));
  return Object.entries(value as Record<string, unknown>).filter(([key]) => key !== 'id' && !key.startsWith('$')).map(([, v]) => said(v)).filter(Boolean).join('\n');
}

const WHY_STALE: Record<string, string> = {
  changed: 'It was edited since.', gone: 'What it changed is no longer there.', ambiguous: 'There are several places like it.',
  already: 'It already reads like that.', dependency: 'It depends on another change.',
};

/** Changes the family's apps propose on a chapter, a table or a set of slides: each one kept or discarded from here. */
export function ProposalsTab({ list, reload, sessionId, onNotice }: {
  list: Proposal[]; reload: () => void; sessionId?: string | null; onNotice: (text: string, tone?: 'info' | 'warning' | 'danger') => void;
}) {
  const [open, setOpen] = useState<{ app: string; id: string } | null>(null);
  const [whole, setWhole] = useState<Proposal | null>(null);
  const [marked, setMarked] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [decided, setDecided] = useState(0);
  // One born in this conversation, or the only one: straight to it.
  const own = list.find((p) => sessionId && p.session === sessionId) ?? (list.length === 1 ? list[0] : null);
  const ownKey = own ? `${own.app}/${own.id}` : '';
  useEffect(() => { if (ownKey) setOpen((was) => was ?? { app: ownKey.split('/')[0], id: ownKey.split('/').slice(1).join('/') }); }, [ownKey]);

  const load = useCallback(async () => {
    if (!open) { setWhole(null); return; }
    try { setWhole(await getProposal(open.app, open.id)); } catch (e) { onNotice((e as Error).message, 'danger'); setOpen(null); }
  }, [open, onNotice]);
  useEffect(() => { setWhole(null); setMarked(null); setDecided(0); void load(); }, [load]);

  const waiting = useMemo(() => (whole?.changes ?? []).filter((c) => c.status === 'pending' || c.status === 'stale'), [whole]);
  const index = Math.max(0, waiting.findIndex((c) => c.id === marked));
  const active = waiting[index];
  const work = async (job: () => Promise<void>) => {
    setBusy(true);
    try { await job(); await load(); reload(); } catch (e) { onNotice((e as Error).message, 'danger'); } finally { setBusy(false); }
  };
  const decide = (choice: Parameters<typeof decideProposal>[2]) => void work(async () => {
    if (!whole) return;
    const { stale, failed } = await decideProposal(whole.app, whole.id, choice);
    if (stale + failed > 0) onNotice(tn(stale + failed, '{n} change no longer fits and was left as it was.', '{n} changes no longer fit and were left as they were.'), 'warning');
    setDecided((n) => n + 1);
    setMarked((waiting[index + 1] ?? waiting[index - 1])?.id ?? null);
  });

  if (!open) {
    return (
      <div className="fs-panel__body" data-testid="proposals-list">
        {list.length === 0 ? <p className="fs-studio__hint">{t('Nothing waits for a decision.')}</p> : (
          <ul className="fs-proposals">
            {list.map((p) => (
              <li key={`${p.app}/${p.id}`}>
                <button type="button" className="fs-workbench-item" onClick={() => setOpen({ app: p.app, id: p.id })}>
                  <SquarePen size={16} aria-hidden="true" />
                  <span>{p.title}<small>{[p.appName, tn(p.pending, '{n} change', '{n} changes'), p.updatedAt && relativeTime(p.updatedAt)].filter(Boolean).join(' · ')}</small></span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  }
  const move = (delta: 1 | -1) => setMarked(waiting[(index + delta + waiting.length) % waiting.length].id);
  const back = () => void work(async () => { if (!whole) return; await undoProposal(whole.app, whole.id); setDecided((n) => n - 1); });
  return (
    <div className="fs-panel__body" data-testid="proposal-open">
      <ChangeKeys busy={busy} onMove={active && move} onKeep={active && (() => decide({ keep: [active.id] }))} onDiscard={active && (() => decide({ discard: [active.id] }))} onUndo={decided > 0 ? back : undefined}>
      <p className="fs-panel__page">
        <strong title={whole?.request}>{whole?.title ?? list.find((p) => p.id === open.id)?.title ?? ''}</strong>
        {whole && <span>{whole.appName}</span>}
      </p>
      <div className="fs-panel__row">
        {list.length > 1 && <Button size="sm" icon={ArrowLeft} label={t('All that waits')} onClick={() => setOpen(null)} />}
        {decided > 0 && whole && <Button size="sm" icon={Undo2} label={t('Undo the last decision')} disabled={busy} onClick={back} testId="proposal-undo" />}
        {whole && <FamilyLink uri={whole.uri} className="fs-link">{t('Open in {app}', { app: whole.appName })}</FamilyLink>}
      </div>
      {!whole ? <Skeleton label={t('Loading the changes')} count={6} height="18px" />
        : active ? <ChangeCard testId="proposal-change" index={index} total={waiting.length} busy={busy}
          change={{
            id: active.id, where: active.label, reason: active.reason, note: active.status === 'stale' ? t(WHY_STALE[active.staleReason ?? ''] ?? 'It no longer fits.') : undefined,
            before: active.anchor ? active.anchor.quote : said(active.before), after: said(active.after),
          }}
          onMove={move}
          onKeep={() => decide({ keep: [active.id] })} onDiscard={() => decide({ discard: [active.id] })} onKeepAll={() => decide({ keep: 'all' })} onDiscardAll={() => decide({ discard: 'all' })} />
          : <p className="fs-studio__hint">{t('Everything here is decided.')}</p>}
      </ChangeKeys>
    </div>
  );
}
