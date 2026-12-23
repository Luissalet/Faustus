import { getLang } from '../i18n';
import { CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from './api';

/**
 * A sentence for the whole family, through the Hub (`/api/talk`, relayed by routes/family_page_routes.py). The Hub says
 * what it understood as steps and the owner of each thing carries them out; Studio shows them and asks.
 */
type Words = Partial<Record<'es' | 'en', string>>;
export interface TalkThing { uri?: string; title?: string; app?: string; app_name?: string; text?: Words | string }
export interface TalkLine { title: string; titles?: Words; detail?: Words; uri?: string; url?: string }
export interface TalkStep {
  n: number; do: string; title: Words; detail?: Words; ok: boolean; waits?: boolean; changes_data?: boolean;
  with?: TalkThing; others?: TalkThing[]; lines?: TalkLine[]; row?: string; text?: string;
}
export interface TalkPlan { id: string; text: string; steps: TalkStep[]; confirm: boolean }
export interface TalkDone { ok: boolean; said?: Words; undo?: boolean; results?: { n: number; ok: boolean; page?: boolean; ask?: string }[] }

/** What the Hub answers when it does not do it: `away` when nobody is there, or its own words. */
export class TalkError extends Error { constructor(readonly away: boolean, message = '') { super(message); } }

export const said = (words?: Words | string): string => (typeof words === 'string' ? words : words?.[getLang() === 'es' ? 'es' : 'en'] ?? words?.es ?? words?.en ?? '');

async function ask<T>(path: string, body: Record<string, unknown>, signal?: AbortSignal): Promise<T> {
  const answer = await fetch(`/api/family/hub/api/talk/${path}`, {
    method: 'POST', credentials: 'same-origin', body: JSON.stringify(body), signal,
    headers: { 'Content-Type': 'application/json', Accept: 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
  });
  const got = (await answer.json().catch(() => null)) as (Record<string, unknown> & { ok?: boolean; reason?: string; error?: Words | string }) | null;
  if (!got || got.reason === 'hub_unavailable' || answer.status === 401 || answer.status === 403) throw new TalkError(true);
  if (!answer.ok || (got.ok === false && !('results' in got))) throw new TalkError(false, said(got.error));
  return got as T;
}

/** What a sentence means. `rows`: the pages of Studio, which are understood by their name too. */
export const readTalk = async (text: string, rows: { id: string; title: string }[], signal?: AbortSignal): Promise<TalkPlan> => {
  const got = await ask<TalkPlan & { plan?: TalkPlan }>('read', { text, rows, app: 'faustus', lang: getLang() }, signal);
  return got.plan ?? got;
};
export const doTalk = (plan: string, steps?: number[], choose?: Record<string, number>): Promise<TalkDone> => ask('do', { plan, ...(steps ? { steps } : {}), ...(choose && Object.keys(choose).length ? { choose } : {}) });
export const undoTalk = (plan: string): Promise<{ ok: boolean }> => ask('undo', { plan });
