import { ChevronDown, Globe, Library } from 'lucide-react';
import type { ReactNode } from 'react';
import { t } from '../i18n';
import { safeExternal } from '../lib/markdown';
import { familyLocator, familyUri, sourceDomain, sourceKey, type ResponseSource } from '../lib/responsePresentation';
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

/** One line of the list for an item of the family memory: app, title, kind and date, and its excerpt. */
function FamilySourceItem({ source }: { source: ResponseSource }) {
  const f = source.family!;
  const meta = [f.kind, f.date].filter(Boolean).join(' · ');
  return (
    <li className="fs-response-sources__family" data-testid="family-source">
      <SourceLink source={source}>{source.title}</SourceLink>
      {meta && <small>{meta}</small>}
      {f.snippet && <p className="fs-response-sources__snippet">{f.snippet}</p>}
    </li>
  );
}

/** Keep the complete observed list available, including sources beyond the first six. */
export function ResponseSources({ sources, expanded = false }: { sources: readonly ResponseSource[]; expanded?: boolean }) {
  sources = sources.filter(source => sourceKey(source.url));
  if (!sources.length) return null;
  const links = <ul className="fs-response-sources__list">{sources.map((source, i) => source.family
    ? <FamilySourceItem key={`${source.url}-${i}`} source={source} />
    : <li key={`${source.url}-${i}`}><SourceLink source={source}>{source.title || sourceDomain(source)}</SourceLink><small>{sourceDomain(source)}</small></li>,
  )}</ul>;
  if (expanded) return <div className="fs-response-sources" data-testid="response-reading-sources">{links}</div>;
  return <details className="fs-response-sources" data-testid="response-sources">
    <summary><Globe size={14} aria-hidden="true" /><span>{t('Sources')} · {sources.length}</span><ChevronDown size={13} aria-hidden="true" /></summary>
    {links}
  </details>;
}
