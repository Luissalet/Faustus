import { ApiError, asArray, getJson } from './api';
import { vramBlockedFrom, type VramBlocked } from './vramAdmission';
import { t } from '../i18n';
import { blindReviewFrom, checksFrom, countsFrom, type BlindReview, type CheckCounts, type CitationCheck } from '../lib/researchVerdicts';

/**
 * Deep Research reports (routes/research): the library of finished reports,
 * their detail (summary + sources), exports, and the "discuss" spin-off
 * that seeds a chat with the report.
 */

export interface ResearchItem {
  id: string;
  query: string;
  category: string;
  sourceCount: number;
  status: string;
  duration: string;
  rounds: string;
  startedAt: number;
  completedAt: number;
  archived: boolean;
  thumbnail: string | null;
}

export interface ResearchSource {
  appId?: string;
  sourceId?: string;
  excerpt?: boolean;
  title: string;
  url: string;
  /** WEB-02: set when this source's content already arrived this run under
   *  a different URL — the URL it duplicates (`src/deep_research.py::
   *  _stamp_duplicate`). Undefined, not a fetch failure: most sources are
   *  not duplicates. Requires the backend passthrough described in this
   *  lote's report ("Cambios necesarios en ficheros ajenos") — absent
   *  until then, never guessed at. */
  duplicateOf?: string;
  /** WEB-02: true when the response's own cache headers say this page is
   *  stale (`src/outbound_fetch.py::staleness_from_headers`). Undefined
   *  means "no signal", not "fresh" — same passthrough dependency as above. */
  stale?: boolean;
  ageDays?: number;
  /** What kind of site this is (`src/source_authority.py`): gov, edu, docs, paper, code, forum, blog, shop... Undefined when unknown. */
  sourceType?: string;
  /** True only on a strong host signal (government, university, intergovernmental, vendor docs). Undefined is not "unofficial", it is "no signal". */
  official?: boolean;
  /** "Look at the page": the evidence of this source was read from a screenshot of it by the
   *  vision model (`captureModel`), not extracted as text. Undefined for ordinary sources. */
  fromCapture?: boolean;
  captureModel?: string;
  /** §144's citation checking pass (`src.research_citations.check_claims`,
   *  attached per source by `src.research_handler._attach_citation_verdicts`):
   *  whether the sentences citing this source actually check out against it.
   *  Undefined when unchecked (blind review off, or no checkable figure ever
   *  cited it) — never guessed. */
  citationVerdict?: 'supported' | 'not_supported' | 'unverifiable';
  /** OBJ-25: how many sentences citing this source checked out, did not, or
   *  could not be checked — reports saved before it carry only the word above. */
  citationCounts?: CheckCounts;
  /** OBJ-25: those sentences with the checker's reason, worst first (capped server-side). */
  citationChecks?: CitationCheck[];
}

function sourceFrom(s: Record<string, unknown>): ResearchSource {
  const verdict = typeof s.citation_verdict === 'string' ? s.citation_verdict : '';
  const checks = checksFrom(s.citation_checks);
  return {
    appId: typeof s.app_id === 'string' ? s.app_id : undefined,
    sourceId: typeof s.source_id === 'string' ? s.source_id : undefined,
    excerpt: s.excerpt === true,
    title: String(s.title ?? s.url ?? ''),
    url: typeof s.url === 'string' ? s.url : '',
    duplicateOf: typeof s.duplicate_of === 'string' && s.duplicate_of ? s.duplicate_of : undefined,
    stale: typeof s.stale === 'boolean' ? s.stale : undefined,
    ageDays: typeof s.age_days === 'number' ? s.age_days : undefined,
    sourceType: typeof s.source_type === 'string' && s.source_type && s.source_type !== 'unknown' ? s.source_type : undefined,
    official: s.official === true ? true : undefined,
    fromCapture: s.from_capture === true ? true : undefined,
    captureModel: s.from_capture === true && typeof s.capture_model === 'string' && s.capture_model ? s.capture_model : undefined,
    citationVerdict: verdict === 'supported' || verdict === 'not_supported' || verdict === 'unverifiable' ? verdict : undefined,
    citationCounts: countsFrom(s.citation_check_counts),
    citationChecks: checks.length ? checks : undefined,
  };
}

export interface ResearchDetail {
  summary: string;
  report: string;
  sources: ResearchSource[];
  stats: Record<string, string>;
  /** §144's blind review; null when it never ran for this report. */
  blindReview: BlindReview | null;
}

export type ResearchSort = 'recent' | 'oldest' | 'most-sources' | 'alpha';

function itemFrom(raw: Record<string, unknown>): ResearchItem {
  return {
    id: String(raw.id ?? ''),
    query: String(raw.query ?? ''),
    category: String(raw.category ?? ''),
    sourceCount: Number(raw.source_count) || 0,
    status: String(raw.status ?? 'done'),
    duration: String(raw.duration ?? ''),
    rounds: String(raw.rounds ?? ''),
    startedAt: Number(raw.started_at) || 0,
    completedAt: Number(raw.completed_at) || 0,
    archived: Boolean(raw.archived),
    thumbnail: typeof raw.thumbnail === 'string' && raw.thumbnail ? raw.thumbnail : null,
  };
}

export async function loadResearchLibrary(query: { search?: string; sort?: ResearchSort; archived?: boolean; limit?: number } = {}, signal?: AbortSignal): Promise<{ items: ResearchItem[]; total: number }> {
  const q = new URLSearchParams();
  if (query.search) q.set('search', query.search);
  q.set('sort', query.sort ?? 'recent');
  q.set('limit', String(query.limit ?? 50));
  if (query.archived) q.set('archived', 'true');
  const raw = await getJson<Record<string, unknown>>(`/api/research/library?${q}`, signal);
  return { items: asArray<Record<string, unknown>>(raw, 'research').map(itemFrom), total: typeof raw.total === 'number' ? raw.total : 0 };
}

export async function researchDetail(id: string): Promise<ResearchDetail> {
  const raw = await getJson<Record<string, unknown>>(`/api/research/detail/${encodeURIComponent(id)}`);
  const sources = asArray<Record<string, unknown>>(raw, 'sources').map(sourceFrom);
  const stats: Record<string, string> = {};
  if (raw.stats && typeof raw.stats === 'object') for (const [k, v] of Object.entries(raw.stats as Record<string, unknown>)) stats[k] = String(v ?? '');
  return {
    summary: String(raw.summary ?? raw.report_summary ?? ''),
    report: String(raw.result ?? raw.raw_report ?? ''),
    sources,
    stats,
    blindReview: blindReviewFrom(raw.blind_review),
  };
}

async function post(path: string, body?: Record<string, unknown>): Promise<Record<string, unknown>> {
  const init: RequestInit = { method: 'POST', credentials: 'same-origin' };
  if (body) {
    init.headers = { 'Content-Type': 'application/json' };
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  if (!res.ok) {
    let detail = '';
    try {
      detail = String(((await res.json()) as { detail?: unknown }).detail ?? '');
    } catch {
      /* not json */
    }
    throw new ApiError(detail || `${path} responded ${res.status}`, res.status);
  }
  try {
    return (await res.json()) as Record<string, unknown>;
  } catch {
    return {};
  }
}

export async function setResearchArchived(id: string, archived: boolean): Promise<void> {
  await post(`/api/research/${encodeURIComponent(id)}/archive?archived=${archived ? 'true' : 'false'}`);
}

export async function deleteResearch(id: string): Promise<void> {
  const res = await fetch(`/api/research/${encodeURIComponent(id)}`, { method: 'DELETE', credentials: 'same-origin' });
  if (!res.ok) throw new ApiError(t('The report could not be deleted'), res.status);
}

/** A new chat seeded with the report and its sources. Returns the session id. */
export async function discussResearch(id: string): Promise<{ sessionId: string; name: string }> {
  const out = await post(`/api/research/spinoff/${encodeURIComponent(id)}`);
  return { sessionId: String(out.session_id ?? ''), name: String(out.name ?? '') };
}

export const reportUrl = (id: string) => `/api/research/report/${encodeURIComponent(id)}`;
export const exportUrl = (id: string, format: string) => `/api/research/export/${encodeURIComponent(id)}?format=${encodeURIComponent(format)}`;

export async function exportFormats(): Promise<string[]> {
  try {
    const raw = await getJson<{ formats?: unknown }>('/api/research/export-formats');
    return asArray<unknown>(raw.formats).map(String);
  } catch {
    return ['md'];
  }
}

/* ── Running research from the Research screen ── */

export interface ResearchSettings {
  dataScope?: 'web' | 'connected';
  sourceIds?: string[];
  sourceFilters?: Record<string, Record<string, string>>;
  clarification?: string;
  maxRounds: number;
  /** Minutes the rounds may take before the report is written; 0 = let the server size it for the model. */
  maxMinutes?: number;
  category: string;
  searchProvider: string;
  endpointId: string;
  model: string;
  /** How hard the model thinks: '' (auto = the research default, the
   *  strongest level) | off | low | medium | high | max. */
  effort?: string;
}

/** RES-01: one node of the brief's schema (`self.subquestions`) and how
 *  much of it the evidence gathered so far actually addresses — deterministic,
 *  no model call (`src/deep_research.py::_coverage_snapshot`). */
export interface CoverageNode {
  index: number;
  question: string;
  status: 'pending' | 'insufficient' | 'covered';
  matchedSources: number;
}

export interface ResearchProgress {
  plan?: string;
  timeline?: ConnectedEvent[];
  model?: string;
  phase: string;
  round?: number;
  queries?: number;
  totalSources?: number;
  totalFindings?: number;
  message?: string;
  status?: string;
  /** Set while the loader is waiting for someone to free VRAM (`phase: vram_blocked`). */
  vram?: VramBlocked;
  /** RES-01: present on `analyzing` progress events — the coverage map as
   *  of that round's evidence. Empty until the brief has been broken into
   *  subquestions (a short, single-topic query never gets one — nothing is
   *  missing there either). */
  coverage: CoverageNode[];
}

export interface ResearchResult {
  connectedProgress?: ResearchProgress;
  result: string;
  sources: ResearchSource[];
  findings: string[];
  category: string;
  /** Set when this run was launched by Resume — the interrupted run it
   *  picked up from, and what it kept from that run's checkpoint. */
  resumedFrom?: string;
  resumedKept?: ResearchCheckpoint;
  /** What the run recorded about itself: rounds, URLs, pruning, confidence,
   *  why it stopped, how much is cited. Keys as the server names them. */
  stats?: Record<string, string>;
  /** §144's blind review; null when it never ran for this report. */
  blindReview: BlindReview | null;
}

async function postJson(path: string, body: unknown): Promise<Record<string, unknown>> {
  const res = await fetch(path, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (!res.ok) {
    let detail = '';
    try {
      detail = String(((await res.json()) as { detail?: unknown }).detail ?? '');
    } catch {
      /* not json */
    }
    throw new ApiError(detail || `${path} responded ${res.status}`, res.status);
  }
  return (await res.json()) as Record<string, unknown>;
}

export async function startResearch(query: string, s: ResearchSettings): Promise<string> {
  const body: Record<string, unknown> = { query, max_rounds: s.maxRounds };
  if (s.dataScope === 'connected') Object.assign(body, { data_scope: 'connected', source_ids: s.sourceIds ?? [], source_filters: s.sourceFilters ?? {}, clarification: s.clarification ?? '' });
  if (s.maxMinutes && s.maxMinutes > 0) body.max_time = Math.round(s.maxMinutes * 60);
  if (s.category) body.category = s.category;
  if (s.searchProvider) body.search_provider = s.searchProvider;
  if (s.endpointId) body.endpoint_id = s.endpointId;
  if (s.model) body.model = s.model;
  if (s.effort) body.effort = s.effort;
  const out = await postJson('/api/research/start', body);
  return String(out.session_id ?? '');
}

export async function cancelResearch(id: string): Promise<void> {
  await post(`/api/research/cancel/${encodeURIComponent(id)}`);
}

function coverageNodeFrom(raw: unknown): CoverageNode | null {
  if (!raw || typeof raw !== 'object') return null;
  const row = raw as Record<string, unknown>;
  const status = row.status;
  if (status !== 'pending' && status !== 'insufficient' && status !== 'covered') return null;
  return {
    index: typeof row.index === 'number' ? row.index : 0,
    question: String(row.question ?? ''),
    status,
    matchedSources: typeof row.matched_sources === 'number' ? row.matched_sources : 0,
  };
}

function progressFrom(raw: Record<string, unknown>): ResearchProgress {
  return {
    plan: typeof raw.plan === 'string' ? raw.plan : undefined,
    timeline: Array.isArray(raw.timeline) ? raw.timeline.map(connectedEventFrom).filter((e): e is ConnectedEvent => e !== null) : undefined,
    model: typeof raw.model === 'string' ? raw.model : undefined,
    phase: String(raw.phase ?? ''),
    round: typeof raw.round === 'number' ? raw.round : undefined,
    queries: typeof raw.queries === 'number' ? raw.queries : undefined,
    totalSources: typeof raw.total_sources === 'number' ? raw.total_sources : undefined,
    totalFindings: typeof raw.total_findings === 'number' ? raw.total_findings : undefined,
    message: typeof raw.message === 'string' ? raw.message : undefined,
    status: typeof raw.status === 'string' ? raw.status : undefined,
    vram: vramBlockedFrom(raw),
    coverage: Array.isArray(raw.coverage) ? raw.coverage.map(coverageNodeFrom).filter((n): n is CoverageNode => n !== null) : [],
  };
}

/** What an interrupted run's marker has confirmed so far — round loop's
 *  findings and any final-report parts already written. Only ever the
 *  counts (the checkpoint itself, findings included, is server-side only —
 *  /resume reads it directly from the marker). */
export interface ResearchCheckpoint {
  roundsDone: number;
  sources: number;
  reportParts: number;
}

export interface ActiveResearch {
  id: string;
  query: string;
  progress: ResearchProgress;
  startedAt: number;
  /** "running", or "interrupted" for a run a server restart killed. */
  status: string;
  error: string;
  /** The category the run was started with, so a Retry keeps it. */
  category: string;
  /** Set only for an interrupted run that has something to resume from —
   *  the screen offers "Resume" only then. */
  checkpoint?: ResearchCheckpoint;
}

function checkpointFrom(raw: unknown): ResearchCheckpoint | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const c = raw as Record<string, unknown>;
  return { roundsDone: Number(c.rounds_done) || 0, sources: Number(c.sources) || 0, reportParts: Number(c.report_parts) || 0 };
}

export async function activeResearch(signal?: AbortSignal): Promise<ActiveResearch[]> {
  const raw = await getJson<{ active?: Record<string, unknown>[] }>('/api/research/active', signal);
  return (raw.active ?? []).map((a) => ({
    id: String(a.session_id ?? ''),
    query: String(a.query ?? ''),
    progress: progressFrom((a.progress && typeof a.progress === 'object' ? a.progress : {}) as Record<string, unknown>),
    startedAt: Number(a.started_at) || 0,
    status: String(a.status ?? 'running'),
    error: typeof a.error === 'string' ? a.error : '',
    category: typeof a.category === 'string' ? a.category : '',
    checkpoint: checkpointFrom(a.checkpoint),
  }));
}

/** Forget an interrupted run once its card has been shown. */
export async function dismissResearch(id: string): Promise<void> {
  try {
    await post(`/api/research/${encodeURIComponent(id)}/dismiss`);
  } catch {
    /* the marker stays; it is dismissed on the next visit */
  }
}

export interface ResumedResearch {
  sessionId: string;
  query: string;
  resumedFrom: string;
  resumedKept: ResearchCheckpoint;
}

/** Resume an interrupted run from its last confirmed checkpoint: a NEW
 *  session seeded with the rounds/sources/report parts already done.
 *  Throws (ApiError, 409) when the marker carries no checkpoint yet. */
export async function resumeResearch(id: string): Promise<ResumedResearch> {
  const out = await post(`/api/research/${encodeURIComponent(id)}/resume`);
  return {
    sessionId: String(out.session_id ?? ''),
    query: String(out.query ?? ''),
    resumedFrom: String(out.resumed_from ?? ''),
    resumedKept: checkpointFrom(out.resumed_kept) ?? { roundsDone: 0, sources: 0, reportParts: 0 },
  };
}

/** A short outage (the server restarting) is not a failed research. */
const POLL_NETWORK_RETRIES = 20;

export async function researchStatus(id: string, signal?: AbortSignal): Promise<{ status: string; progress: ResearchProgress }> {
  const raw = await getJson<Record<string, unknown>>(`/api/research/status/${encodeURIComponent(id)}`, signal);
  return { status: String(raw.status ?? ''), progress: progressFrom((raw.progress && typeof raw.progress === 'object' ? raw.progress : {}) as Record<string, unknown>) };
}

/**
 * Follows a running job over SSE. Calls `onProgress` for every event and
 * resolves with the final status ("done", "error", "cancelled"…). Falls back
 * to polling when the stream cannot be opened.
 */
export function followResearch(id: string, onProgress: (p: ResearchProgress) => void, signal?: AbortSignal): Promise<string> {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (status: string) => {
      if (settled) return;
      settled = true;
      resolve(status);
    };
    let source: EventSource | null = null;
    try {
      source = new EventSource(`/api/research/stream/${encodeURIComponent(id)}`);
    } catch {
      source = null;
    }
    const poll = async () => {
      let outages = 0;
      while (!settled && !signal?.aborted) {
        try {
          const s = await researchStatus(id, signal);
          outages = 0;
          onProgress(s.progress);
          if (s.status && s.status !== 'running') return finish(s.status);
        } catch (err) {
          if (signal?.aborted) return finish('aborted');
          // A 404 is an answer (the run is gone); a network error is the
          // server being away, which a restart explains for a minute or so.
          if (err instanceof ApiError || ++outages > POLL_NETWORK_RETRIES) return finish('error');
        }
        await new Promise((r) => window.setTimeout(r, 3000));
      }
    };
    if (!source) {
      void poll();
      return;
    }
    source.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data) as Record<string, unknown>;
        const p = progressFrom(data);
        if (typeof data.error === 'string' && data.error) onProgress({ ...p, phase: 'error', message: data.error });
        else onProgress(p);
        if (data.status === 'not_found') {
          source?.close();
          finish('error');
        } else if (p.status && p.status !== 'running') {
          source?.close();
          finish(p.status);
        }
      } catch {
        /* keep listening */
      }
    };
    source.onerror = () => {
      source?.close();
      void poll();
    };
    signal?.addEventListener('abort', () => {
      source?.close();
      finish('aborted');
    });
  });
}

function resultFrom(raw: Record<string, unknown>): ResearchResult {
  const resumedFrom = typeof raw.resumed_from === 'string' && raw.resumed_from ? raw.resumed_from : undefined;
  return {
    connectedProgress: raw.connected_progress && typeof raw.connected_progress === 'object' ? progressFrom(raw.connected_progress as Record<string, unknown>) : undefined,
    result: String(raw.result ?? ''),
    sources: asArray<Record<string, unknown>>(raw, 'sources').map(sourceFrom),
    findings: asArray<unknown>(raw, 'raw_findings').map((f) => (typeof f === 'string' ? f : String((f as { text?: unknown })?.text ?? ''))).filter(Boolean),
    category: String(raw.category ?? ''),
    resumedFrom,
    resumedKept: resumedFrom ? checkpointFrom(raw.resumed_kept) : undefined,
    stats: statsFrom(raw.stats),
    blindReview: blindReviewFrom(raw.blind_review),
  };
}

export interface ConnectedEvent { id: number; at: number; source: string; source_name?: string; app_id?: string; query: string; lane: string; status: string; count: number; message: string; tool: string }
function connectedEventFrom(raw: unknown): ConnectedEvent | null {
  if (!raw || typeof raw !== 'object') return null;
  const e = raw as Record<string, unknown>;
  if (typeof e.at !== 'number' || !Number.isFinite(new Date(e.at * 1000).getTime()) || typeof e.source !== 'string') return null;
  if (e.status !== 'running' && e.status !== 'done' && e.status !== 'error') return null;
  return { id: Number(e.id) || 0, at: e.at, source: e.source, source_name: typeof e.source_name === 'string' ? e.source_name : undefined,
    ...(typeof e.app_id === 'string' && e.app_id ? { app_id: e.app_id } : {}),
    query: String(e.query ?? ''), lane: String(e.lane ?? ''), status: e.status, count: Number(e.count) || 0, message: String(e.message ?? ''), tool: String(e.tool ?? '') };
}
export interface ConnectedSource { id: string; name: string; lanes: string[]; filters: string[]; app_id: string; tools: string[] }
export async function connectedSources(): Promise<ConnectedSource[]> {
  const raw = await getJson<{ sources: ConnectedSource[] }>('/api/research/connected-sources');
  return raw.sources;
}
export async function connectedPlan(query: string, sourceIds: string[], settings?: ResearchSettings): Promise<{ plan: string[]; clarification: string }> {
  return await postJson('/api/research/connected-plan', { query, source_ids: sourceIds, source_filters: settings?.sourceFilters ?? {}, clarification: settings?.clarification ?? '', endpoint_id: settings?.endpointId || undefined, model: settings?.model || undefined }) as unknown as { plan: string[]; clarification: string };
}
export async function openResearchSource(id: string, url: string): Promise<string> {
  const out = await postJson(`/api/research/${encodeURIComponent(id)}/open-source`, { url });
  return String(out.session_id ?? '');
}

function statsFrom(raw: unknown): Record<string, string> | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) if (v !== null && v !== undefined && v !== '') out[k] = String(v);
  return Object.keys(out).length ? out : undefined;
}

/** The finished report of a job this browser started (or any saved one, via peek). */
export async function researchResult(id: string): Promise<ResearchResult> {
  try {
    return resultFrom(await post(`/api/research/result/${encodeURIComponent(id)}`));
  } catch {
    return resultFrom(await post(`/api/research/result-peek/${encodeURIComponent(id)}`));
  }
}

export interface SearchProvider {
  id: string;
  label: string;
  available: boolean;
}

export async function searchProviders(signal?: AbortSignal): Promise<SearchProvider[]> {
  try {
    const raw = await getJson<unknown>('/api/search/providers', signal);
    return asArray<Record<string, unknown>>(raw).map((p) => ({ id: String(p.id ?? ''), label: String(p.label ?? p.id ?? ''), available: p.available !== false }));
  } catch {
    return [];
  }
}

export interface ResearchFit {
  tier: string;
  note: string;
  vramGb: number | null;
  ramGb: number | null;
  gpuName: string;
  changes: { key: string; from: unknown; to: unknown }[];
  alreadyApplied: boolean;
  blockers: { key: string; text: string; fixLabel: string; hasFix: boolean }[];
}

/** The profile the server recommends for this machine (the `/research-fit` command of the previous interface). */
export async function researchFit(signal?: AbortSignal): Promise<ResearchFit> {
  const raw = await getJson<Record<string, unknown>>('/api/research/preset', signal);
  return {
    tier: String(raw.tier ?? ''),
    note: String(raw.note ?? ''),
    vramGb: typeof raw.vram_gb === 'number' ? raw.vram_gb : null,
    ramGb: typeof raw.ram_gb === 'number' ? raw.ram_gb : null,
    gpuName: String(raw.gpu_name ?? ''),
    changes: asArray<Record<string, unknown>>(raw, 'changes').map((c) => ({ key: String(c.key ?? ''), from: c.from, to: c.to })),
    alreadyApplied: Boolean(raw.already_applied),
    blockers: asArray<Record<string, unknown>>(raw, 'blockers').map((b) => ({ key: String(b.key ?? ''), text: String(b.text ?? ''), fixLabel: String(b.fix_label ?? ''), hasFix: Boolean(b.fix) })),
  };
}

export async function applyResearchFit(includeFixes: boolean): Promise<{ tier: string; applied: string[] }> {
  const out = await postJson('/api/research/preset/apply', { include_fixes: includeFixes });
  const written = out.written && typeof out.written === 'object' ? Object.keys(out.written as Record<string, unknown>) : asArray<unknown>(out, 'written').map(String);
  return { tier: String(out.tier ?? ''), applied: written };
}

export const CATEGORIES: { value: string; label: string }[] = [
  { value: '', label: 'Auto' },
  { value: 'product', label: 'Product' },
  { value: 'comparison', label: 'Comparison' },
  { value: 'howto', label: 'How-to' },
  { value: 'factcheck', label: 'Fact-check' },
];

/** The shape of a report by its name in the interface, not its id. */
export const categoryLabel = (value: string): string => t(CATEGORIES.find((c) => c.value === value)?.label ?? value);

/** What the progress means, as one line. */
export function phaseLabel(p: ResearchProgress | null, maxRounds: number): string {
  if (!p || !p.phase) return t('Starting…');
  const round = p.round ? (maxRounds ? t('Round {n} of {m}: ', { n: p.round, m: maxRounds }) : t('Round {n}: ', { n: p.round })) : '';
  switch (p.phase) {
    case 'probing':
      return t('Probing the model…');
    case 'loading_model':
      // A local model that is not resident is read off disk first. This can
      // take minutes for a big one, and the wait is the honest thing to show.
      return t('Loading the model into memory…');
    case 'vram_blocked':
      return t('No room in VRAM — waiting for you to choose what to unload');
    case 'unloading_model':
      return t('Unloading models to make room…');
    case 'planning':
      return t('Planning the research…');
    case 'searching':
      return `${round}${t('Searching ({n} queries)', { n: p.queries ?? 0 })}`;
    case 'reading':
      return `${round}${t('Reading {n} sources', { n: p.totalSources ?? 0 })}`;
    case 'analyzing':
      return `${round}${t('Analysing {n} findings', { n: p.totalFindings ?? 0 })}`;
    case 'writing':
      // RES-04: a long brief writes its report a few sections at a time
      // (`_final_report_in_parts`) and stamps which ones on `message`
      // ("Writing sections 5-8 of 22 (part 2 of 3)") — the live, per-part
      // detail behind a generic "Writing the report" line, shown whenever
      // the server sent it instead of always collapsing to the fallback.
      return p.message || t('Writing the report — {n} sources', { n: p.totalSources ?? 0 });
    case 'error':
    case 'warning':
      return p.message || p.phase;
    default:
      return p.phase;
  }
}

/* ── Podcast (src/research_podcast.py) ─────────────────────────────────── */

export interface PodcastLine {
  speaker: 'A' | 'B';
  text: string;
}

export interface PodcastState {
  status: 'none' | 'running' | 'done' | 'failed';
  phase: string;
  linesDone: number;
  linesTotal: number;
  chunksDone: number;
  chunksTotal: number;
  script: PodcastLine[];
  warnings: string[];
  error: string;
  audioUrl: string | null;
  downloadUrl: string | null;
  transcriptUrl: string | null;
  durationS: number;
  voices: { A: string; B: string } | null;
}

function podcastFrom(raw: Record<string, unknown>): PodcastState {
  const progress = (raw.progress && typeof raw.progress === 'object' ? raw.progress : {}) as Record<string, unknown>;
  const pod = (raw.podcast && typeof raw.podcast === 'object' ? raw.podcast : {}) as Record<string, unknown>;
  const status = String(raw.status ?? 'none');
  const voices = pod.voices && typeof pod.voices === 'object' ? (pod.voices as Record<string, unknown>) : null;
  const str = (v: unknown) => (typeof v === 'string' && v ? v : null);
  return {
    status: (['none', 'running', 'done', 'failed'].includes(status) ? status : 'failed') as PodcastState['status'],
    phase: String(progress.phase ?? ''),
    linesDone: Number(progress.lines_done) || 0,
    linesTotal: Number(progress.lines_total) || 0,
    chunksDone: Number(progress.chunks_done) || 0,
    chunksTotal: Number(progress.chunks_total) || 0,
    script: asArray<Record<string, unknown>>(raw, 'script')
      .map((l) => ({ speaker: (l.speaker === 'B' ? 'B' : 'A') as 'A' | 'B', text: String(l.text ?? '') }))
      .filter((l) => l.text),
    warnings: asArray<unknown>(raw, 'warnings').map(String),
    error: String(raw.error ?? ''),
    audioUrl: str(raw.audio_url),
    downloadUrl: str(raw.download_url),
    transcriptUrl: str(raw.transcript_url),
    durationS: Number(pod.duration_s) || 0,
    voices: voices ? { A: String(voices.A ?? ''), B: String(voices.B ?? '') } : null,
  };
}

export async function podcastStatus(id: string, signal?: AbortSignal): Promise<PodcastState> {
  return podcastFrom(await getJson<Record<string, unknown>>(`/api/research/${encodeURIComponent(id)}/podcast`, signal));
}

/** This request's choices; empty fields keep the settings / automatic pick. */
export interface PodcastOptions {
  voiceA?: string;
  voiceB?: string;
  minutes?: number;
}

/** Start the podcast job. A 409 (already running) resolves to the live state. */
export async function startPodcast(id: string, opts: PodcastOptions = {}): Promise<PodcastState> {
  const body: Record<string, unknown> = {};
  if (opts.voiceA) body.voice_a = opts.voiceA;
  if (opts.voiceB) body.voice_b = opts.voiceB;
  if (opts.minutes) body.minutes = opts.minutes;
  try {
    return podcastFrom(await post(`/api/research/${encodeURIComponent(id)}/podcast`,
      Object.keys(body).length ? body : undefined));
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) return podcastStatus(id);
    throw err;
  }
}
