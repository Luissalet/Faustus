import { ApiError, CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from './api';
import { t } from '../i18n';

/** Saved procedures (`/api/procedures`, src/procedures): what runs without a model, its versions, cases and runs. */

export type Status = 'active' | 'draft' | 'disabled';
export type Effect = 'read' | 'write' | 'external';

export interface Numbers {
  runs: number;
  without_model: number;
  failed: number;
  last_run_at: number | null;
  seconds: number | null;
  model_seconds: number | null;
  tokens_each: number | null;
  tokens_saved: number;
}

/** A sentence of the server: its English pattern and the values in it. */
export type Phrase = [string, Record<string, unknown>];

export interface Notice { at: number; kind: 'corrected' | 'stuck' | 'disputed'; where: string; step?: string; why: string; said?: Phrase[]; version?: number }

export interface Row {
  id: string;
  name: string;
  phrases: string[];
  status: Status;
  origin: string;
  version: number;
  params: string[];
  steps: number;
  writes_with_model: boolean;
  numbers: Numbers;
  notice?: Notice | null;
}

export interface Repeated { signature: string; times: number; last: string; cases: string[]; at: number }
export interface Param { name: string; type: string; example: unknown; required: boolean; default: unknown; description: string }
export interface Check { key: string; field: string | string[]; op: string; expected: unknown }

export interface Condition { value: unknown; op: string; expected: unknown }
export interface Answer { text?: string; values?: Record<string, unknown>; write?: boolean; when?: Condition; else?: Answer }

export interface Step {
  id: string;
  label: { es?: string; en?: string };
  tool: string;
  app?: string;
  app_name?: string;
  args: Record<string, unknown>;
  effect: Effect;
  checks: Check[];
  timeout_s: number;
  confirm?: boolean;
  when?: Condition;
  unless?: Condition;
}

export interface Case { id: string; request: string; answer: string; at: number }
export interface RunRow { run_id: string; version: number; mode: string; state: string; trigger: string; model_tokens: number; seconds: number; started_at: number }
export interface Version { version: number; note: string; made_by: string; created_at: number; current: boolean; tested: { passed?: number; total?: number; changes?: Phrase[] } }

export interface Procedure {
  id: string;
  name: string;
  intent: string;
  phrases: string[];
  params: Param[];
  steps: Step[];
  answer: Answer;
  status: Status;
  origin: string;
  version: number;
  current_version: number;
  tested: { passed?: number; total?: number };
  meta: { notes?: (string | Phrase)[]; notice?: Notice | null };
  numbers: Numbers;
  cases: Case[];
  runs: RunRow[];
}

export interface RunStep {
  id: string;
  label: { es?: string; en?: string };
  tool: string;
  effect: Effect;
  state: string;
  args?: unknown;
  result?: unknown;
  note?: string;
  ms?: number;
}

export interface Run {
  run_id: string;
  procedure: string;
  version: number;
  mode: 'run' | 'rehearse';
  state: string;
  inputs: Record<string, unknown>;
  steps: RunStep[];
  answer: string;
  seconds: number;
  started_at: number;
  question?: string;
  options?: unknown[];
  /** It stopped for a permission, not for an answer. */
  approval_id?: string;
  failed?: { step: string; why: string; checks?: (Check & { found?: unknown; why?: string })[] };
}

async function request<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api/procedures${path}`, {
    method: body === undefined ? 'GET' : 'POST',
    credentials: 'same-origin',
    headers: {
      Accept: 'application/json',
      [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION,
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = (await response.json().catch(() => null)) as (T & { detail?: unknown }) | null;
  if (!response.ok || data === null) {
    const reason = data && typeof data.detail === 'string' ? data.detail : `${t('responded')} ${response.status}`;
    throw new ApiError(reason, response.status);
  }
  return data;
}

const one = (id: string) => `/${encodeURIComponent(id)}`;

export const list = () => request<{ procedures: Row[]; repeated: Repeated[] }>('');
export const load = (id: string, version?: number) => request<Procedure>(one(id) + (version ? `?version=${version}` : ''));
export const versions = async (id: string) => (await request<{ versions: Version[] }>(`${one(id)}/versions`)).versions;
export const edit = (id: string, changes: Record<string, unknown>, step?: Record<string, unknown>) => request<Procedure>(`${one(id)}/edit`, { changes, step });
export const setStatus = (id: string, status: Status) => request<Procedure>(`${one(id)}/status`, { status });
export const useVersion = (id: string, version: number) => request<Procedure>(`${one(id)}/version`, { version });
export const remove = (id: string) => request<{ deleted: string }>(`${one(id)}/delete`, {});
export const run = (id: string, inputs: Record<string, unknown>, mode: 'run' | 'rehearse') => request<Run>(`${one(id)}/run`, { inputs, mode });
export const resume = (runId: string, answer?: string) => request<Run>(`/runs/${encodeURIComponent(runId)}/resume`, answer === undefined ? {} : { answer });
export const allowRun = (runId: string, allow: boolean | 'task') => request<Run>(`/runs/${encodeURIComponent(runId)}/resume`, { allow });
export const loadRun = (runId: string) => request<Run>(`/runs/${encodeURIComponent(runId)}`);
export const compile = (body: { cases?: string[]; scan?: boolean; read_pages?: boolean }) =>
  request<{ compiled: { id: string; name: string }[]; not_compiled?: { last: string; times: number; why: string; said?: Phrase }[]; scanned?: { turns: number; added: number; cut: number } }>('/compile', body);
