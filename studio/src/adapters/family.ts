/**
 * The family memory's links, through Faustus's own relay (routes/hoard_hub_routes.py, src/family_memory.py).
 *
 * `GET /api/family/open?uri=&locator=` says where a hoard://<app>/<kind>/<id> item lives without opening
 * anything; `POST /api/family/open {uri, locator, start}` asks the Hub to open it in its app's usual window. A
 * stopped app is started only with `start: true`, so the screen can ask first. The Hub being down is an answer
 * (`{ok: false, error: 'hub unreachable'}`), never a thrown error: every function here resolves.
 */
import type { ResponseSource } from '../lib/responsePresentation';
import { CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from './api';

export interface FamilyOpenAnswer {
  ok: boolean;
  error?: string;
  /** The app is stopped: opening needs `start: true` (ask the person first). */
  needsStart?: boolean;
  url?: string;
  app?: string;
  appName?: string;
  state?: string;
  /** open (running or starting), start (stopped, the Hub can start it), unavailable (stopped, it cannot). */
  action?: string;
  /** false: no deep link, the app's home page opens instead. */
  exact?: boolean;
  /** headless: the Hub opens no window (an isolated Hub); `url` is where the item is. */
  mode?: string;
  note?: { es?: string; en?: string };
}

export interface FamilyMemoryStatus {
  enabled: boolean;
  available: boolean;
  answers: boolean | null;
  reason: string | null;
  checked: boolean;
}

const HEADERS = { Accept: 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION };

function text(value: unknown): string | undefined {
  return typeof value === 'string' && value ? value : undefined;
}

/** The relay's JSON as the screen reads it; anything unexpected is an answer with an error. */
export function parseOpenAnswer(body: unknown, status = 200): FamilyOpenAnswer {
  if (!body || typeof body !== 'object') return { ok: false, error: status ? `HTTP ${status}` : 'network' };
  const b = body as Record<string, unknown>;
  const note = b.note && typeof b.note === 'object' ? (b.note as Record<string, unknown>) : null;
  const url = text(b.url);
  return {
    ok: b.ok === true,
    error: text(b.error),
    needsStart: b.needs_start === true,
    url: url && (/^https?:\/\//i.test(url) || (b.mode === 'studio' && (/^\/api\/brain\/family-note\/[a-f0-9]{64}(?:\?|$)/.test(url) || url.startsWith('/library?type=family&example=')))) ? url : undefined,
    app: text(b.app),
    appName: text(b.app_name),
    state: text(b.state),
    action: text(b.action),
    exact: typeof b.exact === 'boolean' ? b.exact : undefined,
    mode: text(b.mode),
    note: note ? { es: text(note.es), en: text(note.en) } : undefined,
  };
}

async function call(method: 'GET' | 'POST', path: string, body?: unknown): Promise<FamilyOpenAnswer> {
  try {
    const response = await fetch(path, {
      method,
      credentials: 'same-origin',
      headers: body ? { ...HEADERS, 'Content-Type': 'application/json' } : HEADERS,
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(method === 'POST' ? 90000 : 10000),
    });
    return parseOpenAnswer(await response.json().catch(() => null), response.status);
  } catch {
    return { ok: false, error: 'network' };
  }
}

export function resolveFamilyItem(uri: string, locator?: string): Promise<FamilyOpenAnswer> {
  const q = new URLSearchParams({ uri });
  if (locator) q.set('locator', locator);
  return call('GET', `/api/family/open?${q.toString()}`);
}

const LOCAL = /^(?:127\.0\.0\.1|localhost|\[::1\])$/;

/** Its app's window on the computer. On a phone there is none to bring: Studio asks only where it is and goes there. */
export async function openFamilyItem(uri: string, locator: string | undefined, start: boolean): Promise<FamilyOpenAnswer> {
  const phone = window.matchMedia?.('(pointer: coarse)').matches ?? false;
  const answer = await call('POST', '/api/family/open', { uri, locator: locator ?? '', start, ...(phone ? { mode: 'page' } : {}) });
  if (!phone || !answer.ok || !answer.url || answer.mode === 'window') return answer;
  if (/^https?:/i.test(answer.url) && LOCAL.test(new URL(answer.url).hostname) && !LOCAL.test(window.location.hostname)) return { ...answer, ok: false, error: 'not_here' };
  window.location.assign(answer.url);
  return answer;
}

/** What a hoard:// link names, for its label (`GET /api/family/open/describe`). */
export interface FamilyDescription {
  uri: string;
  app: string;
  appName?: string;
  kind?: string;
  /** null when the memory does not know the item (or did not answer in time). */
  title?: string;
}

const DESCRIBE_CONCURRENCY = 4;
const DESCRIBE_RETRY_MS = 30000;
const described = new Map<string, Promise<FamilyDescription | null>>();
const describeQueue: Array<() => void> = [];
let describeRunning = 0;

function pumpDescribe(): void {
  while (describeRunning < DESCRIBE_CONCURRENCY && describeQueue.length) {
    describeRunning += 1;
    describeQueue.shift()!();
  }
}

/** The relay's describe answer as the label reads it; null when it names nothing worth showing. */
export function parseDescription(body: unknown): FamilyDescription | null {
  if (!body || typeof body !== 'object') return null;
  const b = body as Record<string, unknown>;
  const uri = text(b.uri);
  const app = text(b.app);
  if (b.ok !== true || !uri || !app) return null;
  const clean = (v: unknown) => text(v)?.replace(/[\u0000-\u001f\u007f-\u009f]/g, '').replace(/\s+/g, ' ').trim().slice(0, 200) || undefined;
  return { uri, app, appName: clean(b.app_name), kind: clean(b.kind), title: clean(b.title) };
}

/**
 * The label of a family link, asked once per URI (at most four at a time) and shared by every link on screen. A
 * failure resolves to null and is asked again after a while, never in a loop.
 */
export function describeFamilyItem(uri: string): Promise<FamilyDescription | null> {
  const saved = described.get(uri);
  if (saved) return saved;
  const job = new Promise<FamilyDescription | null>((done) => {
    describeQueue.push(() => {
      fetch(`/api/family/open/describe?${new URLSearchParams({ uri }).toString()}`, {
        credentials: 'same-origin', headers: HEADERS, signal: AbortSignal.timeout(5000),
      })
        .then(async (response) => (response.ok ? parseDescription(await response.json().catch(() => null)) : null))
        .catch(() => null)
        .then((answer) => {
          if (!answer || !answer.title) {
            const timer: unknown = setTimeout(() => described.delete(uri), DESCRIBE_RETRY_MS);
            (timer as { unref?: () => void } | null)?.unref?.();
          }
          done(answer);
        })
        .finally(() => { describeRunning -= 1; pumpDescribe(); });
    });
    pumpDescribe();
  });
  described.set(uri, job);
  return job;
}

/** «app · title» for a described item; null while there is no title (the link keeps showing its URI). */
export function familyLabel(d: FamilyDescription | null | undefined): string | null {
  if (!d || !d.title) return null;
  return `${d.appName || d.app} \u00b7 ${d.title}`;
}

/** Store the observed excerpt together with the original passage address. */
export async function saveFamilyPassage(source: ResponseSource, sessionId?: string | null): Promise<string> {
  const f = source.family!;
  const response = await fetch('/api/family/library/passages', {
    method: 'POST', credentials: 'same-origin', headers: { ...HEADERS, 'Content-Type': 'application/json' },
    body: JSON.stringify({ uri: f.uri, locator: f.locator || '', title: source.title,
      excerpt: f.snippet, session_id: sessionId || '' }),
  });
  const result = await response.json();
  if (!response.ok || !result.ok || !result.uri) throw Error('save_unconfirmed');
  return result.uri;
}

export async function getFamilyMemoryStatus(refresh = false): Promise<FamilyMemoryStatus | null> {
  try {
    const response = await fetch(`/api/family/memory/status${refresh ? '?refresh=true' : ''}`, {
      credentials: 'same-origin', headers: HEADERS, signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) return null;
    const b = (await response.json()) as Record<string, unknown>;
    return {
      enabled: b.enabled === true,
      available: b.available === true,
      answers: typeof b.answers === 'boolean' ? b.answers : null,
      reason: typeof b.reason === 'string' ? b.reason : null,
      checked: b.checked === true,
    };
  } catch {
    return null;
  }
}
