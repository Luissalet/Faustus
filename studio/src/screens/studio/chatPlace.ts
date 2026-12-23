/**
 * Where a conversation was left, told to the Hub through Faustus (`/api/family/places`, src/family_places.py).
 *
 * Being on a conversation is a *stay*: when it began, how long the person was really at it and what they did in it (the
 * last thing they asked). It is told on leaving, on hiding the window and every so often meanwhile. In exchange, opening it
 * days later says where it was left and offers what was open beside it, and opening one of those things offers this
 * conversation. Nothing here throws and nothing waits: without the Hub the conversation is as it always was.
 */
import { getLang } from '../../i18n';
import { CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from '../../adapters/api';

type Both = { es: string; en: string };
export interface BesideItem { uri: string; title: string; app?: string; appName?: string }
export interface FoundPlace {
  days: number;
  /** `idle`: it was only looked at. */
  last: { text: string; quote: string; idle: boolean } | null;
  left: string[];
  since: { by: string; text: string }[];
  beside: BesideItem[];
}
export interface TurnLike { role: string; text: string; steer?: boolean; ask?: unknown }
export interface Told { title: string; start: number; end: number; spent_s: number; did?: { text: Both }; left: string[] }

/** Shorter than this, without asking anything, is passing by. */
const MIN_S = 5;
/** A longer silence is not being at it. */
const PAUSE_S = 60;
export const TELL_EVERY_MS = 45_000;
export const AFTER_DAYS = 2;

const clip = (text: string, most: number) => {
  const one = text.replace(/\s+/g, ' ').trim();
  return one.length > most ? `${one.slice(0, most - 1).trimEnd()}…` : one;
};

export class Stay {
  private readonly start: number;
  private last: number;
  private active = 0;
  private said = '';

  constructor(private readonly asked: number, private readonly now: () => number = Date.now) {
    this.start = this.last = now();
  }

  /** The person did something in the page. */
  touch(): void {
    const at = this.now();
    this.active += Math.min((at - this.last) / 1000, PAUSE_S);
    this.last = at;
  }

  /** The window is on screen again: the time away does not count. */
  back(): void { this.last = this.now(); }

  /** What there is to tell now; null when it is nothing, or what was told already. */
  tell(title: string, turns: TurnLike[], draft: string): Told | null {
    const mine = turns.filter((turn) => turn.role === 'user' && turn.text.trim());
    const words = mine.length > this.asked ? clip(mine[mine.length - 1].text, 150) : '';
    const waits = turns.length > 0 && Boolean(turns[turns.length - 1].ask);
    const es = getLang() === 'es';
    const left = [
      ...(draft.trim() ? [es ? `Un mensaje sin enviar: «${clip(draft, 100)}»` : `An unsent message: “${clip(draft, 100)}”`] : []),
      ...(waits ? [es ? 'Faustus espera tu respuesta' : 'Faustus is waiting for your answer'] : []),
    ];
    const spent = Math.round(this.active);
    if (spent < MIN_S && !words && !left.length) return null;
    const said = JSON.stringify([title, words, left, Math.round(spent / 30)]);
    if (said === this.said) return null;
    this.said = said;
    return {
      title, start: this.start / 1000, end: this.last / 1000, spent_s: spent, left,
      ...(words ? { did: { text: { es: `Le pediste: «${words}»`, en: `You asked: “${words}”` } } } : {}),
    };
  }
}

export const askedIn = (turns: TurnLike[]): number => turns.filter((turn) => turn.role === 'user' && turn.text.trim()).length;

const text = (value: unknown): string => {
  if (typeof value === 'string') return value;
  const both = value as Partial<Both> | null;
  return both && typeof both === 'object' ? (getLang() === 'es' ? both.es : both.en) || both.es || both.en || '' : '';
};
const rows = (value: unknown): Record<string, unknown>[] => (Array.isArray(value) ? value.filter((row) => row && typeof row === 'object') : []);

/** The Hub's answer as the line reads it; null when there is nothing worth saying. */
export function parsePlace(body: unknown): FoundPlace | null {
  const found = body as Record<string, unknown> | null;
  if (!found || found.ok !== true || typeof found.days !== 'number') return null;
  const last = found.last as { text?: unknown; quote?: unknown; idle?: unknown } | null;
  const place: FoundPlace = {
    days: found.days,
    last: last && text(last.text) ? { text: text(last.text), quote: text(last.quote), idle: last.idle === true } : null,
    left: rows(found.left).map((row) => text(row.text)).filter(Boolean).slice(0, 3),
    since: rows(found.since).map((row) => ({ by: text(row.by), text: text(row.text) })).filter((row) => row.text).slice(0, 2),
    beside: rows(found.beside).map((row) => ({ uri: text(row.uri), title: text(row.title), app: text(row.app) || undefined, appName: text(row.app_name) || undefined }))
      .filter((row) => row.uri.startsWith('hoard://') && row.title).slice(0, 4),
  };
  return place.last && (place.left.length || place.since.length || place.beside.length || !place.last.idle) ? place : null;
}

const HEADERS = { 'Content-Type': 'application/json', [CLIENT_VERSION_HEADER]: String(CLIENT_API_VERSION) };

export async function whereItWas(sessionId: string, signal?: AbortSignal): Promise<FoundPlace | null> {
  try {
    const response = await fetch(`/api/family/places?${new URLSearchParams({ session: sessionId })}`, { credentials: 'same-origin', headers: HEADERS, signal });
    return response.ok ? parsePlace(await response.json()) : null;
  } catch {
    return null;
  }
}

export function tellPlace(sessionId: string, told: Told): void {
  void fetch('/api/family/places', {
    method: 'POST', credentials: 'same-origin', headers: HEADERS, keepalive: true, body: JSON.stringify({ session: sessionId, ...told }),
  }).catch(() => undefined);
}

export async function openBeside(sessionId: string, uris: string[]): Promise<boolean> {
  try {
    const response = await fetch('/api/family/places/open', {
      method: 'POST', credentials: 'same-origin', headers: HEADERS, body: JSON.stringify({ session: sessionId, only: uris }), signal: AbortSignal.timeout(90_000),
    });
    return response.ok && ((await response.json()) as { ok?: boolean }).ok === true;
  } catch {
    return false;
  }
}
