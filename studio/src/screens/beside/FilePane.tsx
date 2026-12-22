import { Box, ChevronDown, ChevronUp, Code, Copy, Eye, FileText, FolderOpen, Globe, Image as ImageIcon, MoreHorizontal, Pencil, RefreshCw, Save, Table2, Undo2 } from 'lucide-react';
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button, IconButton, Menu, Skeleton } from '../../components';
import { ApiError } from '../../adapters/api';
import { threeWayLines, threeWaySummary } from '../../adapters/fileConflict';
import { decideReview } from '../../adapters/review';
import { readFileBefore, readWorkspaceFile, revealWorkspaceFile, revertFile, saveWorkspaceFile, undoFileChange, workspaceRawUrl, type WorkspaceFileText } from '../../adapters/workspace';
import { locale, t, tn } from '../../i18n';
import { newCompositionId } from '../../lib/composition';
import { fileChanges, parseRows, type FileChange } from '../../lib/fileChanges';
import { lazyChunk } from '../../shell/lazyChunk';
import { usePlatform } from '../../shell/platform';
import type { Turn } from '../studio/model';
import { fileKey, type PanelAction, type PanelDraft, type PanelState } from '../studio/panel';
import { Paper, type PaperChange } from './Paper';
import { shapeOf } from './shapes';
import { useChangeKeys } from './useChangeKeys';
import './beside.css';

const Piece = lazyChunk(() => import('./Piece'));
const Preview = lazyChunk(() => import('../../components/Preview'));

type Notice = (text: string, tone?: 'info' | 'warning' | 'danger') => void;

const ICON = { prose: FileText, code: Code, table: Table2, page: Globe, picture: ImageIcon, pdf: FileText, piece: Box } as const;

/** What a save collided with: only the lines that changed on both sides compete. Nothing is lost by opening it. */
function ConflictView({ base, mine, theirs, saving, onKeepMine, onTakeTheirs, onCancel }: {
  base: string; mine: string; theirs: string; saving: boolean;
  onKeepMine: () => void; onTakeTheirs: () => void; onCancel: () => void;
}) {
  const rows = useMemo(() => threeWayLines(base, mine, theirs), [base, mine, theirs]);
  const summary = useMemo(() => threeWaySummary(rows), [rows]);
  return (
    <div className="fs-panel__conflict" role="alert" data-testid="file-conflict">
      <p>
        {t('Someone else saved this file first.')}{' '}
        {summary.diverged > 0
          ? tn(summary.diverged, '{n} line changed on both sides.', '{n} lines changed on both sides.')
          : t('The two edits do not touch the same lines.')}
      </p>
      <div className="fs-panel__conflict-rows" role="table" aria-label={t('Three-way comparison')}>
        {rows.map((row, i) => (
          <div className="fs-panel__conflict-row" role="row" data-status={row.status} key={i}>
            <span role="cell" aria-label={t('Yours')}>{row.mine ?? ''}</span>
            <span role="cell" aria-label={t('On disk now')}>{row.theirs ?? ''}</span>
          </div>
        ))}
      </div>
      <div className="fs-panel__row">
        <Button size="sm" variant="primary" label={t('Keep mine (overwrite)')} disabled={saving} onClick={onKeepMine} />
        <Button size="sm" label={t('Take the newer version')} disabled={saving} onClick={onTakeTheirs} />
        <Button size="sm" label={t('Cancel')} disabled={saving} onClick={onCancel} />
      </div>
    </div>
  );
}

const same = (a: string, b: string) => a.replace(/\\/g, '/').toLowerCase().endsWith(b.replace(/\\/g, '/').toLowerCase()) || b.replace(/\\/g, '/').toLowerCase().endsWith(a.replace(/\\/g, '/').toLowerCase());

/** The last turn that changed this file, with the state of the folder before it. */
function changedBy(turns: Turn[], path: string): { checkpoint: string; files: string[]; messageId?: string; turn: Turn } | null {
  for (let i = turns.length - 1; i >= 0; i--) {
    const { summary } = turns[i];
    if (turns[i].role !== 'assistant' || !summary?.checkpoint || !summary.mutations.length) continue;
    if (!summary.mutations.some((file) => same(file, path))) continue;
    return { checkpoint: summary.checkpoint, files: summary.mutations, messageId: turns[i].dbId, turn: turns[i] };
  }
  return null;
}

const keptKey = (checkpoint: string, path: string) => `faustus_kept:${checkpoint}:${path}`;
function readKept(key: string): string[] {
  try { return JSON.parse(localStorage.getItem(key) ?? '[]') as string[]; } catch { return []; }
}

function Rows({ text }: { text: string }) {
  const { rows, more } = useMemo(() => parseRows(text), [text]);
  const [head, ...body] = rows;
  if (!head) return <p className="fs-studio__hint fs-panel__body">{t('This file is empty.')}</p>;
  const number = /^\s*-?[\d.,\s]+(?:[€$%]|\s?[a-zµ°²³]{1,4})?\s*$/i;
  return (
    <>
      <table className="fs-grid">
        <thead><tr><th scope="col" aria-label={t('Row')} />{head.map((cell, i) => <th key={i} scope="col">{cell}</th>)}</tr></thead>
        <tbody>
          {body.map((row, i) => (
            <tr key={i}><th scope="row">{i + 1}</th>{head.map((_, k) => <td key={k} title={row[k]} data-n={number.test(row[k] ?? '') || undefined}>{row[k] ?? ''}</td>)}</tr>
          ))}
        </tbody>
      </table>
      {more > 0 && <p className="fs-studio__hint">{t('{n} more rows', { n: more.toLocaleString(locale()) })}</p>}
    </>
  );
}

/**
 * A file of the working folder in its own shape. When the last turn changed
 * it, what it did is marked in place and each change is kept or taken back
 * on its own; the rest of the file is never rewritten.
 */
export function FilePane({ file, draft, dispatch, onNotice, turns, busy }: {
  file: PanelState['file']; draft?: PanelDraft; dispatch: (action: PanelAction) => void; onNotice: Notice; turns: Turn[]; busy: boolean;
}) {
  const [data, setData] = useState<WorkspaceFileText | null>(null);
  const [before, setBefore] = useState<{ text: string; exists: boolean } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState<'read' | 'source' | 'edit'>('read');
  const [saving, setSaving] = useState(false);
  const [reload, setReload] = useState(0);
  const [conflict, setConflict] = useState<{ mine: string; draftId: string; theirs: WorkspaceFileText } | null>(null);
  const [marked, setMarked] = useState<string | null>(null);
  const [kept, setKept] = useState<string[]>([]);
  const [undone, setUndone] = useState<{ text: string; id?: string; kept?: string[] }[]>([]);
  const mobile = usePlatform() === 'mobile';
  const shape = shapeOf(file?.path ?? '');
  const bytes = shape === 'picture' || shape === 'pdf' || shape === 'piece';
  const author = useMemo(() => (file ? changedBy(turns, file.path) : null), [turns, file]);
  const checkpoint = author?.checkpoint;
  const key = file && checkpoint ? keptKey(checkpoint, file.path) : '';

  useEffect(() => {
    if (!file) return;
    const controller = new AbortController();
    setError(null);
    readWorkspaceFile(file.workspace, file.path, controller.signal)
      .then((d) => { if (!controller.signal.aborted) setData(d); })
      .catch((e: Error) => { if (!controller.signal.aborted) { setData(null); setError(e.message); } });
    return () => controller.abort();
  }, [file, reload, busy]);
  useEffect(() => {
    setBefore(null);
    setKept(key ? readKept(key) : []);
    if (!file || !checkpoint || bytes) return;
    const controller = new AbortController();
    readFileBefore(file.workspace, checkpoint, file.path, controller.signal)
      .then((b) => { if (!controller.signal.aborted && !b.binary) setBefore(b); })
      .catch(() => undefined);
    return () => controller.abort();
  }, [file, checkpoint, key, bytes]);

  const changes = useMemo(() => (before && data && !data.binary && !data.truncated ? fileChanges(before.text, data.text) : null), [before, data]);
  const pending = useMemo(() => (changes ?? []).filter((c) => !kept.includes(c.id)), [changes, kept]);
  /* The page shows the text the turn found, with what it already settled in place: so what goes is
     read where it was, and what is kept stops calling. */
  const shown = useMemo(() => {
    if (!before || !changes || !pending.length) return null;
    const settled = changes.filter((c) => kept.includes(c.id));
    let text = '';
    let at = 0;
    const moved = new Map<string, number>();
    for (const c of changes) {
      text += before.text.slice(at, c.start);
      moved.set(c.id, text.length);
      text += settled.includes(c) ? c.now : c.was;
      at = c.end;
    }
    text += before.text.slice(at);
    const marks = pending.map((c): PaperChange => {
      const start = moved.get(c.id) as number;
      const step = author?.turn.steps.find((s) => s.diff && same(s.diff.file, file?.path ?? '') && c.now.split('\n').some((line) => line.trim() && s.diff?.text.includes(`+${line}`)));
      return { id: c.id, start, end: start + c.was.length, after: c.now, reason: step ? step.label : undefined };
    });
    return { text, marks };
  }, [before, changes, pending, kept, author, file]);

  const active = pending.find((c) => c.id === marked)?.id ?? pending[0]?.id ?? null;
  const index = pending.findIndex((c) => c.id === active);
  const settle = (ids: string[]) => {
    if (!key || !file) return;
    const next = [...new Set([...kept, ...ids])];
    setKept(next);
    try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* private mode */ }
    // The turn's own record of what the person accepted, when it keeps one.
    if (author?.messageId && changes?.every((c) => next.includes(c.id))) void decideReview(author.messageId, file.path, 'accept').catch(() => undefined);
  };
  const pass = () => setMarked((pending[index + 1] ?? pending[index - 1])?.id ?? null);
  const keepOne = (id: string | null) => {
    if (!id || saving) return;
    setUndone((all) => [...all, { text: data?.text ?? '', id, kept }]);
    pass();
    settle([id]);
  };
  const putBack = useCallback(async (change: FileChange) => {
    if (!file || !data?.revision) return;
    setSaving(true);
    try {
      setData(await undoFileChange(file.workspace, file.path, data.revision, { start: change.at, now: change.now, was: change.was }));
    } catch (e) {
      onNotice((e as Error).message, 'danger');
      setReload((n) => n + 1);
    } finally {
      setSaving(false);
    }
  }, [file, data, onNotice]);
  const discardOne = (id: string | null) => {
    const change = pending.find((c) => c.id === id);
    if (!change || saving) return;
    setUndone((all) => [...all, { text: data?.text ?? '' }]);
    pass();
    void putBack(change);
  };
  const discardAll = async () => {
    if (!file || saving) return;
    setSaving(true);
    try {
      // Nothing settled yet: the whole file goes back, and one the turn created goes away.
      if (!kept.length) {
        const action = await revertFile(file.workspace, file.path, checkpoint);
        onNotice(action.startsWith('deleted') ? t('{path} was new and is gone.', { path: file.path }) : t('{path} is as it was.', { path: file.path }));
        if (action.startsWith('deleted')) { dispatch({ type: 'forget', key: fileKey(file) }); return; }
        setReload((n) => n + 1);
      } else {
        let now = data;
        for (const change of [...pending].reverse()) {
          if (!now?.revision) break;
          now = await undoFileChange(file.workspace, file.path, now.revision, { start: change.at, now: change.now, was: change.was });
        }
        if (now) setData(now);
      }
    } catch (e) {
      onNotice((e as Error).message, 'danger');
      setReload((n) => n + 1);
    } finally {
      setSaving(false);
    }
  };
  const back = async () => {
    const last = undone[undone.length - 1];
    if (!last || !file || !data?.revision || saving) return;
    setUndone((all) => all.slice(0, -1));
    if (last.kept) {
      setKept(last.kept);
      try { localStorage.setItem(key, JSON.stringify(last.kept)); } catch { /* private mode */ }
      setMarked(last.id ?? null);
      return;
    }
    setSaving(true);
    try {
      setData(await undoFileChange(file.workspace, file.path, data.revision, { start: 0, now: data.text, was: last.text }));
    } catch (e) {
      onNotice((e as Error).message, 'danger');
    } finally {
      setSaving(false);
    }
  };
  const walking = Boolean(shown && mode === 'read' && !bytes && !busy);
  const keys = useRef({ move: (_: 1 | -1) => undefined as void, keep: () => undefined as void, discard: () => undefined as void, undo: () => undefined as void });
  keys.current = {
    move: (delta) => { if (pending.length) setMarked(pending[(index + delta + pending.length) % pending.length].id); },
    keep: () => keepOne(active),
    discard: () => discardOne(active),
    undo: () => void back(),
  };
  const walk = useMemo(() => ({
    move: (delta: 1 | -1) => keys.current.move(delta), keep: () => keys.current.keep(), discard: () => keys.current.discard(), undo: () => keys.current.undo(),
  }), []);
  useChangeKeys(walking || (undone.length > 0 && mode === 'read'), walk);

  if (!file) return <p className="fs-studio__hint fs-panel__body">{t('Click a file in a turn\'s card to see it here.')}</p>;
  const text = draft?.text ?? data?.text ?? '';
  const editable = Boolean(data && !data.binary && !data.truncated && data.revision && shape === 'prose');
  const save = async () => {
    if (!editable || saving || !data) return;
    const draftId = draft?.draftId ?? '';
    setSaving(true);
    setError(null);
    try {
      const saved = await saveWorkspaceFile(file.workspace, file.path, text, draft?.revision || data.revision!);
      setData(saved);
      dispatch({ type: 'draft-saved', key: fileKey(file), submitted: { text, base: draft?.base ?? data.text, revision: draft?.revision ?? data.revision, draftId }, base: saved.text, revision: saved.revision });
      onNotice(t('File saved.'));
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        // Never lose the draft: park it and fetch what is on disk now, so the three-way view has all three sides.
        try { setConflict({ mine: text, draftId, theirs: await readWorkspaceFile(file.workspace, file.path) }); }
        catch (reReadError) { setError((reReadError as Error).message); }
      } else setError((e as Error).message);
    } finally { setSaving(false); }
  };
  const keepMine = async () => {
    if (!conflict || saving) return;
    setSaving(true);
    setError(null);
    try {
      const saved = await saveWorkspaceFile(file.workspace, file.path, conflict.mine, conflict.theirs.revision!);
      setData(saved);
      dispatch({ type: 'draft-saved', key: fileKey(file), submitted: { text: conflict.mine, base: draft?.base ?? conflict.theirs.text, revision: conflict.theirs.revision, draftId: conflict.draftId }, base: saved.text, revision: saved.revision });
      setConflict(null);
      onNotice(t('Saved your version over the newer one (v{n}).', { n: saved.revision?.slice(0, 7) || '' }));
    } catch (e) { setError((e as Error).message); } finally { setSaving(false); }
  };
  const takeTheirs = () => {
    if (!conflict) return;
    setData(conflict.theirs);
    dispatch({ type: 'draft', key: fileKey(file), draft: null });
    setConflict(null);
    onNotice(t('Loaded the newer version; your draft was discarded.'));
  };
  const Icon = ICON[shape];
  const name = (data?.rel ?? file.path).split(/[\\/]/).pop() ?? file.path;
  const raw = workspaceRawUrl(file.workspace, file.path, data?.revision ?? '');
  const twoWays = shape === 'table' || shape === 'page';
  const siblings = author && author.files.length > 1 ? author.files : [];

  return (
    <div className="fs-beside" data-testid="file-pane" data-shape={shape}>
      <div className="fs-beside__head">
        <Icon size={14} aria-hidden="true" />
        <strong className="fs-beside__title" title={data?.path ?? file.path}>{name}</strong>
        {pending.length > 0 && !busy && <span className="fs-beside__count" data-testid="file-changes">{tn(pending.length, '{n} change', '{n} changes')}</span>}
        {data && !data.binary && !pending.length && <span className="fs-beside__state">{tn(data.lines, '{n} line', '{n} lines', { n: data.lines.toLocaleString(locale()) })}{data.truncated ? t(' · truncated') : ''}</span>}
        <span className="fs-beside__tools">
          {walking && (
            <>
              <span className="fs-beside__walk">
                <span className="fs-beside__at">{t('{a} of {b}', { a: index + 1, b: pending.length })}</span>
                <IconButton icon={ChevronUp} size="sm" label={t('Previous change')} aria-keyshortcuts="K" onClick={() => keys.current.move(-1)} />
                <IconButton icon={ChevronDown} size="sm" label={t('Next change')} aria-keyshortcuts="J" onClick={() => keys.current.move(1)} />
              </span>
              {!mobile && <Button size="sm" variant="ghost" label={t('Discard all')} disabled={saving} onClick={() => void discardAll()} testId="file-discard-all" />}
              <Button size="sm" label={t('Keep all')} disabled={saving} onClick={() => { setUndone((all) => [...all, { text: data?.text ?? '', kept }]); settle(pending.map((c) => c.id)); }} testId="file-keep-all" />
            </>
          )}
          {undone.length > 0 && <IconButton icon={Undo2} size="sm" label={t('Undo the last decision')} aria-keyshortcuts="Z" disabled={saving} onClick={() => void back()} testId="file-undo-decision" />}
          {draft && <Button size="sm" variant="primary" icon={Save} label={t('Save')} loading={saving} onClick={() => void save()} testId="file-save" />}
          {editable && <IconButton icon={mode === 'edit' ? Eye : Pencil} size="sm" label={mode === 'edit' ? t('Preview') : t('Edit')} aria-pressed={mode === 'edit'} onClick={() => setMode(mode === 'edit' ? 'read' : 'edit')} testId="file-edit" />}
          {twoWays && <IconButton icon={mode === 'source' ? Eye : Code} size="sm" label={mode === 'source' ? t('Preview') : t('Source code')} aria-pressed={mode === 'source'} onClick={() => setMode(mode === 'source' ? 'read' : 'source')} testId="file-source" />}
          <Menu align="end" trigger={<IconButton icon={MoreHorizontal} label={t('File actions')} size="sm" testId="file-more" />} items={[
            ...(mobile && walking ? [{ label: t('Discard all'), disabled: saving, onSelect: () => void discardAll() }, null] : []),
            { label: t('Reload file'), icon: RefreshCw, disabled: saving, onSelect: () => setReload((n) => n + 1) },
            { label: t('Discard draft'), disabled: !draft || saving, onSelect: () => dispatch({ type: 'draft', key: fileKey(file), draft: null }) },
            null,
            { label: t('Copy the content'), icon: Copy, disabled: !data || data.binary, onSelect: () => void navigator.clipboard?.writeText(text) },
            { label: t('Copy the path'), icon: Copy, onSelect: () => void navigator.clipboard?.writeText(data?.path ?? file.path).then(() => onNotice(t('Path copied.'))) },
            { label: t('Show in folder'), icon: FolderOpen, onSelect: () => void revealWorkspaceFile(file.workspace, file.path).catch((e: Error) => onNotice(e.message, 'danger')) },
          ]} />
        </span>
      </div>
      {siblings.length > 0 && (
        <nav className="fs-beside__files" aria-label={t('Files this turn changed')}>
          {siblings.map((path) => (
            <button key={path} type="button" aria-current={same(path, file.path) || undefined} title={path} onClick={() => dispatch({ type: 'file', workspace: file.workspace, path })}>
              {path.split(/[\\/]/).pop()}
              {author && (() => {
                const diffs = author.turn.steps.filter((s) => s.diff && same(s.diff.file, path));
                const plus = diffs.reduce((n, s) => n + (s.diff?.added ?? 0), 0);
                const minus = diffs.reduce((n, s) => n + (s.diff?.removed ?? 0), 0);
                return plus + minus > 0 && <span className="fs-diff-stat">{plus > 0 && <ins>+{plus}</ins>}{minus > 0 && <del>−{minus}</del>}</span>;
              })()}
            </button>
          ))}
        </nav>
      )}
      {error && !bytes && <p className="fs-notice fs-beside__notice" data-tone="danger">{error}</p>}
      {draft && data && draft.base !== data.text && !conflict && <p className="fs-notice fs-beside__notice" role="status">{t('The file changed outside this editor. Your draft is preserved.')}</p>}
      {conflict && data && <ConflictView base={draft?.base ?? data.text} mine={conflict.mine} theirs={conflict.theirs.text} saving={saving} onKeepMine={() => void keepMine()} onTakeTheirs={takeTheirs} onCancel={() => setConflict(null)} />}

      {bytes ? (
        shape === 'picture' ? <div className="fs-beside__scroll"><div className="fs-beside__picture"><img src={raw} alt={name} /></div></div>
          : shape === 'pdf' ? <iframe className="fs-beside__page" src={raw} title={name} />
            : <Suspense fallback={<Skeleton label={t('Opening the piece')} count={4} height="40px" />}><Piece url={raw} path={file.path} /></Suspense>
      ) : !data ? (!error && <div className="fs-panel__body"><Skeleton label={t('Reading the file')} count={8} height="16px" /></div>)
        : data.binary ? <p className="fs-studio__hint fs-panel__body">{t('It is a binary file.')}</p>
          : mode === 'edit' && !conflict ? (
            <textarea className="fs-paper__edit" aria-label={t('File content')} value={text} disabled={saving} data-testid="file-editor"
              onKeyDown={(e) => { if (e.key.toLowerCase() === 's' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); if (draft) void save(); } }}
              onChange={(e) => dispatch({ type: 'draft', key: fileKey(file), draft: { text: e.target.value, base: draft?.base ?? data.text, revision: draft?.revision ?? data.revision, draftId: newCompositionId() } })} />
          ) : shape === 'page' && mode === 'read' && !(walking && pending.length) ? (
            <Suspense fallback={null}><div className="fs-beside__page"><Preview html={text} title={name} allowScripts /></div></Suspense>
          ) : (
            <div className="fs-beside__scroll" tabIndex={-1}>
              {shape === 'table' && mode === 'read' && !(walking && pending.length)
                ? <Rows text={text} />
                : walking && shown && !draft
                  ? <Paper text={shown.text} changes={shown.marks} code={shape !== 'prose'} current={active} onCurrent={setMarked} onKeep={keepOne} onDiscard={discardOne} busy={saving} />
                  : shape === 'prose' ? <Paper text={text} changes={[]} current={null} onCurrent={setMarked} onKeep={keepOne} onDiscard={discardOne} />
                    : <Lines text={text} />}
            </div>
          )}
    </div>
  );
}

/** Code nobody is reviewing, with its line numbers. */
function Lines({ text }: { text: string }) {
  const lines = useMemo(() => { const all = text.split('\n'); return text.endsWith('\n') ? all.slice(0, -1) : all; }, [text]);
  return (
    <pre className="fs-panel__code">
      {lines.map((line, i) => (
        <span key={i} className="fs-panel__line">
          <span className="fs-panel__ln">{i + 1}</span>
          {line || ' '}
        </span>
      ))}
    </pre>
  );
}
