import { getJson, responseReason } from './api';

/** The night turn (`/api/night-shift`, src/night): pieces finished overnight, the day's suggestion and what is marked for tonight. */

export type Both = { es: string; en: string };
export type NightDecision = 'keep' | 'discard' | 'continue' | 'undo';

export interface NightChange {
  n: number;
  kind: 'added' | 'changed' | 'removed';
  where: string;
  words: number;
  why?: string | null;
  before?: string;
  after?: string;
}

export interface NightPiece {
  id: string;
  night: string;
  state: 'ready' | 'kept' | 'discarded' | 'continued';
  title: string;
  summary: string;
  kind: string;
  kind_label: Both;
  why: Partial<Both>;
  thing: { title: string; app: string; app_name: string; uri: string | null; url: string | null };
  changes_text: Both;
  changes: NightChange[];
  preview: { text: string; truncated: boolean; url: string | null; image: string | null };
  checks: { name: string; ok: boolean | null; es: string; en: string }[];
  actions: NightDecision[];
  older?: boolean;
  result?: { url?: string; uri?: string; kind?: string; lost?: number[] } | null;
}

export interface NightSuggestion {
  id: string;
  state: 'open' | 'ordered';
  text: Both;
  action: Both;
}

export interface NightDeliveries {
  night: string | null;
  state: string;
  enabled: boolean;
  pieces: NightPiece[];
  waiting: number;
  questions: { id: string; title: string; question: string }[];
  suggestion: NightSuggestion | null;
}

export interface NightSettings {
  enabled: boolean;
  start: string;
  end: string;
  max_pieces: number;
  max_tokens: number;
  suggestions: boolean;
  hosted_models: boolean;
  model: string;
}

export interface NightMark {
  id: string;
  title: string;
  ask: string;
  when: 'tonight' | 'now';
  /** What the thing is turned into, when the mark is a conversion. */
  convert?: { to: string; label: { es?: string; en?: string } } | null;
}

export interface NightPlan {
  settings: NightSettings;
  next: { start: number; end: number; day: string; inside: boolean; skipped: boolean };
  running: boolean;
  making: { id: string; title: string } | null;
  night: { day: string; state: string; reason?: string; waiting_for?: string } | null;
  queue: NightMark[];
}

async function send<T>(path: string, body: unknown): Promise<T> {
  const url = `/api/night-shift${path}`;
  const r = await fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body ?? {}),
  });
  if (!r.ok) throw new Error(await responseReason(r, url));
  return (await r.json()) as T;
}

export const NIGHT_CHANGED_EVENT = 'faustus:night-changed';
const changed = () => window.dispatchEvent(new Event(NIGHT_CHANGED_EVENT));

export const nightDeliveries = (signal?: AbortSignal) => getJson<NightDeliveries>('/api/night-shift/deliveries', signal);
export const nightPiece = (id: string, signal?: AbortSignal) =>
  getJson<{ piece: NightPiece }>(`/api/night-shift/deliveries/${encodeURIComponent(id)}`, signal).then((b) => b.piece);
export const nightPlan = (signal?: AbortSignal) => getJson<NightPlan>('/api/night-shift/plan', signal);

export async function decideNight(id: string, decision: NightDecision, extra: { reason?: string; changes?: number[] } = {}) {
  const out = await send<{ piece: NightPiece; result: NightPiece['result'] }>(`/deliveries/${encodeURIComponent(id)}/decide`, { decision, ...extra });
  changed();
  return out;
}

export async function decideSuggestion(id: string, decision: 'order' | 'dismiss') {
  await send(`/suggestion/${encodeURIComponent(id)}/decide`, { decision });
  changed();
}

export async function markTonight(what: {
  session_id?: string;
  document_id?: string;
  note_id?: string;
  uri?: string;
  answer_to?: string;
  convert?: { to?: string; route?: string };
  title?: string;
  instruction?: string;
  when?: 'tonight' | 'now';
}): Promise<NightMark> {
  const out = await send<{ mark: NightMark }>('/queue', what);
  changed();
  return out.mark;
}

export async function unmarkTonight(id: string) {
  await send(`/queue/${encodeURIComponent(id)}/remove`, {});
  changed();
}

export const saveNightSettings = (patch: Partial<NightSettings>) => send<{ settings: NightSettings }>('/settings', patch).then((b) => b.settings);
export const nightTonight = (action: 'start' | 'stop' | 'skip' | 'resume') => send<NightPlan>('/tonight', { action });
