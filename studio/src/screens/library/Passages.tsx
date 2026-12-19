import { Copy, FileSearch, Search } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router';
import { ApiError } from '../../adapters/api';
import { searchPassages, type Passage, type PassageSource } from '../../adapters/passages';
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

function Citation({ row, notes, narrow }: { row: Passage; notes: boolean; narrow?: () => void }) {
  const [copied, setCopied] = useState<boolean | null>(null);
  const [expanded, setExpanded] = useState(false);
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
        {notes && <Link className="fs-link" to={'/brain?note=' + encodeURIComponent(row.source)}>{t('Open note')}</Link>}
        {passage && <Button size="sm" variant="ghost" icon={Copy} onClick={copy}
          label={row.context_status === 'partial' ? t('Copy included excerpt') : t('Copy citation')} />}
        {copied !== null && <span role="status">{copied ? t('Copied') : t('Could not copy the citation.')}</span>}
      </div>
    </li>
  );
}

export function Passages() {
  const [source, setSource] = useState<PassageSource>('documents');
  const [query, setQuery] = useState('');
  const [scope, setScope] = useState('');
  const [editingScope, setEditingScope] = useState(false);
  const [results, setResults] = useState<Passage[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  function reset() {
    request.current?.abort();
    setBusy(false);
    setResults(null);
    setError('');
  }

  async function run(document = scope) {
    reset();
    setScope(document);
    if (!query.trim() || (document && !document.trim())) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    try {
      const rows = await searchPassages(query.trim(), source, document, controller.signal);
      if (!controller.signal.aborted) setResults(rows);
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
          onChange={event => { reset(); setScope(''); setEditingScope(false); setSource(event.target.value as PassageSource); }}>
          <option value="documents">{t('Indexed documents')}</option>
          <option value="brain">{t('Notes')}</option>
        </select>
        <input className="fs-field" type="search" aria-label={t('Search passages')} placeholder={t('Search passages')}
          value={query} maxLength={4000} onChange={event => { reset(); setQuery(event.target.value); }} />
        <Button type="submit" variant="primary" icon={Search} label={t('Search')} loading={busy}
          disabled={!query.trim() || (!!scope && !scope.trim())} />
        {source === 'documents' && <div className="fs-passage__line">
          {editingScope || scope ? <>
            <input className="fs-field" aria-label={t('Exact document source')} placeholder={t('Exact document source')}
              value={scope} onChange={event => { reset(); setEditingScope(true); setScope(event.target.value); }} />
            <Button size="sm" label={t('All documents')} onClick={() => { setEditingScope(false); void run(''); }} />
          </> : <Button size="sm" variant="ghost" icon={FileSearch} label={t('Limit to one document')}
            onClick={() => setEditingScope(true)} />}
        </div>}
      </form>
      <div className="fs-muted" role="status">
        {busy ? t('Searching…') : results === null ? t('Preview the passages that would go into the context without asking the model.')
          : !results.length ? t('No matching passages.')
          : t('{used} of {total} passages in context', { used: results.filter(r => r.used).length, total: results.length })}
      </div>
      {error && <p role="alert">{error}</p>}
      {results && <ol>{results.map(row => <Citation key={row.rank} row={row} notes={source === 'brain'}
        narrow={source === 'documents' && row.source && !scope ? () => void run(row.source) : undefined} />)}</ol>}
    </section>
  );
}
