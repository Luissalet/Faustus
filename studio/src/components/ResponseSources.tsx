import { ChevronDown, Globe, Library } from 'lucide-react';
import { useState, type ReactNode } from 'react';
import { saveFamilyPassage } from '../adapters/family';
import { locale, t } from '../i18n';
import { safeExternal } from '../lib/markdown';
import { familyLocator, familyUri, sourceDomain, sourceKey, type ResponseSource } from '../lib/responsePresentation';
import { RelatedSources } from './RelatedSources';
import { FamilyLink } from './FamilyLink';

/** The app an item of the family memory lives in, as a small badge. */
export function FamilyBadge({ name }: { name: string }) {
  return <span className="fs-family-badge" data-testid="family-badge"><Library size={12} aria-hidden="true" />{name}</span>;
}

export function SourceLink({ source, href = source.url, children }: { source: ResponseSource; href?: string; children?: ReactNode }) {
  const family = familyUri(href) ?? (source.family ? source.family.uri : null);
  if (family) {
    const app = source.family?.appName || source.family?.app || sourceDomain(source);
    return (
      <FamilyLink uri={family} locator={familyLocator(href) ?? source.family?.locator} title={source.title || family}
        appName={app} className="fs-response-source fs-response-source--family">
        <FamilyBadge name={app} /><span>{children || source.title || family}</span>
      </FamilyLink>
    );
  }
  const url = safeExternal(href);
  const icon = source.favicon && (/^\/api\/favicon\?/.test(source.favicon) || safeExternal(source.favicon))
    ? <img src={source.favicon} alt="" width={14} height={14} loading="lazy" aria-hidden="true" />
    : <Globe size={13} aria-hidden="true" />;
  const content = <>{icon}<span>{children || sourceDomain(source)}</span></>;
  return url
    ? <a className="fs-response-source" href={url} target="_blank" rel="noreferrer" title={source.title || url}>{content}</a>
    : <span className="fs-response-source">{content}</span>;
}

function passageLabel(locator?: string) {
  if (!locator) return '';
  const match = /^(page|chunk|section|line|version):(.+)$/i.exec(locator);
  if (!match) return locator;
  const labels: Record<string, string> = { page: 'page {n}', chunk: 'passage {n}', section: 'section {n}', line: 'line {n}', version: 'version {n}' };
  return t(labels[match[1].toLowerCase()], { n: match[2] });
}

function sourceDate(value?: string) {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const date = new Date(value + 'T00:00:00Z');
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString(locale(), {
    day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC',
  });
}

/** One line of the list for an item of the family memory: app, title, kind and date, and its excerpt. */
function FamilySourceItem({ source, sessionId, allowDraft }: { source: ResponseSource; sessionId?: string | null; allowDraft: boolean }) {
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<string>();
  const [failed, setFailed] = useState(false);
  async function save() {
    setFailed(false);
    setSaving(true);
    try { setSaved(await saveFamilyPassage(source, sessionId)); }
    catch { setFailed(true); }
    finally { setSaving(false); }
  }
  const f = source.family!;
  const meta = [f.kind && t(f.kind === 'minutes' ? 'Meeting minutes' : f.kind), passageLabel(f.locator), sourceDate(f.date)].filter(Boolean).join(' · ');
  return (
    <li className="fs-response-sources__family" data-testid="family-source">
      <SourceLink source={source}>{source.title}</SourceLink>
      {meta && <small>{meta}</small>}
      {f.snippet && <p className="fs-response-sources__snippet">{f.snippet}</p>}
      {f.snippet && <div>
        {saved ? <FamilyLink uri={saved} testId="saved-family-passage">{t('Open saved passage')}</FamilyLink>
          : <button type="button" className="fs-btn" data-size="sm" data-variant="ghost" disabled={saving}
              data-testid="save-family-passage" onClick={() => void save()}>{saving ? t('Saving…') : t('Save passage')}</button>}
        {failed && <span role="alert">{t('The central memory could not confirm the save. Try again.')}</span>}
      </div>}
      {allowDraft && <a className="fs-btn" data-size="sm" href={'/studio?' + new URLSearchParams({
        draft: [f.snippet, source.url].filter(Boolean).join('\n\n'),
      })}>{t('Use in a chat')}</a>}
      <RelatedSources uri={f.uri} />
    </li>
  );
}

/** Keep the complete observed list available, including sources beyond the first six. */
export function ResponseSources({ sources, expanded = false, sessionId, allowDraft = false }: { sources: readonly ResponseSource[]; expanded?: boolean; sessionId?: string | null; allowDraft?: boolean }) {
  sources = sources.filter(source => sourceKey(source.url));
  if (!sources.length) return null;
  const links = <ul className="fs-response-sources__list">{sources.map((source, i) => source.family
    ? <FamilySourceItem key={`${source.url}-${i}`} source={source} sessionId={sessionId} allowDraft={allowDraft} />
    : <li key={`${source.url}-${i}`}><SourceLink source={source}>{source.title || sourceDomain(source)}</SourceLink><small>{sourceDomain(source)}</small></li>,
  )}</ul>;
  if (expanded) return <div className="fs-response-sources" data-testid="response-reading-sources">{links}</div>;
  return <details className="fs-response-sources" data-testid="response-sources">
    <summary><Globe size={14} aria-hidden="true" /><span>{t('Sources')} · {sources.length}</span><ChevronDown size={13} aria-hidden="true" /></summary>
    {links}
  </details>;
}
