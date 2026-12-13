import { ApiError, getJson } from './api';

/**
 * Memoria (Brain): `/api/memory` (the facts store), `/api/memory-engine`
 * (outcome-scored learned rules) and `/api/prefs` (the two switches). The
 * same endpoints memory.js uses, in the same shapes.
 */

export const MEMORY_CATEGORIES = ['fact', 'identity', 'preference', 'contact', 'project', 'goal', 'task'] as const;
export type MemoryCategory = (typeof MEMORY_CATEGORIES)[number];

export const CATEGORY_LABEL: Record<string, string> = {
  fact: 'Fact',
  identity: 'Identity',
  preference: 'Preference',
  contact: 'Contact',
  project: 'Project',
  goal: 'Goal',
  task: 'Task',
};

/**
 * The lease of a fact about a moment (where they live, who they work for...):
 * `src/memory_leases.py`. A fact without a kind has none.
 */
export type LeaseState = 'none' | 'active' | 'expiring' | 'expired' | 'closed';

export interface MemoryLease {
  kind: string;
  state: LeaseState;
  /** Negative once it has expired. */
  daysLeft: number | null;
  /** Unix seconds. */
  leaseUntil: number | null;
  confirmedAt: number | null;
}

export interface Memory {
  id: string;
  text: string;
  category: string;
  source: string;
  timestamp: number;
  uses: number;
  pinned: boolean;
  sessionId: string | null;
  lease: MemoryLease | null;
}

const LEASE_STATES: readonly string[] = ['none', 'active', 'expiring', 'expired', 'closed'];

function leaseFrom(raw: unknown): MemoryLease | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const state = typeof r.state === 'string' && LEASE_STATES.includes(r.state) ? (r.state as LeaseState) : 'none';
  return {
    kind: typeof r.kind === 'string' ? r.kind : '',
    state,
    daysLeft: typeof r.days_left === 'number' ? r.days_left : null,
    leaseUntil: typeof r.lease_until === 'number' ? r.lease_until : null,
    confirmedAt: typeof r.confirmed_at === 'number' ? r.confirmed_at : null,
  };
}

function memoryFrom(raw: Record<string, unknown>): Memory {
  return {
    lease: leaseFrom(raw.lease),
    id: String(raw.id),
    text: typeof raw.text === 'string' ? raw.text : '',
    category: typeof raw.category === 'string' && raw.category ? raw.category : 'fact',
    source: typeof raw.source === 'string' ? raw.source : 'user',
    timestamp: typeof raw.timestamp === 'number' ? raw.timestamp : 0,
    uses: typeof raw.uses === 'number' ? raw.uses : 0,
    pinned: Boolean(raw.pinned),
    sessionId: typeof raw.session_id === 'string' ? raw.session_id : null,
  };
}

async function ok(response: Response, what: string): Promise<Response> {
  if (!response.ok) {
    let detail = '';
    try {
      const body = (await response.json()) as { detail?: unknown };
      if (typeof body.detail === 'string') detail = body.detail;
    } catch {
      /* not JSON */
    }
    throw new ApiError(detail || `${what} responded ${response.status}`, response.status);
  }
  return response;
}

function form(fields: Record<string, string | undefined>): FormData {
  const fd = new FormData();
  for (const [k, v] of Object.entries(fields)) if (v !== undefined) fd.append(k, v);
  return fd;
}

export async function listMemories(signal?: AbortSignal): Promise<Memory[]> {
  const data = await getJson<{ memory?: Record<string, unknown>[] }>('/api/memory', signal);
  return (data.memory ?? []).map(memoryFrom);
}

/** Returns false when the server said it already had that text. */
export async function addMemory(text: string, category: string, sessionId?: string | null): Promise<boolean> {
  // JSON, like memory.js: the route parses a JSON body first and only
  // falls back to a form when there is none (multipart gets a 422).
  const response = await ok(
    await fetch('/api/memory/add', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, category, source: 'user', session_id: sessionId ?? null }),
    }),
    'memory/add',
  );
  const data = (await response.json()) as { message?: string };
  return data.message !== 'Memory already exists';
}

export async function updateMemory(id: string, text: string, category?: string): Promise<void> {
  await ok(await fetch(`/api/memory/${encodeURIComponent(id)}`, { method: 'PUT', credentials: 'same-origin', body: form({ text, category }) }), 'memory/update');
}

export async function deleteMemory(id: string): Promise<void> {
  await ok(await fetch(`/api/memory/${encodeURIComponent(id)}`, { method: 'DELETE', credentials: 'same-origin' }), 'memory/delete');
}

/* ── facts with a lease (src/memory_leases.py) ──────────────────────────────
 * An expired fact still reaches the model, marked as possibly outdated, until
 * the owner renews it (it is still true) or forgets it. */

export const LEASE_KIND_LABEL: Record<string, string> = {
  location: 'Location',
  status: 'Status',
  job: 'Job',
  project: 'Project',
  preference: 'Preference',
};

export interface LeaseRow {
  id: string;
  text: string;
  category: string;
  kind: string;
  state: LeaseState;
  daysLeft: number | null;
  leaseUntil: number | null;
  confirmedAt: number | null;
  leaseDays: number | null;
  closedAt: number | null;
}

export interface LeaseReview {
  expired: LeaseRow[];
  expiring: LeaseRow[];
  closed: LeaseRow[];
  leaseDays: Record<string, number | null>;
  /** Older facts with no kind: how many, and how many the rules could place. */
  untyped: { total: number; typable: number };
}

export interface LeaseBackfillRow {
  id: string;
  text: string;
  kind: string;
  leaseDays: number | null;
  state: string;
  closes: string[];
}

export interface LeaseBackfill {
  applied: boolean;
  typed: number;
  leftUntyped: number;
  changes: LeaseBackfillRow[];
}

function leaseRowFrom(raw: Record<string, unknown>): LeaseRow {
  const lease = leaseFrom(raw) ?? { kind: '', state: 'none' as LeaseState, daysLeft: null, leaseUntil: null, confirmedAt: null };
  return {
    id: String(raw.id ?? ''),
    text: typeof raw.text === 'string' ? raw.text : '',
    category: typeof raw.category === 'string' ? raw.category : 'fact',
    kind: lease.kind,
    state: lease.state,
    daysLeft: lease.daysLeft,
    leaseUntil: lease.leaseUntil,
    confirmedAt: lease.confirmedAt,
    leaseDays: typeof raw.lease_days === 'number' ? raw.lease_days : null,
    closedAt: typeof raw.closed_at === 'number' ? raw.closed_at : null,
  };
}

export async function getLeaseReview(signal?: AbortSignal): Promise<LeaseReview> {
  const data = await getJson<{
    expired?: Record<string, unknown>[];
    expiring?: Record<string, unknown>[];
    closed?: Record<string, unknown>[];
    settings?: { lease_days?: Record<string, number | null> };
    untyped?: { total?: number; typable?: number };
  }>('/api/memory/leases', signal);
  return {
    expired: (data.expired ?? []).map(leaseRowFrom),
    expiring: (data.expiring ?? []).map(leaseRowFrom),
    closed: (data.closed ?? []).map(leaseRowFrom),
    leaseDays: data.settings?.lease_days ?? {},
    untyped: { total: Number(data.untyped?.total) || 0, typable: Number(data.untyped?.typable) || 0 },
  };
}

/** Give the facts from before leases a kind and a lease. A dry run (`apply` false)
 *  only lists what would change; nothing is written until `apply` is true. */
export async function backfillLeases(apply: boolean): Promise<LeaseBackfill> {
  const response = await ok(
    await fetch('/api/memory/leases/backfill', { method: 'POST', credentials: 'same-origin', body: form({ apply: apply ? 'true' : 'false' }) }),
    'memory/leases/backfill',
  );
  const data = (await response.json()) as { applied?: boolean; typed?: number; left_untyped?: number; changes?: Record<string, unknown>[] };
  return {
    applied: Boolean(data.applied),
    typed: Number(data.typed) || 0,
    leftUntyped: Number(data.left_untyped) || 0,
    changes: (data.changes ?? []).map((c) => ({
      id: String(c.id ?? ''),
      text: typeof c.text === 'string' ? c.text : '',
      kind: typeof c.kind === 'string' ? c.kind : '',
      leaseDays: typeof c.lease_days === 'number' ? c.lease_days : null,
      state: typeof c.state === 'string' ? c.state : '',
      closes: Array.isArray(c.closes) ? c.closes.map(String) : [],
    })),
  };
}

/** It is still true: restart the lease (the length of its kind unless `days`). */
export async function renewLease(id: string, days?: number): Promise<void> {
  await ok(
    await fetch(`/api/memory/leases/${encodeURIComponent(id)}/renew`, {
      method: 'POST',
      credentials: 'same-origin',
      body: form({ days: days === undefined ? undefined : String(days) }),
    }),
    'memory/leases/renew',
  );
}

/** It is no longer true: delete it. */
export async function forgetLease(id: string): Promise<void> {
  await ok(await fetch(`/api/memory/leases/${encodeURIComponent(id)}/forget`, { method: 'POST', credentials: 'same-origin' }), 'memory/leases/forget');
}

export async function pinMemory(id: string, pinned: boolean): Promise<void> {
  await ok(await fetch(`/api/memory/${encodeURIComponent(id)}/pin`, { method: 'POST', credentials: 'same-origin', body: form({ pinned: pinned ? 'true' : 'false' }) }), 'memory/pin');
}

export interface AuditResult {
  before: number;
  after: number;
  removed: number;
  alreadyTidy: boolean;
}

/** LLM dedupe/consolidate ("Tidy" in the previous interface). */
export async function auditMemories(sessionId?: string | null): Promise<AuditResult> {
  const response = await ok(await fetch('/api/memory/audit', { method: 'POST', credentials: 'same-origin', body: form({ session: sessionId ?? undefined }) }), 'memory/audit');
  const data = (await response.json()) as { before?: number; after?: number; removed?: number; already_tidy?: boolean };
  return { before: data.before ?? 0, after: data.after ?? 0, removed: data.removed ?? 0, alreadyTidy: Boolean(data.already_tidy) };
}

/** Suggestions from a conversation's history. */
export async function extractFromSession(sessionId: string): Promise<string[]> {
  const response = await ok(await fetch('/api/memory/extract', { method: 'POST', credentials: 'same-origin', body: form({ session: sessionId }) }), 'memory/extract');
  const data = (await response.json()) as { suggestions?: unknown[] };
  return (data.suggestions ?? []).map((s) => (typeof s === 'string' ? s : String((s as { text?: unknown })?.text ?? ''))).filter(Boolean);
}

export interface ImportSuggestion {
  text: string;
  category: string;
}

/** Suggestions from a file (PDF, TXT, MD…). */
export async function importFromFile(file: File, sessionId?: string | null): Promise<{ suggestions: ImportSuggestion[]; message: string | null }> {
  const fd = new FormData();
  fd.append('file', file);
  if (sessionId) fd.append('session', sessionId);
  const response = await ok(await fetch('/api/memory/import', { method: 'POST', credentials: 'same-origin', body: fd }), 'memory/import');
  const data = (await response.json()) as { suggestions?: unknown[]; message?: string };
  const suggestions = (data.suggestions ?? [])
    .map((s) => (typeof s === 'string' ? { text: s, category: 'fact' } : { text: String((s as { text?: unknown })?.text ?? ''), category: String((s as { category?: unknown })?.category ?? 'fact') }))
    .filter((s) => s.text);
  return { suggestions, message: typeof data.message === 'string' ? data.message : null };
}

export function exportMemories(memories: Memory[]): Blob {
  const payload = memories.map((m) => ({ id: m.id, text: m.text, category: m.category, source: m.source, timestamp: m.timestamp, pinned: m.pinned }));
  return new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
}

/* ── Preferences ────────────────────────────────────────────────────────── */

export async function getPref<T>(key: string, fallback: T): Promise<T> {
  try {
    const data = await getJson<{ value?: unknown }>(`/api/prefs/${encodeURIComponent(key)}`);
    return data.value === undefined || data.value === null ? fallback : (data.value as T);
  } catch {
    return fallback;
  }
}

export async function setPref(key: string, value: unknown): Promise<void> {
  await ok(
    await fetch(`/api/prefs/${encodeURIComponent(key)}`, { method: 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ value }) }),
    'prefs',
  );
}

/* ── Learned rules (memory engine) ──────────────────────────────────────── */

export const RULE_LEVELS = ['working', 'episodic', 'semantic', 'procedural'] as const;

export interface LearnedRule {
  id: string;
  text: string;
  level: string;
  category: string;
  trustClass: string;
  status: 'active' | 'anti_pattern' | 'deprecated' | string;
  maturity: string;
  effectiveScore: number;
  harmfulRatio: number;
  project: string;
  helpful: number;
  harmful: number;
  /** MEM-01: normal/sensitive/secret — never shown to another project or owner regardless. */
  sensitivity: 'normal' | 'sensitive' | 'secret' | string;
  /** MEM-01: confirmed/inferred/obsolete, COMPUTED by the server from status + trust_class —
   *  never stored, never set by this adapter. A refuted hypothesis reads obsolete forever;
   *  a human's own word is the only way something reads confirmed. */
  confidenceState: 'confirmed' | 'inferred' | 'obsolete' | string;
  /** Job C: always injected (pinned) or never injected (suppressed) regardless of score. */
  pinned: boolean;
  suppressed: boolean;
  /** `global` / `project:<id>` / `session:<id>` — engine._compute_scope. */
  scope: string;
  lastAccessed: string;
}

export interface RuleStats {
  total: number;
  active: number;
  antiPattern: number;
  deprecated: number;
  semanticLane: boolean;
}

function ruleFrom(raw: Record<string, unknown>): LearnedRule {
  const num = (v: unknown) => (Number.isFinite(Number(v)) ? Number(v) : 0);
  return {
    id: String(raw.id ?? ''),
    text: typeof raw.text === 'string' ? raw.text : '',
    level: typeof raw.level === 'string' && raw.level ? raw.level : 'semantic',
    category: typeof raw.category === 'string' ? raw.category : '',
    trustClass: typeof raw.trust_class === 'string' ? raw.trust_class : '',
    status: typeof raw.status === 'string' && raw.status ? raw.status : 'active',
    maturity: typeof raw.maturity === 'string' && raw.maturity ? raw.maturity : 'candidate',
    effectiveScore: num(raw.effective_score),
    harmfulRatio: num(raw.harmful_ratio),
    project: typeof raw.project === 'string' ? raw.project : '',
    helpful: num(raw.helpful_count),
    harmful: num(raw.harmful_count),
    sensitivity: typeof raw.sensitivity === 'string' && raw.sensitivity ? raw.sensitivity : 'normal',
    confidenceState: typeof raw.confidence_state === 'string' && raw.confidence_state ? raw.confidence_state : 'inferred',
    pinned: raw.pinned === true,
    suppressed: raw.suppressed === true,
    scope: typeof raw.scope === 'string' ? raw.scope : '',
    lastAccessed: typeof raw.last_accessed === 'string' ? raw.last_accessed : '',
  };
}

export async function listRules(signal?: AbortSignal): Promise<{ rules: LearnedRule[]; stats: RuleStats }> {
  const data = await getJson<{ items?: Record<string, unknown>[]; stats?: Record<string, unknown> }>('/api/memory-engine/items', signal);
  const s = data.stats ?? {};
  return {
    rules: (data.items ?? []).filter((r) => r && r.id != null).map(ruleFrom),
    stats: {
      total: Number(s.total ?? 0),
      active: Number(s.active ?? 0),
      antiPattern: Number(s.anti_pattern ?? 0),
      deprecated: Number(s.deprecated ?? 0),
      semanticLane: Boolean(s.semantic_lane),
    },
  };
}

export async function addRule(text: string, level: string, category = ''): Promise<LearnedRule> {
  const response = await ok(
    await fetch('/api/memory-engine/items', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text, level, category }) }),
    'memory-engine/items',
  );
  const data = (await response.json()) as { item?: Record<string, unknown> };
  return ruleFrom(data.item ?? {});
}

export async function ruleFeedback(id: string, kind: 'helpful' | 'harmful'): Promise<LearnedRule> {
  const response = await ok(
    await fetch(`/api/memory-engine/items/${encodeURIComponent(id)}/feedback`, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind }) }),
    'memory-engine/feedback',
  );
  const data = (await response.json()) as { item?: Record<string, unknown> };
  return ruleFrom(data.item ?? {});
}

/** A plain, physical delete — no tombstone. Kept as a distinct action from
 *  `forgetRule` below (MEM-01): this is for cleaning up junk, not for "no,
 *  and don't let this come back", which is what a person reaching for
 *  "olvidar/forget" on a genuinely wrong belief actually wants. */
export async function deleteRule(id: string): Promise<void> {
  await ok(await fetch(`/api/memory-engine/items/${encodeURIComponent(id)}`, { method: 'DELETE', credentials: 'same-origin' }), 'memory-engine/delete');
}

/** MEM-01: `DELETE .../forget` — like `deleteRule`, but leaves a tombstone
 *  so the same text cannot silently resurrect through a later reindex,
 *  import or consolidation pass. This is the human-facing "no, and don't
 *  bring this back" action; `deleteRule` stays available separately for
 *  plain cleanup (duplicates, junk) where a tombstone buys nothing. */
export async function forgetRule(id: string, reason?: string): Promise<void> {
  await ok(
    await fetch(`/api/memory-engine/items/${encodeURIComponent(id)}/forget`, {
      method: 'DELETE',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: reason || undefined }),
    }),
    'memory-engine/forget',
  );
}

/** Job C: replace an item's text — same tombstone-and-recreate guarantee as
 *  `forgetRule`, exposed here as "edit" since that is what the owner did. */
export async function editRuleText(id: string, text: string, reason?: string): Promise<LearnedRule> {
  const response = await ok(
    await fetch(`/api/memory-engine/items/${encodeURIComponent(id)}/correct`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, reason: reason || 'edited by owner' }),
    }),
    'memory-engine/correct',
  );
  const data = (await response.json()) as { item?: Record<string, unknown> };
  return ruleFrom(data.item ?? {});
}

/** Job C: pin — always injected regardless of score. */
export async function pinRule(id: string, pinned: boolean): Promise<LearnedRule> {
  const response = await ok(
    await fetch(`/api/memory-engine/items/${encodeURIComponent(id)}/pin`, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ pinned }) }),
    'memory-engine/pin',
  );
  const data = (await response.json()) as { item?: Record<string, unknown> };
  return ruleFrom(data.item ?? {});
}

/** Job C: suppress — never injected, without deleting or tombstoning it. */
export async function suppressRule(id: string, suppressed: boolean): Promise<LearnedRule> {
  const response = await ok(
    await fetch(`/api/memory-engine/items/${encodeURIComponent(id)}/suppress`, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ suppressed }) }),
    'memory-engine/suppress',
  );
  const data = (await response.json()) as { item?: Record<string, unknown> };
  return ruleFrom(data.item ?? {});
}

export interface CuratorReport {
  deduped: number;
  inverted: number;
  promoted: number;
  demoted: number;
  pruned: number;
  totalActive: number;
}

export async function curateRules(): Promise<CuratorReport> {
  const response = await ok(
    await fetch('/api/memory-engine/curate', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: '{}' }),
    'memory-engine/curate',
  );
  const data = (await response.json()) as { report?: Record<string, unknown> };
  const r = data.report ?? {};
  const n = (k: string) => Number(r[k] ?? 0) || 0;
  return { deduped: n('deduped'), inverted: n('inverted'), promoted: n('promoted'), demoted: n('demoted'), pruned: n('pruned'), totalActive: n('total_active') };
}

export interface PackPreview {
  factGroups: string[][];
  foldedCount: number;
  text: string;
  chars: number;
  budget: number;
  degraded: boolean;
  ids: string[];
  /** Rules the hard character cap left out whole, and the cap itself. */
  droppedCount: number;
  capChars: number;
  /** The highest-priority rule alone did not fit and was cut at a sentence. */
  truncatedItem: boolean;
}

export async function previewPack(query = '', project?: string): Promise<PackPreview> {
  const data = await getJson<{ fact_groups?: string[][]; folded_count?: number; pack?: string; chars?: number; budget?: number; degraded?: boolean; ids?: string[]; dropped_count?: number; cap_chars?: number; truncated_item?: boolean }>(`/api/memory-engine/pack?query=${encodeURIComponent(query)}${project === undefined ? '' : `&project=${encodeURIComponent(project)}`}`);
  return {
    text: data.pack ?? '', chars: data.chars ?? 0, budget: data.budget ?? 0, degraded: Boolean(data.degraded),
    ids: Array.isArray(data.ids) ? data.ids.map(String) : [],
    factGroups: data.fact_groups ?? [],
    foldedCount: data.folded_count ?? 0,
    droppedCount: Number(data.dropped_count) || 0, capChars: Number(data.cap_chars) || 0, truncatedItem: Boolean(data.truncated_item),
  };
}

/* ── MEM-03: failure memory, controlled promotion ─────────────────────────
 * A candidate is a `LearnedRule`-shaped item (`type="anti_pattern"`,
 * `status="deprecated"` until promoted) — see `src/memory_failures.py`.
 * Reads its own fields off `provenance` rather than duplicating the whole
 * `LearnedRule` shape, since a candidate is never shown in the rules list
 * (different default status) and needs different fields (occurrences,
 * test_ref) that plain rules don't have. */

export interface FailureCandidate {
  id: string;
  text: string;
  status: string;
  project: string;
  severity: string;
  occurrences: number;
  testRef: string;
  updatedAt: string;
}

function failureCandidateFrom(raw: Record<string, unknown>): FailureCandidate {
  const prov = (raw.provenance ?? {}) as Record<string, unknown>;
  return {
    id: String(raw.id ?? ''),
    text: typeof raw.text === 'string' ? raw.text : '',
    status: typeof raw.status === 'string' ? raw.status : '',
    project: typeof raw.project === 'string' ? raw.project : '',
    severity: typeof prov.severity === 'string' && prov.severity ? prov.severity : 'medium',
    occurrences: Number.isFinite(Number(prov.occurrences)) ? Number(prov.occurrences) : 0,
    testRef: typeof prov.test_ref === 'string' ? prov.test_ref : '',
    updatedAt: typeof raw.updated_at === 'string' ? raw.updated_at : '',
  };
}

export interface RegisterFailureResult {
  outcome: 'registered' | 'promoted';
  occurrences: number;
  blockedReason: string;
  item: FailureCandidate;
}

export async function registerFailure(
  signature: string,
  summary: string,
  opts: { project?: string; severity?: string; evidenceRef?: string; sessionId?: string; testRef?: string; confirm?: boolean } = {},
): Promise<RegisterFailureResult> {
  const response = await ok(
    await fetch('/api/memory-engine/failures', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        signature,
        summary,
        project: opts.project || undefined,
        severity: opts.severity || undefined,
        evidence_ref: opts.evidenceRef || undefined,
        session_id: opts.sessionId || undefined,
        test_ref: opts.testRef || undefined,
        confirm: opts.confirm ?? false,
      }),
    }),
    'memory-engine/failures',
  );
  const data = (await response.json()) as { outcome?: string; occurrences?: number; blocked_reason?: string; item?: Record<string, unknown> };
  return {
    outcome: data.outcome === 'promoted' ? 'promoted' : 'registered',
    occurrences: data.occurrences ?? 0,
    blockedReason: typeof data.blocked_reason === 'string' ? data.blocked_reason : '',
    item: failureCandidateFrom(data.item ?? {}),
  };
}

export async function listFailureCandidates(project?: string, signal?: AbortSignal): Promise<FailureCandidate[]> {
  const qs = project ? `?project=${encodeURIComponent(project)}` : '';
  const data = await getJson<{ candidates?: Record<string, unknown>[] }>(`/api/memory-engine/failures${qs}`, signal);
  return (data.candidates ?? []).map(failureCandidateFrom);
}

/* ── MEM-04: project/decision continuity ──────────────────────────────── */

export interface Decision {
  id: string;
  text: string;
  status: string;
  project: string;
  scope: string;
  alternatives: string[];
  artifactRefs: string[];
  invalidated: boolean;
  invalidatedReason: string;
  supersededBy: string;
  createdAt: string;
}

function decisionFrom(raw: Record<string, unknown>): Decision {
  const prov = (raw.provenance ?? {}) as Record<string, unknown>;
  const strList = (v: unknown) => (Array.isArray(v) ? v.map((x) => String(x)) : []);
  return {
    id: String(raw.id ?? ''),
    text: typeof raw.text === 'string' ? raw.text : '',
    status: typeof raw.status === 'string' ? raw.status : '',
    project: typeof raw.project === 'string' ? raw.project : '',
    scope: typeof prov.decision_scope === 'string' && prov.decision_scope ? prov.decision_scope : 'project',
    alternatives: strList(prov.alternatives_discarded),
    artifactRefs: strList(prov.artifact_refs),
    invalidated: Boolean(prov.invalidated),
    invalidatedReason: typeof prov.invalidated_reason === 'string' ? prov.invalidated_reason : '',
    supersededBy: typeof prov.superseded_by === 'string' ? prov.superseded_by : '',
    createdAt: typeof raw.created_at === 'string' ? raw.created_at : '',
  };
}

export async function recordDecision(
  text: string,
  opts: { project?: string; alternatives?: string[]; scope?: string; artifactRefs?: string[]; sessionId?: string } = {},
): Promise<Decision> {
  const response = await ok(
    await fetch('/api/memory-engine/decisions', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        project: opts.project || undefined,
        alternatives: opts.alternatives,
        scope: opts.scope || undefined,
        artifact_refs: opts.artifactRefs,
        session_id: opts.sessionId || undefined,
      }),
    }),
    'memory-engine/decisions',
  );
  const data = (await response.json()) as { decision?: Record<string, unknown> };
  return decisionFrom(data.decision ?? {});
}

export async function listDecisions(project?: string, includeInvalidated = false, signal?: AbortSignal): Promise<Decision[]> {
  const params = new URLSearchParams();
  if (project) params.set('project', project);
  if (includeInvalidated) params.set('include_invalidated', 'true');
  const qs = params.toString();
  const data = await getJson<{ decisions?: Record<string, unknown>[] }>(`/api/memory-engine/decisions${qs ? `?${qs}` : ''}`, signal);
  return (data.decisions ?? []).map(decisionFrom);
}

export async function invalidateDecision(id: string, reason: string, supersededBy?: string): Promise<Decision> {
  const response = await ok(
    await fetch(`/api/memory-engine/decisions/${encodeURIComponent(id)}/invalidate`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason, superseded_by: supersededBy || undefined }),
    }),
    'memory-engine/decisions/invalidate',
  );
  const data = (await response.json()) as { decision?: Record<string, unknown> };
  return decisionFrom(data.decision ?? {});
}

/* ── contradiction tracking (src/memory_conflicts.py) ──────────────────────
 * When a new memory disagrees with an existing active one, the store
 * records an open row instead of silently keeping both — the panel below
 * lets the owner say which one is right. */

export interface MemoryConflict {
  id: string;
  newId: string;
  oldId: string;
  newText: string;
  oldText: string;
  newUpdatedAt: string;
  oldUpdatedAt: string;
  reason: 'negation' | 'same_subject_different_value' | 'model_suggested' | string;
  detail: string;
  status: 'open' | 'kept_new' | 'kept_old' | 'kept_both' | 'suggested' | string;
  createdAt: string;
  /** 0–1, `status: 'suggested'` rows only (the typed decision's confidence,
   *  `src.memory_conflicts.probability_of`) — `null` for every other row. */
  probability: number | null;
}

function conflictFrom(raw: Record<string, unknown>): MemoryConflict {
  return {
    id: String(raw.id ?? ''),
    newId: String(raw.new_id ?? ''),
    oldId: String(raw.old_id ?? ''),
    newText: typeof raw.new_text === 'string' ? raw.new_text : '',
    oldText: typeof raw.old_text === 'string' ? raw.old_text : '',
    newUpdatedAt: typeof raw.new_updated_at === 'string' ? raw.new_updated_at : '',
    oldUpdatedAt: typeof raw.old_updated_at === 'string' ? raw.old_updated_at : '',
    reason: typeof raw.reason === 'string' ? raw.reason : '',
    detail: typeof raw.detail === 'string' ? raw.detail : '',
    status: typeof raw.status === 'string' ? raw.status : 'open',
    createdAt: typeof raw.created_at === 'string' ? raw.created_at : '',
    probability: typeof raw.probability === 'number' ? raw.probability : null,
  };
}

export async function listConflicts(status = 'open', signal?: AbortSignal): Promise<MemoryConflict[]> {
  const data = await getJson<{ conflicts?: Record<string, unknown>[] }>(
    `/api/memory-engine/conflicts?status=${encodeURIComponent(status)}`,
    signal,
  );
  return (data.conflicts ?? []).map(conflictFrom);
}

export async function resolveConflict(id: string, keep: 'new' | 'old' | 'both'): Promise<MemoryConflict> {
  const response = await ok(
    await fetch(`/api/memory-engine/conflicts/${encodeURIComponent(id)}/resolve`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ keep }),
    }),
    'memory-engine/conflicts/resolve',
  );
  const data = (await response.json()) as { conflict?: Record<string, unknown> };
  return conflictFrom(data.conflict ?? {});
}

/* ── grounding lint (src/memory_grounding.py) ───────────────────────────────
 * A compiled memory's concrete claims (numbers, dates, quotes, names...)
 * checked against the evidence it cites. Flags items whose claims say more
 * than their evidence backs up; items with no evidence at all are counted
 * separately, not flagged. */

export interface MemoryGroundingMiss {
  type: string;
  value: string;
}

export interface MemoryGroundingFinding {
  id: string;
  text: string;
  category: string;
  missing: MemoryGroundingMiss[];
  checked: number;
  evidenceCount: number;
  updatedAt: string;
}

export interface MemoryGroundingReport {
  findings: MemoryGroundingFinding[];
  unverifiable: number;
  checkedItems: number;
  totalItems: number;
}

function groundingFindingFrom(raw: Record<string, unknown>): MemoryGroundingFinding {
  const missing = Array.isArray(raw.missing) ? raw.missing : [];
  return {
    id: String(raw.id ?? ''),
    text: typeof raw.text === 'string' ? raw.text : '',
    category: typeof raw.category === 'string' ? raw.category : '',
    missing: missing.map((m) => {
      const row = (m ?? {}) as Record<string, unknown>;
      return { type: String(row.type ?? ''), value: String(row.value ?? '') };
    }),
    checked: typeof raw.checked === 'number' ? raw.checked : 0,
    evidenceCount: typeof raw.evidence_count === 'number' ? raw.evidence_count : 0,
    updatedAt: typeof raw.updated_at === 'string' ? raw.updated_at : '',
  };
}

export async function getGrounding(signal?: AbortSignal): Promise<MemoryGroundingReport> {
  const data = await getJson<{
    findings?: Record<string, unknown>[];
    unverifiable?: number;
    checked_items?: number;
    total_items?: number;
  }>('/api/memory-engine/grounding', signal);
  return {
    findings: (data.findings ?? []).map(groundingFindingFrom),
    unverifiable: data.unverifiable ?? 0,
    checkedItems: data.checked_items ?? 0,
    totalItems: data.total_items ?? 0,
  };
}
