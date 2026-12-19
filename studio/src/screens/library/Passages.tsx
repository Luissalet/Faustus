import { BookOpen, Copy, FileSearch, Search } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router';
import { ApiError } from '../../adapters/api';
import {
  listDocuments, passageNeighbors, searchPassages,
  type DocumentPage, type Passage, type PassageNeighbors, type PassageSearch, type PassageSource,
} from '../../adapters/passages';
import { Button } from '../../components';
import { t } from '../../i18n';
import { writeClipboardText } from '../../lib/clipboard-write';
import './passages.css';

function inclusion(row: Passage) {
  switch (row.context_status) {
    case 'full': return t('In context');
    case 'partial': return t('First {n} characters in context', { n: row.context_chars });
    case 'rank_limit': return t('Outside the first five');
    case 'below_threshold': return t('Below the relevance threshold');
    case 'context_limit': return t('Context full');
    case 'empty': return t('Empty passage');
  }
}

function Surroundings({ row }: { row: Passage }) {
  const [data, setData] = useState<PassageNeighbors | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    passageNeighbors(row, controller.signal).then(result => {
      if (!controller.signal.aborted) setData(result);
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [row, attempt]);

  if (failed) return <div className="fs-passage__line" role="alert">
    {t('Could not load neighboring passages.')}
    <Button size="sm" label={t('Retry')} onClick={() => { setFailed(false); setAttempt(attempt + 1); }} />
  </div>;
  if (!data) return <span role="status">{t('Loading neighboring passages…')}</span>;
  if (data.status === 'conflict' || data.status === 'missing') {
    return <span role="status">{t('The citation changed. Refresh the folder and search again.')}</span>;
  }
  if (data.status === 'unordered') return <span role="status">{t('This citation has no indexed position.')}</span>;
  if (!data.before && !data.after) return <span role="status">{t('No neighboring passages are indexed.')}</span>;

  return (
    <div className="fs-passage__neighbors" aria-live="polite">
      <span className="fs-muted">{t('For reading only. The chat context stays the same.')}</span>
      {(['before', 'after'] as const).map(side => {
        const part = data[side];
        return part && <div key={side}>
          <strong>{side === 'before' ? t('Previous passage') : t('Next passage')}
            {part.locator && ' · ' + part.locator}</strong>
          <p>{part.text}</p>
        </div>;
      })}
    </div>
  );
}

function Citation({ row, notes, narrow }: { row: Passage; notes: boolean; narrow?: () => void }) {
  const [copied, setCopied] = useState<boolean | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [reading, setReading] = useState(false);
  const locator = row.locator ? ' · ' + row.locator : '';
  // Python counts Unicode code points, not UTF-16 code units.
  const chars = Array.from(row.text);
  const passage = row.used ? chars.slice(0, row.context_chars).join('') : row.text;
  const partial = row.context_status === 'partial';
  const visible = expanded ? chars.length : Math.min(chars.length, 360);
  const included = partial ? Math.min(visible, row.context_chars) : visible;
  async function copy() {
    setCopied(await writeClipboardText('[' + (row.source || row.filename) + locator + ']\n' + passage));
  }
  return (
    <li className="fs-passage" data-status={row.context_status}>
      <div className="fs-passage__line">
        <strong>{row.filename}{locator}</strong>
        <span className="fs-passage__status" data-used={row.used}>{inclusion(row)}</span>
      </div>
      {row.source && row.source !== row.filename && <div className="fs-muted">{row.source}</div>}
      <p>{chars.slice(0, included).join('')}{visible < chars.length && visible === included && '…'}</p>
      {visible > included && <div className="fs-muted">
        <strong>{t('Outside the context')}</strong>
        <p>{chars.slice(included, visible).join('')}{visible < chars.length && '…'}</p>
      </div>}
      {row.note_truncated && <div className="fs-muted">{t('Preview limited to the first 4,000 characters of the note.')}</div>}
      <div className="fs-passage__line">
        {chars.length > 360 && <Button size="sm" label={expanded ? t('Show less') : t('Show more')}
          aria-expanded={expanded} onClick={() => setExpanded(!expanded)} />}
        {narrow && <Button size="sm" icon={FileSearch} label={t('Search this document')} onClick={narrow} />}
        {!notes && row.id && row.source && <Button size="sm" variant="ghost" icon={BookOpen}
          label={reading ? t('Hide nearby passages') : t('Read nearby passages')}
          aria-expanded={reading} onClick={() => setReading(!reading)} />}
        {notes && <Link className="fs-link" to={'/brain?note=' + encodeURIComponent(row.source)}>{t('Open note')}</Link>}
        {passage && <Button size="sm" variant="ghost" icon={Copy} onClick={copy}
          label={row.context_status === 'partial' ? t('Copy included excerpt') : t('Copy citation')} />}
        {copied !== null && <span role="status">{copied ? t('Copied') : t('Could not copy the citation.')}</span>}
      </div>
      {reading && !notes && row.id && row.source && <Surroundings row={row} />}
    </li>
  );
}

function DocumentPicker({ choose, paste, cancel }: {
  choose: (path: string) => void; paste: () => void; cancel: () => void;
}) {
  const [filter, setFilter] = useState('');
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<DocumentPage | null>(null);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => { input.current?.focus(); }, []);
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const data = await listDocuments(filter.trim(), offset, controller.signal);
        if (!controller.signal.aborted) {
          if (offset && !data.sources.length) setOffset(0);
          else setPage(data);
        }
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }, filter && !offset ? 300 : 0);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [filter, offset, retry]);

  function go(start: number) {
    setFailed(false);
    setPage(null);
    setOffset(start);
  }

  return (
    <div className="fs-passage-picker">
      <div className="fs-passage__line">
        <input className="fs-field" ref={input} type="search" maxLength={512} value={filter}
          aria-label={t('Filter by name or folder')} placeholder={t('Filter by name or folder')}
          onKeyDown={event => { if (event.key === 'Escape') cancel(); }}
          onChange={event => { go(0); setFilter(event.target.value); }} />
        <Button size="sm" label={t('Paste path')} onClick={paste} />
        <Button size="sm" variant="ghost" label={t('Cancel')} onClick={cancel} />
      </div>
      <div className="fs-passage__line">
        <span className="fs-muted" role="status">{failed ? t('Document list unavailable. Paste an exact path or retry.')
          : !page ? t('Loading documents')
          : !page.total ? filter ? t('No matching documents') : t('No documents yet')
          : page.total === 1 ? t('{n} document', { n: 1 })
          : page.total <= page.limit ? t('{n} documents', { n: page.total })
          : t('{n} of {total} documents', { n: (offset + 1) + '–' + (offset + page.sources.length), total: page.total })}</span>
        {failed && <Button size="sm" label={t('Retry')} onClick={() => { go(0); setRetry(retry + 1); }} />}
        {page && (offset > 0 || page.total > page.limit) && <>
          <Button size="sm" label={t('Previous')} disabled={!offset} onClick={() => go(Math.max(0, offset - page.limit))} />
          <Button size="sm" label={t('Next')} disabled={offset + page.limit >= page.total}
            onClick={() => go(offset + page.limit)} />
        </>}
      </div>
      {page?.sources.map(row => (
        <button key={row.source} type="button" className="fs-passage-picker__item" onClick={() => choose(row.source)}>
          <strong>{row.filename}</strong>
          <span className="fs-muted">{row.passages === 1 ? t('1 passage') : t('{n} passages', { n: row.passages })}</span>
          <span className="fs-muted" dir="auto">{row.source}</span>
        </button>
      ))}
    </div>
  );
}

function ContextPreview({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState<boolean | null>(null);
  async function copy() {
    const ok = await writeClipboardText(text);
    setCopied(ok);
    if (!ok) setOpen(true);
  }
  return (
    <div className="fs-passage__line">
      <Button size="sm" label={open ? t('Hide context') : t('View context')} aria-expanded={open}
        onClick={() => setOpen(!open)} />
      <Button size="sm" variant="ghost" icon={Copy} label={t('Copy context')} onClick={copy} />
      <span className="fs-muted">{t('{n} characters', { n: Array.from(text).length })}</span>
      {copied !== null && <span role="status">{copied ? t('Copied') : t('Could not copy — select it and copy by hand.')}</span>}
      {open && <pre className="fs-passage__context" tabIndex={0}>{text}</pre>}
    </div>
  );
}

export function Passages() {
  const [source, setSource] = useState<PassageSource>('documents');
  const [query, setQuery] = useState('');
  const [scope, setScope] = useState('');
  const [editingScope, setEditingScope] = useState(false);
  const [picking, setPicking] = useState(false);
  const searchInput = useRef<HTMLInputElement>(null);
  const pathInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (editingScope && !picking) pathInput.current?.focus();
  }, [editingScope, picking]);
  const [search, setSearch] = useState<PassageSearch | null>(null);
  const results = search?.results ?? null;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  function reset() {
    request.current?.abort();
    setBusy(false);
    setSearch(null);
    setError('');
  }

  async function run(document = scope) {
    reset();
    setPicking(false);
    setEditingScope(false);
    setScope(document);
    if (!query.trim() || (document && !document.trim())) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    try {
      const data = await searchPassages(query.trim(), source, document, controller.signal);
      if (!controller.signal.aborted) setSearch(data);
    } catch (e) {
      if (!controller.signal.aborted) setError(e instanceof ApiError && e.status === 409
        ? t('Update the server to preview the exact context.')
        : e instanceof ApiError && e.status === 503 ? t('The document index is unavailable. Try again later.')
        : e instanceof Error ? e.message : t('Search failed'));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return (
    <section className="fs-passages" aria-label={t('Passages')}>
      <form className="fs-passages__search" onSubmit={event => { event.preventDefault(); void run(); }}>
        <select className="fs-field" aria-label={t('Source')} value={source}
          onChange={event => { reset(); setScope(''); setEditingScope(false); setPicking(false); setSource(event.target.value as PassageSource); }}>
          <option value="documents">{t('Indexed documents')}</option>
          <option value="brain">{t('Notes')}</option>
        </select>
        <input className="fs-field" type="search" ref={searchInput} aria-label={t('Search passages')} placeholder={t('Search passages')}
          value={query} maxLength={4000} onChange={event => { reset(); setQuery(event.target.value); }} />
        <Button type="submit" variant="primary" icon={Search} label={t('Search')} loading={busy}
          disabled={!query.trim() || (!!scope && !scope.trim())} />
        {source === 'documents' && !picking && <div className="fs-passage__line">
          {(editingScope || scope) && <input ref={pathInput} className="fs-field" aria-label={t('Exact document source')}
            placeholder={t('Exact document source')} value={scope}
            onChange={event => { reset(); setEditingScope(true); setScope(event.target.value); }} />}
          <Button size="sm" variant="ghost" icon={FileSearch} testId="choose-document"
            label={scope ? t('Change document') : t('Limit to one document')} onClick={() => setPicking(true)} />
          {(scope || editingScope) && <Button size="sm" label={t('All documents')}
            onClick={() => { setEditingScope(false); void run(''); }} />}
        </div>}
      </form>
      {picking && <DocumentPicker paste={() => { setEditingScope(true); setPicking(false); }}
        cancel={() => { setPicking(false); searchInput.current?.focus(); }} choose={path => {
          void run(path);
          searchInput.current?.focus();
        }} />}
      <div className="fs-muted" role="status">
        {busy ? t('Searching…') : results === null ? t('Preview the passages that would go into the context without asking the model.')
          : !results.length ? t('No matching passages.')
          : t('{used} of {total} passages in context', { used: results.filter(r => r.used).length, total: results.length })}
      </div>
      {search?.context && <ContextPreview text={search.context} />}
      {error && <p role="alert">{error}</p>}
      {results && <ol>{results.map(row => <Citation key={JSON.stringify([row.rank, row.source, row.id])} row={row} notes={source === 'brain'}
        narrow={source === 'documents' && row.source && !scope ? () => void run(row.source) : undefined} />)}</ol>}
    </section>
  );
}
