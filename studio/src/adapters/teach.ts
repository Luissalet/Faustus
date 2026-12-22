import { ApiError, CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from './api';

/** Tasks shown once to Baird (`/api/teach/lessons`): what the person did, what the procedure does and the rehearsal in between. */

export type LessonState = 'question' | 'ready' | 'tried' | 'asking' | 'failed' | 'kept';
export type Label = { es?: string; en?: string };

export interface DidStep {
  n: number;
  action: string;
  target?: { name?: string; role?: string; row?: string[]; of?: number };
  value?: unknown;
  keys?: string;
  url?: string;
  secret?: boolean;
  commit?: boolean;
  said?: string[];
  source?: { name?: string };
  shots?: { before?: string; after?: string; screen?: string };
}
export interface Tried {
  state: string;
  args: Record<string, unknown>;
  note: string;
  result: { status?: string; note?: string; session?: string; shots?: { before?: string; after?: string; screen?: string } };
}
export interface Pair { id: string; label: Label; tool: string; effect: string; args: Record<string, unknown>; did: DidStep[]; tried: Tried | null }
export interface Value { n: number; label: string; value: unknown; kind: 'param' | 'constant' | 'today' | 'read'; why: string; because?: string; param?: string }
export interface Question { id: string; question: string; options: string[] }
export interface Param { name: string; type: string; example: unknown; required: boolean; description: string; choices?: string[] }
export interface Lesson {
  id: string;
  title: string;
  state: LessonState;
  language: string;
  demos: string[];
  session: string;
  questions: Question[];
  values: Value[];
  dropped: { n: number; why: string }[];
  suggested: Record<string, unknown>;
  inputs?: Record<string, unknown>;
  pairs: Pair[];
  run: { state: string; question?: string; options?: (string | { label: string; value: string })[]; failed?: { step: string; why: string }; inputs?: Record<string, unknown> } | null;
  procedure: { id: string; name: string; phrases: string[]; params: Param[]; status: string };
}
export interface DemoRow { id: string; title: string; started_at: string; steps: number }
export interface Recording { state: string; title?: string; seconds?: number; steps?: number; outline?: string[]; shortcut?: string }
export interface Overview { lessons: { id: string; title: string; state: LessonState; created_at: string; demos: string[] }[]; demos: DemoRow[]; current: Recording; pc?: boolean; baird?: string }

async function request<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api/teach${path}`, {
    method: body === undefined ? 'GET' : 'POST', credentials: 'same-origin',
    headers: { [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`, response.status);
  return data as T;
}

export const overview = () => request<Overview>('/lessons');
export const lesson = (id: string) => request<Lesson>(`/lessons/${encodeURIComponent(id)}`);
export const learn = (demo: string, secondFor = '') => request<Lesson>('/lessons', { demo_id: demo, second_for: secondFor });
export const act = (id: string, action: 'answer' | 'try' | 'go_on' | 'keep' | 'discard', body: Record<string, unknown> = {}) =>
  request<Lesson>(`/lessons/${encodeURIComponent(id)}/${action}`, body);
export const recorder = (action: 'watch' | 'note' | 'status', body: Record<string, unknown> = {}) => request<Recording>(`/baird/${action}`, body);
export const finish = () => request<Lesson>('/baird/done', {});
export const shot = (id: string, of: string, name: string) => `/api/teach/lessons/${encodeURIComponent(id)}/shot/${encodeURIComponent(of)}/${name}`;

/** A value as a person writes it. */
export const plain = (v: unknown): string => (v === true ? '✓' : v === false ? '–' : v == null ? '' : typeof v === 'object' ? JSON.stringify(v) : String(v));

/** The arguments a step would use, without the ones that only say how Baird works. */
export function shownArgs(args: Record<string, unknown>): [string, string][] {
  const inner = new Set(['session', 'language', 'first', 'fresh', 'name', 'action', 'target', 'expect', 'commit', 'dry_run', 'quiet', 'optional', 'secret', 'dialog', 'answer', 'url', 'keys', 'source', 'surface', 'window']);
  return Object.entries(args).filter(([k, v]) => !inner.has(k) && v !== undefined && v !== null && v !== '').map(([k, v]) => [k, plain(v)]);
}

/** What is typed in the form, in the type each parameter has. */
export function typedInputs(params: Param[], raw: Record<string, string>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const p of params) {
    const text = (raw[p.name] ?? '').trim();
    if (text === '') continue;
    out[p.name] = p.type === 'bool' ? text === 'true' : text;
  }
  return out;
}
