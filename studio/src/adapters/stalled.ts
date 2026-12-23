import { useCallback, useEffect, useState } from 'react';
import { getLang } from '../i18n';
import { getJson, responseReason } from './api';

/**
 * What stopped because it kept failing the same way (`/api/stalled`,
 * src/stalled_requests.py). The server words the reason and the fix in the
 * interface language.
 */

export interface StalledItem {
  id: string;
  kind: string;
  who: string;
  request: string;
  reason: string;
  fix: string;
  failures: number;
  avoided: number;
  retryAt: number | null;
  checksItself: boolean;
  sessionId: string | null;
}

export type StalledOutcome = 'works' | 'running' | 'next_attempt' | 'still_failing';

export function parseStalled(raw: unknown): StalledItem[] {
  const items = (raw as { items?: unknown[] } | null)?.items;
  if (!Array.isArray(items)) return [];
  return items
    .filter((i): i is Record<string, unknown> => !!i && typeof i === 'object' && typeof (i as { id?: unknown }).id === 'string')
    .filter((i) => i.stopped !== false)
    .map((i) => ({
      id: String(i.id),
      kind: String(i.kind ?? ''),
      who: String(i.who ?? i.name ?? ''),
      request: String(i.request ?? ''),
      reason: String(i.reason ?? ''),
      fix: String(i.fix ?? ''),
      failures: Number(i.failures) || 0,
      avoided: Number(i.avoided) || 0,
      retryAt: typeof i.retry_at === 'number' ? i.retry_at : null,
      checksItself: i.checks_itself === true,
      sessionId: typeof i.session_id === 'string' && i.session_id ? i.session_id : null,
    }));
}

async function send(path: string, method: string): Promise<unknown> {
  const response = await fetch(path, { method, credentials: 'same-origin', headers: { Accept: 'application/json' } });
  if (!response.ok) throw new Error(await responseReason(response, path));
  return response.json();
}

export async function tryStalled(id: string): Promise<StalledOutcome> {
  const body = (await send(`/api/stalled/${encodeURIComponent(id)}/try?lang=${getLang()}`, 'POST')) as { outcome?: StalledOutcome };
  return body.outcome ?? 'next_attempt';
}

export async function forgetStalled(id: string): Promise<void> {
  await send(`/api/stalled/${encodeURIComponent(id)}`, 'DELETE');
}

/** Polls only while `on`. An answer that cannot be read keeps the last list. */
export function useStalled(on: boolean): { items: StalledItem[]; reload: () => void } {
  const [items, setItems] = useState<StalledItem[]>([]);
  const [turn, setTurn] = useState(0);
  const reload = useCallback(() => setTurn((n) => n + 1), []);
  useEffect(() => {
    if (!on) return;
    const ctrl = new AbortController();
    const read = () =>
      getJson<unknown>(`/api/stalled?lang=${getLang()}`, ctrl.signal)
        .then((raw) => setItems(parseStalled(raw)))
        .catch(() => undefined);
    void read();
    const timer = window.setInterval(() => void read(), 30_000);
    return () => {
      ctrl.abort();
      window.clearInterval(timer);
    };
  }, [on, turn]);
  return { items, reload };
}
