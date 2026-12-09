import { Library, Search } from 'lucide-react';
import { useEffect, useState, type FormEvent } from 'react';
import { useSearchParams } from 'react-router';
import { getJson } from '../../adapters/api';
import { toWebSource } from '../../adapters/chat';
import { resolveFamilyItem, type FamilyOpenAnswer } from '../../adapters/family';
import { FamilyLink, familyError } from '../../components/FamilyLink';
import { RelatedSources } from '../../components/RelatedSources';
import { ResponseSources } from '../../components/ResponseSources';
import { t } from '../../i18n';
import { familyLocator, familyUri, type ResponseSource } from '../../lib/responsePresentation';
import { FamilyDeliveries } from './FamilyDeliveries';
import { LibraryNavigation } from './LibraryNavigation';

type Result = { query: string } & (
  | { kind: 'sources'; sources: ResponseSource[] }
  | { kind: 'address'; uri: string; answer: FamilyOpenAnswer }
  | { kind: 'error'; message: string }
);

export function FamilyLibrary() {
  const [params, setParams] = useSearchParams();
  const query = params.get('q')?.trim() || '';
  const [draft, setDraft] = useState(query);
  const [result, setResult] = useState<Result | null>(null);
  const [revision, retry] = useState(0);
  useEffect(() => setDraft(query), [query]);

  useEffect(() => {
    setResult(null);
    if (!query) return;
    const controller = new AbortController();
    async function read(): Promise<Result> {
      const uri = familyUri(query);
      if (uri) {
        const answer = await resolveFamilyItem(uri, familyLocator(query));
        return answer.ok ? { query, kind: 'address', uri, answer }
          : { query, kind: 'error', message: familyError(answer.error, answer) };
      }
      const response = await getJson<{ ok: boolean; sources?: Record<string, unknown>[]; error?: string }>(
        '/api/family/library/search?' + new URLSearchParams({ q: query }), controller.signal);
      if (!response.ok || !Array.isArray(response.sources)) throw Error('unavailable');
      return { query, kind: 'sources', sources: response.sources.map(toWebSource) };
    }
    void read().then(value => { if (!controller.signal.aborted) setResult(value); })
      .catch(() => { if (!controller.signal.aborted) setResult({ query, kind: 'error', message: t('The central memory could not answer.') }); });
    return () => controller.abort();
  }, [query, revision]);

  function submit(event: FormEvent) {
    event.preventDefault();
    const next = new URLSearchParams(params);
    const value = draft.trim();
    if (value) next.set('q', value);
    else next.delete('q');
    if (value === query) retry(n => n + 1);
    else setParams(next);
  }

  return <div className="fs-screen" data-testid="library-family">
    <header className="fs-screen__head"><h1 className="fs-screen__title">{t('Library')}</h1></header>
    <LibraryNavigation />
    <section className="fs-family-library" aria-labelledby="family-library-title">
      <h2 className="fs-block__title" id="family-library-title"><Library size={18} aria-hidden="true" /> {t('Central memory')}</h2>
      <form className="fs-family-library__form" onSubmit={submit}>
        <label className="fs-search"><Search size={16} aria-hidden="true" />
          <input type="search" value={draft} onChange={event => setDraft(event.target.value)}
            aria-label={t('Search passages or paste a family address')} placeholder={t('Search passages or paste a family address')} />
        </label>
        <button type="submit" className="fs-btn" data-variant="primary">{t('Search')}</button>
      </form>
      {query && (!result || result.query !== query) && <p role="status">{t('Searching…')}</p>}
      {result?.query === query && result.kind === 'error' && <div role="alert">{result.message}{' '}
        <button type="button" className="fs-btn" onClick={() => retry(n => n + 1)}>{t('Retry')}</button></div>}
      {result?.query === query && result.kind === 'sources' && (result.sources.length
        ? <ResponseSources sources={result.sources} expanded allowDraft />
        : <p role="status">{t('No passages match in the active sphere.')}</p>)}
      {result?.query === query && result.kind === 'address' && <div>
        <FamilyLink uri={result.uri} locator={familyLocator(query)} describe>{query}</FamilyLink>
        {result.answer.exact !== undefined && <p>{result.answer.exact ? t('Direct link to this item') : t('The app has no direct link to this item.')}</p>}
        <RelatedSources key={result.uri} uri={result.uri} />
      </div>}
    </section>
    <FamilyDeliveries selected={params.get('example') || undefined} initialOpen={params.has('examples')} />
  </div>;
}
