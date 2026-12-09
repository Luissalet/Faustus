/**
 * The family memory's links, through Faustus's own relay (routes/hoard_hub_routes.py, src/family_memory.py).
 *
 * `GET /api/family/open?uri=&locator=` says where a hoard://<app>/<kind>/<id> item lives without opening
 * anything; `POST /api/family/open {uri, locator, start}` asks the Hub to open it in its app's usual window. A
 * stopped app is started only with `start: true`, so the screen can ask first. The Hub being down is an answer
 * (`{ok: false, error: 'hub unreachable'}`), never a thrown error: every function here resolves.
 */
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
    url: url && /^https?:\/\//i.test(url) ? url : undefined,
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

export function openFamilyItem(uri: string, locator: string | undefined, start: boolean): Promise<FamilyOpenAnswer> {
  return call('POST', '/api/family/open', { uri, locator: locator ?? '', start });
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
