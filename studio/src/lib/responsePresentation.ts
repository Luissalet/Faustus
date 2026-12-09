import { safeExternal } from './markdown';

/** Observed turn sources identify a citation; they do not certify its claim. */
export interface ResponseSource {
  url: string;
  title: string;
  domain?: string;
  favicon?: string;
  /** Set when the source is an item of the family memory (`url` is its hoard:// URI). */
  family?: FamilySourceInfo;
}

/** An item of the family's central memory, as `family_memory_search` cited it (src/family_memory.py). */
export interface FamilySourceInfo {
  uri: string;
  locator?: string;
  app: string;
  appName: string;
  kind?: string;
  snippet?: string;
  date?: string;
}

const FAMILY_URI = /^hoard:\/\/([a-z0-9][a-z0-9_-]{0,63})\/([A-Za-z0-9][A-Za-z0-9_.-]{0,63})\/([^\s#]{1,400})(?:#(.*))?$/i;

/** The canonical hoard://<app>/<kind>/<id> of a family link, without its #locator; null for anything else. */
export function familyUri(raw: string): string | null {
  const m = FAMILY_URI.exec(String(raw ?? '').trim());
  return m ? `hoard://${m[1].toLowerCase()}/${m[2]}/${m[3]}` : null;
}

/** The passage locator a family link carries after `#`, decoded. */
export function familyLocator(raw: string): string | undefined {
  const m = FAMILY_URI.exec(String(raw ?? '').trim());
  if (!m || !m[4]) return undefined;
  try { return decodeURIComponent(m[4]) || undefined; } catch { return m[4]; }
}

export function sourceKey(raw: string): string | null {
  const family = familyUri(raw);
  if (family) return family;
  const href = safeExternal(raw);
  if (!href) return null;
  try {
    const url = new URL(href);
    url.hash = '';
    return url.href;
  } catch { return null; }
}

export function sourceDomain(source: ResponseSource): string {
  if (source.family) return source.family.appName || source.family.app;
  try { return new URL(source.url).hostname.replace(/^www\./, ''); }
  catch { return source.domain || source.title || source.url; }
}

export function findResponseSource(href: string, sources: readonly ResponseSource[]): ResponseSource | undefined {
  const key = sourceKey(href);
  if (!key) return undefined;
  const place = familyLocator(href);
  if (place) {
    const exact = sources.find(source => sourceKey(source.url) === key && (familyLocator(source.url) || source.family?.locator) === place);
    if (exact) return exact;
  }
  return sources.find(source => sourceKey(source.url) === key);
}

export type Presentation =
  | { kind: 'details'; summary: string; body: string }
  | { kind: 'entity'; title: string; url?: string; image?: string; alt?: string; body: string };

export const PRESENTATION_LANGS = new Set(['details', 'faustus-details', 'entity', 'faustus-entity']);

/** A small native layout, with Markdown content and the reader's usual fallbacks. */
export function parsePresentation(lang: string, code: string): Presentation | null {
  if (!PRESENTATION_LANGS.has(lang.toLowerCase())) return null;
  let value: unknown;
  try { value = JSON.parse(code); } catch { return null; }
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const obj = value as Record<string, unknown>;
  if (typeof obj.body !== 'string') return null;
  const details = lang.toLowerCase().endsWith('details');
  const label = details ? obj.summary : obj.title;
  if (typeof label !== 'string' || !label.trim()) return null;
  if (details) return { kind: 'details', summary: label, body: obj.body };
  for (const key of ['url', 'image', 'alt']) {
    if (obj[key] !== undefined && typeof obj[key] !== 'string') return null;
  }
  return { kind: 'entity', title: label, body: obj.body,
    url: obj.url as string | undefined, image: obj.image as string | undefined, alt: obj.alt as string | undefined };
}
