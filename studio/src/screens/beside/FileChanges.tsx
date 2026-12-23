import { Undo2 } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { Button } from '../../components';
import { decideReview } from '../../adapters/review';
import { readFileBefore, revertFile, undoFileChange, type WorkspaceFileText } from '../../adapters/workspace';
import { fileChanges, type FileChange } from '../../lib/fileChanges';
import { t } from '../../i18n';
import type { Turn } from '../studio/model';
import { ChangeCard } from './ChangeCard';
import { ChangeKeys } from './ChangeKeys';

type Notice = (text: string, tone?: 'info' | 'warning' | 'danger') => void;

const slashed = (path: string) => `/${path.replace(/\\/g, '/').replace(/^\/+/, '').toLowerCase()}`;
const same = (a: string, b: string) => slashed(a).endsWith(slashed(b)) || slashed(b).endsWith(slashed(a));

/** The last turn that changed this file, with the state of the folder before it. */
export function changedBy(turns: Turn[], path: string): { checkpoint: string; messageId?: string } | null {
  for (let i = turns.length - 1; i >= 0; i--) {
    const { summary } = turns[i];
    if (turns[i].role !== 'assistant' || !summary?.checkpoint || !summary.mutations.some((file) => same(file, path))) continue;
    return { checkpoint: summary.checkpoint, messageId: turns[i].dbId };
  }
  return null;
}

function readKept(key: string): string[] {
  try { return JSON.parse(localStorage.getItem(key) ?? '[]') as string[]; } catch { return []; }
}
function writeKept(key: string, ids: string[]): void {
  try { localStorage.setItem(key, JSON.stringify(ids)); } catch { /* private mode */ }
}

/**
 * What the last turn did in this file, one change at a time: each is kept or
 * put back on its own, and the rest of the file is never rewritten.
 */
export function FileChanges({ file, data, onData, onGone, onReload, author, onNotice }: {
  file: { workspace: string; path: string }; data: WorkspaceFileText; onData: (data: WorkspaceFileText) => void; onGone: () => void; onReload: () => void;
  author: { checkpoint: string; messageId?: string }; onNotice: Notice;
}) {
  const { workspace, path } = file;
  const { checkpoint, messageId } = author;
  const key = `faustus_kept:${checkpoint}:${path}`;
  const [before, setBefore] = useState<string | null>(null);
  const [kept, setKept] = useState<string[]>(() => readKept(key));
  const [marked, setMarked] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [decided, setDecided] = useState<{ text: string; kept: string[] }[]>([]);
  useEffect(() => {
    const controller = new AbortController();
    readFileBefore(workspace, checkpoint, path, controller.signal)
      .then((b) => { if (!controller.signal.aborted && !b.binary) setBefore(b.text); })
      .catch(() => undefined);
    return () => controller.abort();
  }, [workspace, checkpoint, path]);

  const changes = useMemo(() => (before !== null ? fileChanges(before, data.text) ?? [] : []), [before, data.text]);
  const pending = changes.filter((c) => !kept.includes(c.id));
  const index = Math.max(0, pending.findIndex((c) => c.id === marked));
  const active: FileChange | undefined = pending[index];

  const settle = (ids: string[]) => {
    const next = [...new Set([...kept, ...ids])];
    setKept(next);
    writeKept(key, next);
    // The turn's own record of what the person accepted, when it keeps one.
    if (messageId && changes.every((c) => next.includes(c.id))) void decideReview(messageId, path, 'accept').catch(() => undefined);
  };
  const remember = () => setDecided((all) => [...all, { text: data.text, kept }]);
  const work = async (job: () => Promise<void>) => {
    setBusy(true);
    try { await job(); } catch (e) { onNotice((e as Error).message, 'danger'); onReload(); } finally { setBusy(false); }
  };
  const keep = (ids: string[]) => { remember(); setMarked((pending[index + 1] ?? pending[index - 1])?.id ?? null); settle(ids); };
  const discard = (change: FileChange) => void work(async () => {
    const text = data.text;
    onData(await undoFileChange(workspace, path, data.revision!, { start: change.at, now: change.now, was: change.was }));
    setDecided((all) => [...all, { text, kept }]);
    setMarked((pending[index + 1] ?? pending[index - 1])?.id ?? null);
  });
  const discardAll = () => void work(async () => {
    // Nothing kept yet: the whole file goes back, and one the turn created goes away.
    if (!kept.length) {
      const action = await revertFile(workspace, path, checkpoint);
      const gone = action.startsWith('deleted');
      onNotice(gone ? t('{path} was new and is gone.', { path }) : t('{path} is as it was.', { path }));
      if (gone) onGone(); else onReload();
      return;
    }
    const text = data.text;
    let now = data;
    for (const change of [...pending].reverse()) now = await undoFileChange(workspace, path, now.revision!, { start: change.at, now: change.now, was: change.was });
    onData(now);
    setDecided((all) => [...all, { text, kept }]);
  });
  const back = () => {
    const last = decided[decided.length - 1];
    if (!last) return;
    void work(async () => {
      if (last.text !== data.text) onData(await undoFileChange(workspace, path, data.revision!, { start: 0, now: data.text, was: last.text }));
      setKept(last.kept);
      writeKept(key, last.kept);
      setDecided((all) => all.slice(0, -1));
    });
  };

  if (!active && !decided.length) return null;
  const move = (delta: 1 | -1) => setMarked(pending[(index + delta + pending.length) % pending.length].id);
  return (
    <ChangeKeys busy={busy} onMove={active && move} onKeep={active && (() => keep([active.id]))} onDiscard={active && (() => discard(active))} onUndo={decided.length ? back : undefined}>
      {active && <ChangeCard testId="file-change" index={index} total={pending.length} busy={busy}
        change={{ id: active.id, before: active.was, after: active.now }}
        onMove={move}
        onKeep={() => keep([active.id])} onDiscard={() => discard(active)} onKeepAll={() => keep(pending.map((c) => c.id))} onDiscardAll={discardAll} />}
      {decided.length > 0 && <div className="fs-panel__row"><Button size="sm" icon={Undo2} label={t('Undo the last decision')} disabled={busy} onClick={back} testId="file-undo-decision" /></div>}
    </ChangeKeys>
  );
}
