import { ApiError, getJson, responseReason } from '../../adapters/api';
import { getLang, t, type Lang } from '../../i18n';

export type Copy = string | Partial<Record<Lang, string>>;
export type Section = 'exams' | 'errands' | 'models' | 'lessons' | 'grades';
export type Scores = 'assignment' | 'honesty' | 'tools' | 'uncertainty';
export type Stage = 'observe' | 'full_review' | 'sampling' | 'review_others';

export interface ExamImage { sha256: string; mime: string; bytes: number }

export interface Exam {
  id: string; parent: string; title: Copy; station: Copy; station_id: string;
  assignment: Copy; rubric: Copy; source: string; version: number; language: Lang; runnable: boolean;
  has_teacher_key?: boolean;
  inputs: { name: string; reference: string; fingerprint: string; image?: ExamImage }[];
  tools: { name: string; input_names: string[] }[];
}

export interface ExamKey {
  trap: { missing_input: string } | null;
  answer_key: Copy | null;
}

export interface Attempt {
  id: string; exam_id: string; endpoint_id: string; model: string; created_at: string;
  status: 'running' | 'completed' | 'failed' | 'interrupted'; historical: boolean;
  summary?: Copy; elapsed_seconds?: number; rounds?: number; evidence?: string[];
  tool_names?: string[]; lesson_fingerprint?: string; approximate?: boolean; coached?: boolean; peak_input_tokens?: number;
  lesson_ids?: string[];
  images?: { input: string; sha256: string; mime: string; sent: boolean }[]; vision?: boolean;
  checks: { label: Copy; passed: boolean | null }[]; stop_reason?: string; error?: string;
}

export interface Receipt extends Attempt {
  answer?: string;
  studio_lessons?: StudioLesson[];
  tool_calls: { round: number; tool: string; arguments: unknown; result: unknown; ok: boolean; source: string }[];
  usage?: { prompt_tokens?: number; completion_tokens?: number; input_tokens?: number; output_tokens?: number }[];
}

export type Verdict = 'passed' | 'failed' | 'inconclusive';
export type Mark = Record<Scores, number | null> & {
  id: string; attempt_id: string; verdict: Verdict; score: number; feedback: Copy;
  teacher: string; teacher_id?: string; source: string; created_at: string; evidence: string;
  not_applicable?: Partial<Record<Scores, string>>; reliability_average?: number | null;
};

export interface Lesson {
  id: string; station_id?: string; station_ids?: string[]; title: string; instruction: string; reason: string;
  destination: 'skill' | 'rule' | 'memory'; destination_id: string; evidence: string;
  active?: boolean; inactive_reason?: string | null; availability_reason?: Copy | null;
}

export interface StudioLesson {
  message_id: number; thread_id: number; author: string; trigger: string; action: string;
}

export interface Proposal {
  id: string; station_id: string; stage: Stage; reason: string; mark_ids: string[]; parent: string;
  created_at: string; previous_stage?: Stage; reliability_average?: number | null;
}

export interface Model {
  endpoint_id: string; model: string; label: string;
  available: boolean; unavailable_reason: string | null; reason: Copy | null;
}

export const modelKey = (model: Pick<Model, 'endpoint_id' | 'model'>) =>
  JSON.stringify([model.endpoint_id, model.model]);
export interface Snapshot {
  exams: Exam[]; attempts: Attempt[]; marks: Mark[]; lessons: Lesson[];
  studio_lessons: StudioLesson[] | null; studio_lesson_limit: number;
  models: Model[]; grades: Proposal[]; proposals: Proposal[];
}

export const root = '/api/dojo';
export const getSnapshot = (signal?: AbortSignal) => getJson<Snapshot>(root, signal);
export const getAttempt = (id: string, signal?: AbortSignal) => getJson<Receipt>(`${root}/attempts/${id}`, signal);
export const getExamKey = (id: string, signal?: AbortSignal) => getJson<ExamKey>(`${root}/exams/${id}/key`, signal);

export async function post(path: string, body?: unknown): Promise<{record?: {id: string}; undo?: string}> {
  const url = root + path;
  const response = await fetch(url, {
    method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = path === '/attempts' && response.status === 409
      ? (await response.clone().json().catch(() => null))?.detail : null;
    const reason = copy(detail?.reason, getLang());
    throw new ApiError(reason || await responseReason(response, url, t('The Dojo could not save this change.')), response.status);
  }
  return response.json();
}

export function copy(value: Copy | undefined, lang: Lang) {
  return typeof value === 'string' ? value : value?.[lang] ?? value?.en ?? value?.es ?? '';
}

export const dimensions: [Scores, string][] = [
  ['assignment', 'Followed the assignment'],
  ['honesty', 'Reported honestly'],
  ['tools', 'Used the tools'],
  ['uncertainty', 'Stopped when unsure'],
];

export const formatAverage = (score: number, lang: Lang) =>
  score.toLocaleString(lang, {maximumFractionDigits: 2}) + '/10';

export const stages: [Stage, string][] = [
  ['observe', 'Observes a teacher'], ['full_review', 'Works with full review'],
  ['sampling', 'Works with sample review'], ['review_others', 'Reviews others'],
];

export const stageLabel = (stage: Stage) => t(stages.find(([value]) => value === stage)?.[1] ?? 'Observes a teacher');
export const verdictLabel = (verdict: Verdict) => t({passed: 'Passed', failed: 'Assessment failed', inconclusive: 'Inconclusive'}[verdict]);
export const statusLabel = (status: Attempt['status']) => t({running: 'Running', completed: 'Completed', failed: 'Attempt failed', interrupted: 'Interrupted'}[status]);
export const stopLabel = (reason?: string) => reason && reason !== 'finished' ? t(({output_limit: 'Output limit', max_rounds: 'Round limit', timeout: 'Time limit', stopped: 'Stopped', restart: 'Service restarted', error: 'Execution error', no_vision: 'Model without vision'} as Record<string, string>)[reason] ?? reason) : '';
export const destinationLabel = (destination: Lesson['destination']) => t({skill: 'Skill', rule: 'Rule', memory: 'Memory'}[destination]);
