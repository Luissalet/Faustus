import { ApiError, getJson, responseReason } from '../../adapters/api';
import { t, type Lang } from '../../i18n';

/** Test users (`src/test_users/`, `/api/test-users`). */
export interface Check { answer?: string; screen?: string; tool?: string; path?: string; args?: Record<string, unknown>; has?: string[] }
export interface Measures {
  steps: number; extra: number; back: number; dead: number; doubts: number; slow: number; unclear: string[]; done: boolean; believed: boolean; wrong_belief: boolean;
}
export interface Snag { points: number; first: number; last: number; focus: number; label: string; where: string; text: { es: string; en: string } }
export interface Step {
  n: number; url: string; title: string; shot: string; action: string; label?: string; icon?: string; text?: string; saw?: string; expects?: string;
  sure?: number; unclear?: string[]; effect?: boolean; happened?: string; again?: number; blind_ms?: number;
}
export interface Session {
  id: string; kind: 'visit' | 'signals'; app: string; app_name?: string; state: string; created: number; finished?: number; error?: string; errand?: string; text?: string;
  persona?: string; device?: string; by?: string; step?: number; section?: string; done?: boolean; result?: string; measures?: Measures; snag?: Snag | null;
  film?: { video: string; poster: string; seconds: number }; note?: string;
  diary?: { steps: Step[]; answer?: string; lang: Lang; commit?: string; seconds?: number; errors?: string[] } | null;
}
export interface Errand {
  id: string; es: string; en: string; raw_es: string; raw_en: string; check?: Check; clicks: number; off: boolean; origin: 'shipped' | 'edited' | 'own'; last?: Session | null;
}
export interface AppRow {
  app: string; name: string; here: boolean; errands: Errand[]; signals: { at: number; commit: string; counts: Record<'1' | '2' | '3', number> } | null;
}
export interface Finding {
  kind: string; title: string; title_en: string; severity: 1 | 2 | 3; section: string; width: number; what: string; what_en?: string; how: string; how_en?: string; times: number; new?: boolean;
}
export interface Signals { name: string; at: number; findings: Finding[]; sections: string[]; presses: number; seconds: number; error: string }
export interface Overview { apps: AppRow[]; live: Session[]; recent: Session[] }

export const root = '/api/test-users';
export const getOverview = (signal?: AbortSignal) => getJson<Overview>(root, signal);
export const getSession = (id: string, signal?: AbortSignal) => getJson<Session>(`${root}/sessions/${id}`, signal);
export const getSignals = (app: string, signal?: AbortSignal) => getJson<Signals>(`${root}/signals/${app}`, signal);
export const fileUrl = (id: string, name: string) => `${root}/visits/${id}/files/${name}`;

export async function post<T = Record<string, unknown>>(path: string, body: unknown = {}): Promise<T> {
  const response = await fetch(root + path, {
    method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!response.ok) throw new ApiError(await responseReason(response, root + path, t('That could not be done.')), response.status);
  return response.json() as Promise<T>;
}

export const stateLabel = (session: Session): string => {
  const words: Record<string, string> = {
    queued: 'Waiting its turn', preparing: 'Getting the app ready', running: session.kind === 'signals' ? 'Walking the app' : 'On the errand', filming: 'Cutting the video',
    failed: 'Could not run', stopped: 'Stopped#test_users',
  };
  if (session.state !== 'done') return t(words[session.state] ?? session.state);
  if (session.kind === 'signals') return t('Walked');
  if (session.measures?.wrong_belief) return t('Thought it was done');
  return session.done ? t('Got it done') : session.result === 'gave_up' ? t('Gave up') : t('Did not get there');
};

export const stepWords = (step: Step): string => {
  const name = step.label ? `«${step.label}»` : step.action === 'click' ? t('an icon') : t('a field');
  const words: Record<string, string> = {
    click: 'Presses {name}', type: 'Types «{text}» in {name}', select: 'Picks «{text}» in {name}', key: 'Presses the {text} key', scroll: 'Looks further down', back: 'Goes back',
    wait: 'Waits', done: 'Takes it for done', give_up: 'Gives up#test_users',
  };
  return t(words[step.action] ?? step.action, { name, text: step.text ?? '' });
};
