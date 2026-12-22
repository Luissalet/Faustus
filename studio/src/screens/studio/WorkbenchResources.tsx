import { Box, Code, FileText, Globe, Image as ImageIcon, Paperclip, Table2, type LucideIcon } from 'lucide-react';
import { useEffect, useState } from 'react';
import { attachmentUrl } from '../../adapters/composer';
import { getDoc } from '../../adapters/documents';
import { formatBytes } from '../../adapters/context';
import type { Project } from '../../adapters/projects';
import { aggregateFileChanges } from '../../adapters/workbenchChanges';
import { shapeOf } from '../beside/shapes';
import type { Turn } from './model';
import { fileKey, type DocState, type PanelState, type PanelAction } from './panel';
import { locale, t } from '../../i18n';
import { outputFiles } from './output-files';

const external = (url: string) => /^https?:\/\//i.test(url);
const ICONS: Record<string, LucideIcon> = { prose: FileText, code: Code, table: Table2, page: Globe, picture: ImageIcon, pdf: FileText, piece: Box };

/** Titles of the documents the turns name and the panel has not opened yet. */
const known = new Map<string, { title: string; version: number }>();

function useDocNames(ids: string[]): (id: string) => { title: string; version: number } | undefined {
  const [, again] = useState(0);
  const missing = ids.filter((id) => !known.has(id)).slice(0, 40).join(' ');
  useEffect(() => {
    if (!missing) return;
    const stop = new AbortController();
    void Promise.allSettled(missing.split(' ').map((id) => getDoc(id, stop.signal).then((doc) => { known.set(id, { title: doc.title, version: doc.versionCount }); })))
      .then(() => { if (!stop.signal.aborted) again((n) => n + 1); });
    return () => stop.abort();
  }, [missing]);
  return (id) => known.get(id);
}

/** What the conversation has produced, or what it has drawn from: a row each, opened beside the talk. */
export function WorkbenchResources({ kind, state, turns, workspace, project, dispatch }: {
  kind: 'outputs' | 'sources'; state: PanelState; turns: Turn[]; workspace: string; project: Project | null; dispatch: (a: PanelAction) => void;
}) {
  const docs = new Map(state.documents.map((d) => [d.id!, d]));
  for (const turn of turns) for (const step of turn.steps) {
    if (step.docId && !docs.has(step.docId)) docs.set(step.docId, { id: step.docId, title: '', language: '', content: '', version: 0, streaming: false, suggestions: [] });
  }
  const nameOf = useDocNames([...docs.values()].filter((d) => !d.title && d.id).map((d) => d.id!));
  const files = [...new Map([...outputFiles(turns).map((path) => ({ workspace, path })), ...state.files].map((f) => [fileKey(f), f])).values()];
  const touched = new Map(aggregateFileChanges(turns.flatMap((turn) => turn.steps.flatMap((s) => (s.diff && s.state === 'succeeded' ? [s.diff] : [])))).map((row) => [row.file, row]));
  const images = [...new Set(turns.flatMap((turn) => turn.images))].filter((url) => external(url) || url.startsWith('/api/'));
  const sources = new Map(turns.flatMap((turn) => turn.sources).filter((s) => external(s.url)).map((s) => [s.url, s]));
  const attachments = new Map(turns.flatMap((turn) => turn.attachments).map((a) => [a.id, a]));

  const docRow = (d: DocState) => {
    const row = nameOf(d.id!);
    const version = d.version || row?.version || 0;
    return (
      <button type="button" className="fs-workbench-item" key={d.id} onClick={() => dispatch({ type: 'doc', doc: { ...d, title: d.title || row?.title || '' } })}>
        <FileText size={15} aria-hidden="true" />
        <span><strong>{d.title || row?.title || t('Document')}</strong></span>
        <small>{version > 0 ? `v${version}` : ''}</small>
      </button>
    );
  };
  const fileRow = (file: { workspace: string; path: string }) => {
    const parts = file.path.replace(/\\/g, '/').split('/');
    const name = parts.pop();
    const Icon = ICONS[shapeOf(file.path)] ?? FileText;
    const change = touched.get(file.path);
    return (
      <button type="button" className="fs-workbench-item" key={fileKey(file)} disabled={!file.workspace} title={file.workspace ? file.path : t('Select the workspace to open this file')}
        onClick={() => dispatch({ type: 'file', ...file })}>
        <Icon size={15} aria-hidden="true" />
        <span><strong>{name}</strong>{parts.length > 0 && <small>{parts.slice(-2).join('/')}</small>}</span>
        {change && <span className="fs-diff-stat">{change.added > 0 && <ins>+{change.added.toLocaleString(locale())}</ins>}{change.removed > 0 && <del>−{change.removed.toLocaleString(locale())}</del>}</span>}
      </button>
    );
  };

  if (kind === 'outputs') {
    return (
      <div className="fs-workbench-resources">
        {!docs.size && !files.length && !images.length && <p className="fs-studio__hint">{t('No results yet.')}</p>}
        {[...docs.values()].map(docRow)}
        {files.map(fileRow)}
        {images.length > 0 && (
          <div className="fs-workbench-images">
            {images.map((url) => <a key={url} href={url} target="_blank" rel="noreferrer"><img src={url} alt={t('Generated image')} loading="lazy" /></a>)}
          </div>
        )}
      </div>
    );
  }
  return (
    <div className="fs-workbench-resources">
      {!sources.size && !attachments.size && !project?.context_items?.length && <p className="fs-studio__hint">{t('No sources yet.')}</p>}
      {[...attachments.values()].map((a) => (
        <a className="fs-workbench-item" key={a.id} href={attachmentUrl(a.id)} target="_blank" rel="noreferrer">
          <Paperclip size={15} aria-hidden="true" /><span><strong>{a.name}</strong></span><small>{a.size > 0 ? formatBytes(a.size) : ''}</small>
        </a>
      ))}
      {[...sources.values()].map((s) => (
        <a className="fs-workbench-item" key={s.url} href={s.url} target="_blank" rel="noreferrer">
          <Globe size={15} aria-hidden="true" /><span><strong>{s.title || s.url}</strong><small>{s.url.replace(/^https?:\/\/(www\.)?/, '').replace(/\/$/, '')}</small></span>
        </a>
      ))}
      {project && (project.context_items?.length ?? 0) > 0 && (
        <>
          <h3>{project.name}</h3>
          {project.context_items!.map((item) => (
            <button type="button" className="fs-workbench-item" key={item.id} disabled={!workspace || item.kind === 'folder' || !item.path} onClick={() => dispatch({ type: 'file', workspace, path: item.path })}>
              <FileText size={15} aria-hidden="true" /><span><strong>{item.name || item.path}</strong>{item.name && item.path && item.name !== item.path && <small>{item.path}</small>}</span>
            </button>
          ))}
        </>
      )}
    </div>
  );
}
