import { ArrowLeft, ChevronDown, ChevronUp, MoreHorizontal, SquarePen, Undo2 } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button, IconButton, Menu, Skeleton } from '../../components';
import { FamilyLink } from '../../components/FamilyLink';
import { decideProposal, getProposal, listProposals, undoProposal, type Proposal, type ProposalChange } from '../../adapters/proposals';
import { relativeTime } from '../../adapters/home';
import { t, tn } from '../../i18n';
import { usePlatform } from '../../shell/platform';
import { appName, appTone } from '../studio/steps';
import { Paper, type PaperChange } from './Paper';
import { useChangeKeys } from './useChangeKeys';
import './beside.css';

/** The proposals waiting, asked for now and then: more often while there are some. */
export function useProposals(watching: boolean): { list: Proposal[]; reload: () => void } {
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
    const timer = window.setInterval(load, watching ? 8000 : some ? 25_000 : 90_000);
    document.addEventListener('visibilitychange', load);
    return () => { live = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', load); };
  }, [watching, some, turn]);
  return { list, reload: useCallback(() => setTurn((n) => n + 1), []) };
}

/** A value as it reads: text as it is, a number or a date in one line, a whole element by its fields. */
function said(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (Array.isArray(value)) return value.map(said).filter(Boolean).join('\n');
  const entries = Object.entries(value as Record<string, unknown>).filter(([key, v]) => key !== 'id' && !key.startsWith('$') && v !== null && v !== '' && v !== undefined);
  if ('$blob' in (value as object)) return String((value as { name?: unknown }).name ?? t('File'));
  return entries.map(([, v]) => said(v)).filter(Boolean).join('\n');
}

const WHY_STALE: Record<string, string> = {
  changed: 'It was edited since.', gone: 'What it changed is no longer there.', ambiguous: 'There are several places like it.',
  already: 'It already reads like that.', dependency: 'It depends on another change.',
};

/**
 * One page out of loose changes: each place under its name, with as much of
 * the text around it as the proposal carries.
 */
export function pageOf(changes: ProposalChange[]): { text: string; marks: PaperChange[] } {
  let text = '';
  const marks: PaperChange[] = [];
  let heading = '';
  for (const c of changes) {
    if (c.label !== heading) {
      text += `${text ? '\n\n' : ''}### ${c.label}\n\n`;
      heading = c.label;
    } else text += '\n\n';
    const before = c.anchor ? c.anchor.quote : said(c.before);
    text += c.anchor?.prefix ?? '';
    const start = text.length;
    text += before;
    marks.push({ id: c.id, start, end: text.length, after: said(c.after), reason: c.reason, note: c.status === 'stale' ? t(WHY_STALE[c.staleReason ?? ''] ?? 'It no longer fits.') : undefined });
    text += c.anchor?.suffix ?? '';
  }
  return { text, marks };
}

/** Changes the family's apps propose, on the same page and with the same keys as any other. */
export function ProposalPane({ list, reload, sessionId, onNotice }: {
  list: Proposal[]; reload: () => void; sessionId?: string | null; onNotice: (text: string, tone?: 'info' | 'warning' | 'danger') => void;
}) {
  const [open, setOpen] = useState<{ app: string; id: string } | null>(null);
  const [whole, setWhole] = useState<Proposal | null>(null);
  const [marked, setMarked] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [decided, setDecided] = useState(0);
  const mobile = usePlatform() === 'mobile';
  // Only one, or one born in this conversation: straight to it.
  const own = list.find((p) => sessionId && p.session === sessionId) ?? (list.length === 1 ? list[0] : null);
  const opened = open ?? (own ? { app: own.app, id: own.id } : null);
  const key = opened ? `${opened.app}/${opened.id}` : '';

  const load = useCallback(async () => {
    const [app, ...rest] = key.split('/');
    if (!key) { setWhole(null); return; }
    try { setWhole(await getProposal(app, rest.join('/'))); } catch (e) { onNotice((e as Error).message, 'danger'); setOpen(null); }
  }, [key, onNotice]);
  useEffect(() => { setWhole(null); setMarked(null); setDecided(0); void load(); }, [load]);

  const waiting = useMemo(() => (whole?.changes ?? []).filter((c) => c.status === 'pending' || c.status === 'stale'), [whole]);
  const { text, marks } = useMemo(() => pageOf(waiting), [waiting]);
  const active = marks.find((c) => c.id === marked)?.id ?? marks[0]?.id ?? null;
  const index = marks.findIndex((c) => c.id === active);

  const decide = async (choice: Parameters<typeof decideProposal>[2]) => {
    if (!whole || busy) return;
    setBusy(true);
    try {
      const result = await decideProposal(whole.app, whole.id, choice);
      if (result.stale + result.failed > 0) onNotice(tn(result.stale + result.failed, '{n} change no longer fits and was left as it was.', '{n} changes no longer fit and were left as they were.'), 'warning');
      setDecided((n) => n + 1);
      setMarked((marks[index + 1] ?? marks[index - 1])?.id ?? null);
      await load();
      reload();
    } catch (e) { onNotice((e as Error).message, 'danger'); } finally { setBusy(false); }
  };
  const back = async () => {
    if (!whole || busy || !decided) return;
    setBusy(true);
    try { await undoProposal(whole.app, whole.id); setDecided((n) => n - 1); await load(); reload(); }
    catch (e) { onNotice((e as Error).message, 'danger'); } finally { setBusy(false); }
  };
  const keys = useRef({ move: (_: 1 | -1) => undefined as void, keep: () => undefined as void, discard: () => undefined as void, undo: () => undefined as void });
  keys.current = {
    move: (delta) => { if (marks.length) setMarked(marks[(index + delta + marks.length) % marks.length].id); },
    keep: () => { if (active) void decide({ keep: [active] }); },
    discard: () => { if (active) void decide({ discard: [active] }); },
    undo: () => void back(),
  };
  const walk = useMemo(() => ({
    move: (delta: 1 | -1) => keys.current.move(delta), keep: () => keys.current.keep(), discard: () => keys.current.discard(), undo: () => keys.current.undo(),
  }), []);
  useChangeKeys(Boolean(whole && (marks.length || decided)), walk);

  if (!opened) {
    return (
      <div className="fs-beside" data-testid="proposals-pane">
        <div className="fs-beside__scroll">
          {list.length === 0
            ? <p className="fs-studio__hint fs-panel__body">{t('Nothing waits for a decision.')}</p>
            : <ul className="fs-beside__waiting">{list.map((p) => (
              <li key={`${p.app}/${p.id}`}>
                <button type="button" onClick={() => setOpen({ app: p.app, id: p.id })}>
                  <i className="fs-canal" style={{ background: appTone(p.app) }} aria-hidden="true" />
                  <span><strong>{p.title}</strong><small>{[appName(p.appName), p.summary || p.request].filter(Boolean).join(', ')}</small></span>
                  <span className="fs-beside__state">{tn(p.pending, '{n} change', '{n} changes')}{p.updatedAt ? ` · ${relativeTime(p.updatedAt)}` : ''}</span>
                </button>
              </li>
            ))}</ul>}
        </div>
      </div>
    );
  }
  return (
    <div className="fs-beside" data-testid="proposal-pane">
      <div className="fs-beside__head">
        {list.length > 1 ? <IconButton icon={ArrowLeft} size="sm" label={t('All that waits')} onClick={() => setOpen(null)} /> : <SquarePen size={14} aria-hidden="true" />}
        <strong className="fs-beside__title" title={whole?.request}>{whole?.title ?? list.find((p) => p.id === opened.id)?.title ?? ''}</strong>
        {marks.length > 0 && <span className="fs-beside__count">{tn(marks.length, '{n} change', '{n} changes')}</span>}
        {whole && <span className="fs-beside__state">{appName(whole.appName)}</span>}
        <span className="fs-beside__tools">
          {marks.length > 0 && (
            <>
              <span className="fs-beside__walk">
                <span className="fs-beside__at">{t('{a} of {b}', { a: index + 1, b: marks.length })}</span>
                <IconButton icon={ChevronUp} size="sm" label={t('Previous change')} aria-keyshortcuts="K" onClick={() => keys.current.move(-1)} />
                <IconButton icon={ChevronDown} size="sm" label={t('Next change')} aria-keyshortcuts="J" onClick={() => keys.current.move(1)} />
              </span>
              {!mobile && <Button size="sm" variant="ghost" label={t('Discard all')} disabled={busy} onClick={() => void decide({ discard: 'all' })} />}
              <Button size="sm" label={t('Keep all')} disabled={busy} onClick={() => void decide({ keep: 'all' })} />
            </>
          )}
          {decided > 0 && <IconButton icon={Undo2} size="sm" label={t('Undo the last decision')} aria-keyshortcuts="Z" disabled={busy} onClick={() => void back()} />}
          {whole && <FamilyLink uri={whole.uri} className="fs-link">{t('Open')}</FamilyLink>}
          {mobile && marks.length > 0 && <Menu align="end" trigger={<IconButton icon={MoreHorizontal} size="sm" label={t('More actions')} />} items={[{ label: t('Discard all'), disabled: busy, onSelect: () => void decide({ discard: 'all' }) }]} />}
        </span>
      </div>
      <div className="fs-beside__scroll" tabIndex={-1}>
        {!whole ? <div className="fs-panel__body"><Skeleton label={t('Loading the changes')} count={6} height="18px" /></div>
          : marks.length ? <Paper text={text} changes={marks} current={active} onCurrent={setMarked} busy={busy}
            onKeep={(id) => void decide({ keep: [id] })} onDiscard={(id) => void decide({ discard: [id] })} />
            : <p className="fs-studio__hint fs-panel__body">{t('Everything here is decided.')}</p>}
      </div>
    </div>
  );
}
