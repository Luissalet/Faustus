import { uiEventFrom, type UiEvent } from './uiEvent';
import { t } from '../i18n';
import { serverSaid } from '../lib/server-said';
import {
  ApiError,
  API_VERSION_HEADER,
  asArray,
  CLIENT_API_VERSION,
  CLIENT_VERSION_HEADER,
  getJson,
  responseReason,
} from './api';
import { vramBlockedFrom, type VramBlocked } from './vramAdmission';
import { agentMessageFrom, type AgentMessageInfo } from './agentMailbox';
import type { EvidenceRef } from './evidence';
import type { FamilySourceInfo } from '../lib/responsePresentation';

/**
 * ARCH-01: the server's version of the last stream this tab saw, once it has
 * answered at least one `/api/chat_stream` or `/api/chat/resume` — and
 * whether it disagreed with `CLIENT_API_VERSION`. Read with
 * `getVersionMismatch()`; a screen wires that up to a toast or banner if and
 * when it wants to — nothing here paints anything itself. "Once, non-
 * blocking": the mismatch is recorded, never thrown, and every event this
 * tab has decoded so far stays on screen exactly as it was.
 */
let _versionMismatch: { server: string; client: string } | null = null;

export function getVersionMismatch(): { server: string; client: string } | null {
  return _versionMismatch;
}

function checkVersion(response: Response): void {
  const server = response.headers.get(API_VERSION_HEADER);
  if (server && server !== CLIENT_API_VERSION) {
    _versionMismatch = { server, client: CLIENT_API_VERSION };
  }
}

/**
 * Memory residency while waiting for the first token, from Ollama /api/ps.
 * Residency alone does not identify this request's prefill or generation.
 */
export function modelStateLabel(raw: unknown): string {
  if (!raw || typeof raw !== 'object') return '';
  const s = raw as Record<string, unknown>;
  if (s.resident === false) return t('Waiting for the model to load into memory');
  if (s.resident !== true) return '';
  const gb = (n: unknown) => (typeof n === 'number' && n > 0 ? (n / 1073741824).toFixed(1) : '');
  if (s.spill === true) {
    const inVram = gb(s.vram_bytes);
    const total = gb(s.size_bytes);
    return inVram && total
      ? t('The model is spilling to RAM ({v} of {s} GB in VRAM) — slow', { v: inVram, s: total })
      : t('The model is spilling to RAM — slow');
  }
  return t('Model in memory; waiting for output');
}

/** Another turn has the model: how many wait before this one, itself included. */
export function queueLabel(position: number | undefined): string {
  if (!position || position < 1) return '';
  return position === 1 ? t('In the queue: next') : t('In the queue: number {n}', { n: position });
}

/**
 * Studio talks to the same chat backend the legacy screen does: one
 * POST to /api/chat_stream per turn, answered as server-sent events. This
 * file owns the wire format so the screen only ever sees typed events.
 *
 * Nothing here is new server surface. Sessions, history, models and the
 * stream are the endpoints static/js/chat.js already uses; the pilot must
 * be able to open a session the old UI created and vice versa.
 */

export interface ChatSession {
  /** Who opened it when nobody typed: an app of the family, a scheduled task, a job. `null` = the person. */
  origin?: { kind: string; name: string; label: string } | null;
  hoardOrigin?: { app_id: string; app_name?: string; data_space_id: string } | null;
  id: string;
  name: string;
  model: string;
  endpointUrl: string;
  mode: 'chat' | 'agent' | null;
  messageCount: number;
  lastMessageAt: string | null;
  createdAt: string | null;
  folder: string | null;
  isImportant: boolean;
  hasDocuments: boolean;
  hasImages: boolean;
  totalTokens: number;
  /** Session this one was forked from, when known. */
  forkedFrom?: string | null;
}

export interface ContextLedger {
  total: number;
  window: number;
  percent: number;
  sections: { label: string; tokens: number; percent: number }[];
  advice: { text: string; level: 'info' | 'warn' }[];
  /** Set when the server trimmed tool descriptions to make the window fit. */
  slim?: { before: number; after: number; limit: number };
}

export interface ModelRoute {
  /** Unique across endpoints: `${endpointId}::${model}`. */
  id: string;
  model: string;
  endpointId: string;
  endpointName: string;
  endpointUrl: string;
  kind: string;
  /** PENDIENTES.md M1: the remembered pick no longer resolves against the
   *  live routes (the model was removed from the endpoint). The picker
   *  shows it as "not installed" instead of silently switching to another
   *  model; a send with it is refused until the user picks again. */
  missing?: boolean;
}

export interface HistoryMessage {
  /** F3 (CONTRATO_CABLES2): `'system'` is a condensed-range summary row
   *  (`metadata.condensed === true`) — the only `system` rows `loadHistory`
   *  ever keeps; see that function's own doc comment. */
  role: 'user' | 'assistant' | 'system';
  content: string;
  metadata: Record<string, unknown>;
  /** Position in the server's history, which truncate counts from. */
  index: number;
}

/**
 * INF-03: mirrors `src/contracts/inference.py`'s `ExecutionMetrics` wire
 * shape exactly (`docs/api/execution_metrics.md`). Every phase and token
 * count is a `MetricValue`, never a bare number: the whole point is that a
 * reader can tell "the engine reported 900ms" (`reported_engine`) apart
 * from "Faustus guessed 900ms from two of its own timestamps" (`computed`)
 * apart from "nobody knows" (`absent`, `value: null`) — collapsing any of
 * those into a plain number is exactly the ambiguity this contract exists
 * to remove. See `metricsFrom`/`executionMetricsFrom` below for parsing and
 * `timelineBars` for the pure view-model a timeline draws from.
 */
export type MetricSource = 'observed_client' | 'reported_engine' | 'computed' | 'inferred' | 'absent';

export interface MetricValue {
  value: number | null;
  source: MetricSource;
}

export type PhaseKey = 'queue_wait_ms' | 'load_ms' | 'prefill_ms' | 'generation_ms' | 'tools_ms' | 'total_ms';

export interface ExecutionPhases {
  queueWaitMs: MetricValue;
  loadMs: MetricValue;
  prefillMs: MetricValue;
  generationMs: MetricValue;
  toolsMs: MetricValue;
  totalMs: MetricValue;
}

export interface ExecutionTokens {
  prompt: MetricValue;
  generated: MetricValue;
}

export interface EngineIdentity {
  implementation: string;
  version?: string;
  build?: string;
  platform?: string;
  host?: string;
  port?: number;
  managed: string;
  generation: number;
  sessionId?: string;
}

export interface PromptCacheUse {
  rounds: number;
  processed: number;
  cached: number;
  lost_rounds: number;
}

/** A document pinned to the chat and the llama-server slot saved for it
 *  (`src/slot_cache.py`): `restored` = its saved state was loaded back so the
 *  document was not read again, `saved` = read now and saved for later turns,
 *  `warm` = the slot still held it, `miss` = read again and not saved,
 *  `off` = not used (`reason` says why). */
export interface PrefixCacheUse {
  status: 'restored' | 'saved' | 'saving' | 'warm' | 'miss' | 'off';
  reason?: string;
  /** How the chat's previous save ended when it only landed after that turn. */
  earlierSave?: 'failed' | 'discarded';
  slot?: number;
  prefixTokens?: number;
  cacheN?: number;
  restoreMs?: number;
  saveMs?: number;
  /** Estimated prefill time the restore saved, from the server's own speed. */
  prefillSavedMs?: number;
}

export interface ExecutionMetrics {
  schemaVersion: number;
  phases: ExecutionPhases;
  tokens: ExecutionTokens;
  scope: string;
  engine: EngineIdentity | null;
  observedAt: string | null;
  /** Free-text caveats, e.g. "phases overlap: engine and client clocks are
   *  not additive" — always shown verbatim, never re-derived from the
   *  phase values (see `docs/api/execution_metrics.md`). */
  notes: string[];
}

export interface TurnMetrics {
  model?: string;
  responseTime?: number;
  outputTokens?: number;
  inputTokens?: number;
  tokensPerSecond?: number;
  /** `backend` = the model's own decode timings; `computed` = tokens over the
   *  turn's wall clock, which also divides by prefill and tool time. */
  tpsSource?: 'backend' | 'computed';
  contextPercent?: number;
  /** INF-03: `metrics.execution` — the per-phase "why did it take this
   *  long" breakdown, same key on the `metrics` SSE event's `data` and on
   *  a saved response's `metadata` (`_compute_final_metrics` stamps both
   *  from the same dict). Undefined on any turn built before this lote, or
   *  any call site that never supplied the clocks it needs. */
  execution?: ExecutionMetrics;
  /** Prompt-cache reuse over the turn's rounds (llama-server engines):
   *  tokens processed, tokens reused, and rounds whose cache stopped short
   *  of the previous request. */
  prompt_cache?: PromptCacheUse;
  /** The pinned document's saved llama-server slot, when the chat has one. */
  prefix_cache?: PrefixCacheUse;
  /** Per-invocation records from live round events and persisted usage
   *  buckets. Missing engine phases remain missing; client stream duration
   *  is labelled separately from backend timings. */
  round_activity?: RoundActivity[];
  recovery_usage?: Record<string, unknown>[];
  compaction_usage?: Record<string, unknown>[];
  /** The detached run that produced this reply: the key of its cost view
   *  (`GET /api/runs/{session}/turn-cost?run_id=`). Absent on older history. */
  runId?: string;
  /** OBJ-56: the tools the turn really offered the model (`metadata.tools_offered`,
   *  src/turn_tool_offer.py). Absent on older history and on turns without tools. */
  toolsOffered?: ToolsOffered;
}

export interface ToolsOffered {
  count: number;
  tokens: number;
  sentTokens: number;
  rounds: { round: number; count: number; tokens: number }[];
  heaviest: { name: string; source: string; tokens: number }[];
  bySource: { source: string; count: number; tokens: number }[];
}

export function toolsOfferedFrom(raw: unknown): ToolsOffered | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const count = num(r.count);
  if (count === undefined) return undefined;
  const rows = (v: unknown) => (Array.isArray(v) ? (v as unknown[]) : []).filter((x): x is Record<string, unknown> => !!x && typeof x === 'object');
  const bySource = r.by_source && typeof r.by_source === 'object'
    ? Object.entries(r.by_source as Record<string, unknown>).map(([source, v]) => {
        const s = (v && typeof v === 'object' ? v : {}) as Record<string, unknown>;
        return { source, count: num(s.count) ?? 0, tokens: num(s.tokens) ?? 0 };
      })
    : [];
  return {
    count,
    tokens: num(r.tokens) ?? 0,
    sentTokens: num(r.sent_tokens) ?? num(r.tokens) ?? 0,
    rounds: rows(r.rounds).map((x) => ({ round: num(x.round) ?? 0, count: num(x.count) ?? 0, tokens: num(x.tokens) ?? 0 })),
    heaviest: rows(r.heaviest).map((x) => ({ name: str(x.name), source: str(x.source), tokens: num(x.tokens) ?? 0 })),
    bySource,
  };
}

export interface RoundActivity {
  actor: 'principal' | 'subagent';
  round: number;
  model?: string;
  inputTokens?: number;
  outputTokens?: number;
  cachedTokens?: number;
  promptMs?: number;
  decodeMs?: number;
  requestDurationMs?: number;
  requestDurationSource?: string;
  timingSource?: string;
  finishReason?: string;
}

export interface AskOption {
  label: string;
  description: string;
  /** Stable id (AskUserTool's `_stable_option_id`) — present from any
   *  question opened after CALL-07/TASK-04, absent from older history.
   *  Lets an answer be sent as `option_ids` instead of matching label text
   *  back to the choice it came from. */
  id?: string;
  /** Approval cards only: the wire decision this option stands for
   *  (`approve_task` / `approve` / `approve_workspace` / `deny`), so the
   *  card can render the server's own wording instead of a second,
   *  hand-written set of buttons whose labels drifted from what the
   *  decisions actually mean (20-09-2026). */
  value?: string;
}

/**
 * Options arrive as `{label, description}` objects from the ask_user tool,
 * or as bare strings from older history. The live path used to `String()`
 * them, so the buttons read "[object Object]" (10-09-2026) — the card
 * "did not ask with options" because its options were unreadable.
 */
export function askOptionsFrom(raw: unknown): AskOption[] {
  return asArray<unknown>(raw)
    .map((o) => {
      if (typeof o === 'string') return { label: o.trim(), description: '' };
      if (o && typeof o === 'object') {
        const r = o as Record<string, unknown>;
        const id = str(r.id).trim();
        const value = str(r.value).trim();
        return {
          label: str(r.label ?? r.value ?? r.title).trim(),
          description: str(r.description).trim(),
          ...(id ? { id } : {}),
          ...(value ? { value } : {}),
        };
      }
      return { label: '', description: '' };
    })
    .filter((o) => o.label);
}

export interface AskUser {
  question: string;
  /** Why the gate fired, in the server's words: the untrusted-context
   *  sentence, or — for the destructive-command guard — which command and
   *  what about it needs a separate yes. Both gates share the question
   *  "Allow this task to continue?", so without this the two are
   *  indistinguishable in the card (20-09-2026). */
  description?: string;
  options: AskOption[];
  multi: boolean;
  kind: 'tool_approval' | 'question';
  approvalId?: string;
  /** CALL-07/TASK-04: the question's stable id in `src/question_store.py`,
   *  minted when it was opened. Present for a 'question' kind ask_user;
   *  absent for the 'tool_approval' kind (that flow has its own
   *  `approvalId` gate) and for pre-existing history rows. Round-tripped
   *  back to `/api/chat_stream` as `question_id` when the user answers, so
   *  the server can check the answer against the exact question it opened
   *  instead of "whichever question is currently open for this session". */
  questionId?: string;
  /** PENDIENTES.md M1 / this lote: the revision this question was AT when
   *  this card was rendered (`src/question_store.py`'s `revision`, also
   *  `GET /api/questions`'s own field). Round-tripped back as `revision`
   *  when answering so a stale answer — the model re-asked with new
   *  options after the user already had this exact card open — is
   *  rejected with 409 `stale_revision` instead of silently resolving a
   *  question that no longer matches what they see. Not yet sent by every
   *  server that emits `ask_user` (see `sendTurn`'s doc comment on
   *  `revision`); undefined here simply omits the field on answer, exactly
   *  as every client before this lote already does. */
  revision?: number;
}

export interface WebSource {
  title: string;
  url: string;
  /** Hostname the URL was read from (e.g. "example.com"), derived client
   *  side when the server didn't already send one. */
  domain?: string;
  /** `/api/favicon?domain=<host>` — same-origin, cached, always resolvable
   *  (a neutral placeholder SVG on failure), so the activity rail can show
   *  it directly with no extra round trip to the source site. */
  favicon?: string;
  /** An item of the family memory (`family_memory_search`): `url` is its hoard:// URI. */
  family?: FamilySourceInfo;
}

/** One source row of a `web_sources` event or of a saved message, as the transcript keeps it: a web page (domain
 *  and favicon), or an item of the family memory (`kind: "family"`: its app, kind, date and excerpt). */
export function toWebSource(raw: Record<string, unknown>): WebSource {
  const text = (v: unknown) => (typeof v === 'string' ? v : '');
  const url = text(raw.url);
  if (raw.kind === 'family' && /^hoard:\/\//i.test(url)) {
    const uri = text(raw.uri) || url.split('#')[0];
    const appName = text(raw.app_name) || text(raw.app);
    return {
      title: text(raw.title) || uri,
      url,
      domain: appName || undefined,
      family: {
        uri,
        locator: text(raw.locator) || undefined,
        app: text(raw.app),
        appName,
        kind: text(raw.item_kind) || undefined,
        snippet: text(raw.snippet) || undefined,
        date: text(raw.date) || undefined,
      },
    };
  }
  const domain = text(raw.domain) || domainOf(url);
  return { title: text(raw.title) || url, url, domain: domain || undefined, favicon: text(raw.favicon) || faviconUrlFor(domain) };
}

/** Best-effort hostname extraction for a source URL, used when the server
 *  event didn't already include `domain`. Never throws. */
export function domainOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, '');
  } catch {
    return '';
  }
}

export function faviconUrlFor(domain: string): string {
  return domain ? `/api/favicon?domain=${encodeURIComponent(domain)}` : '';
}

/** One entry per site (by domain, falling back to the URL when no domain is
 *  known) capped at `max`, plus how many more were dropped -- the "favicon
 *  strip" shape used by the activity rail's collapsed summary (max 6) and
 *  expanded body (a looser cap). Pulled out as a pure function so the
 *  dedupe-by-site + cap rule is unit-testable without mounting the
 *  Transcript component (see studio/checks/sources.check.mjs). */
export function faviconStripEntries(
  sources: WebSource[],
  max = 6,
): { shown: WebSource[]; extra: number } {
  const byKey = new Map<string, WebSource>();
  for (const s of sources) {
    const key = s.domain || s.url;
    if (key && !byKey.has(key)) byKey.set(key, s);
  }
  const list = Array.from(byKey.values());
  return { shown: list.slice(0, max), extra: Math.max(0, list.length - max) };
}

/** `event: context_receipts` (CMP-04, `src/agent_loop.py`): a compact,
 *  deduplicated summary of what this turn's delivered context packets
 *  actually put in front of the model -- built from
 *  `context_engine.wiring.deliver_round`'s own report, never a second
 *  accounting. `why` is already a short, human sentence written by the
 *  server (nothing here re-derives it from a code); `ref` is the item's
 *  provenance (`mem:…`, `doc:…`, `symbol:path#L…`, a URL) and is shown, not
 *  parsed. */
export interface ContextReceipt {
  source: string;
  kind: string;
  ref: string;
  why: string;
  /** First hex digits of the delivered text's hash (H09). Absent on turns saved before receipts carried one. */
  sha256?: string;
  /** Source-declared version, empty when the source declares none (`revisionState` says which). */
  revision?: string;
  revisionState?: string;
}

/** One receipt row from either wire shape (live event or saved metadata). */
export function toContextReceipt(r: Record<string, unknown>): ContextReceipt {
  const out: ContextReceipt = { source: str(r.source), kind: str(r.kind), ref: str(r.ref), why: str(r.why) };
  if (str(r.sha256)) out.sha256 = str(r.sha256);
  if (str(r.revision)) out.revision = str(r.revision);
  if (str(r.revision_state)) out.revisionState = str(r.revision_state);
  return out;
}

export interface Todo {
  content: string;
  status: 'pending' | 'in_progress' | 'completed';
  priority?: string;
  verified?: boolean;
}

const TODO_STATUSES = new Set<Todo['status']>(['pending', 'in_progress', 'completed']);

/** The agent's `todowrite` list, from a live `progress_update` or GET /api/agent/progress. */
export function todosFrom(raw: unknown): Todo[] {
  return asArray<Record<string, unknown>>(raw)
    .map((item) => {
      const status = str(item.status);
      return {
        content: str(item.content ?? item.text),
        status: (TODO_STATUSES.has(status as Todo['status']) ? status : 'pending') as Todo['status'],
        priority: str(item.priority) || undefined,
        verified: typeof item.verified === 'boolean' ? item.verified : undefined,
      };
    })
    .filter((item) => item.content);
}

/** `event: git_policy` from `src/agent_git_policy.py` — CONTRATO_GIT_2.md:
 *  `{"action":"branch"|"commit"|"push","ok":bool,"branch"?,"sha"?,"detail"?}`. */
export interface GitPolicyEvent {
  action: 'branch' | 'commit' | 'push';
  ok: boolean;
  branch?: string;
  sha?: string;
  detail?: string;
}

export interface HarnessCheck {
  status: string;
  round?: number;
  reasons?: string[];
  label?: string;
  model?: string;
  detail?: string;
}

/** One use of the advisor (src/advisor.py): a second model read the session
 *  and wrote advice. Live from the `advisor_advice` event, restored from
 *  `metadata.advisor`. `text` is absent when it had nothing to add. */
export interface AdvisorAdvice {
  trigger: string;
  round?: number;
  ok: boolean;
  noAdvice: boolean;
  model?: string;
  tokensIn?: number;
  tokensOut?: number;
  latencyMs?: number;
  text?: string;
  error?: string;
}

/** The wire shape of one advisor use (live event or persisted entry). */
export function adviceFrom(raw: unknown): AdvisorAdvice | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const trigger = str(r.trigger);
  if (!trigger) return null;
  return {
    trigger,
    round: num(r.round),
    ok: r.ok === true,
    noAdvice: r.no_advice === true,
    model: str(r.model) || undefined,
    tokensIn: num(r.tokens_in),
    tokensOut: num(r.tokens_out),
    latencyMs: num(r.latency_ms),
    text: str(r.text) || undefined,
    error: str(r.error) || undefined,
  };
}

/** One item of the design-canvas closure check (src/design_canvas_check.py).
 *  The words (`title`, `label`, `verdictLabel`, `evidence`) come from the
 *  server already in the language of the turn. */
export interface CanvasCheckItem {
  id: string;
  kind: string;
  text: string;
  verdict: 'met' | 'partial' | 'not_met' | 'unverified';
  verdictLabel: string;
  evidence: string;
}

export interface CanvasCheck {
  overall: 'met' | 'partial' | 'not_met' | 'unverified';
  title: string;
  label: string;
  goal?: string;
  conceptId?: string;
  items: CanvasCheckItem[];
}

const CANVAS_VERDICTS = ['met', 'partial', 'not_met', 'unverified'] as const;

function canvasVerdict(value: unknown): CanvasCheckItem['verdict'] {
  return (CANVAS_VERDICTS as readonly string[]).includes(String(value)) ? (value as CanvasCheckItem['verdict']) : 'unverified';
}

export function canvasCheckFrom(raw: unknown): CanvasCheck | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const items = asArray<Record<string, unknown>>(r.items).map((i) => ({
    id: str(i.id),
    kind: str(i.kind),
    text: str(i.text),
    verdict: canvasVerdict(i.verdict),
    verdictLabel: str(i.verdict_label) || str(i.verdict),
    evidence: str(i.evidence),
  }));
  if (!items.length) return undefined;
  return {
    overall: canvasVerdict(r.overall),
    title: str(r.title),
    label: str(r.label),
    goal: str(r.goal) || undefined,
    conceptId: str(r.concept_id) || undefined,
    items,
  };
}

export interface HarnessSummary {
  toolCalls: number;
  failedCalls: number;
  mutations: string[];
  stopReason: string;
  notes: string[];
  verification?: { outcome: 'verified' | 'uncertain' | 'unverified' };
  checkpoint?: string;
  workspace?: string;
  tests?: Record<string, unknown>;
  review?: Record<string, unknown>;
  canvasCheck?: CanvasCheck;
  staticAnalysis?: Record<string, unknown>;
  uiVerify?: 'ok' | 'ok_smoke' | 'missing' | 'skipped';
  changeset?: {
    id?: string;
    stored?: boolean;
    verified?: boolean;
    storageReason?: string;
    verdict?: string;
    confidence?: number;
    unsupported: string[];
    unclaimed: string[];
    rendered?: string;
  };
}

/** A file write/edit as the server diffed it (also persisted in history). */
export interface StepDiff {
  text: string;
  file: string;
  added: number;
  removed: number;
  newFile: boolean;
}

/** One frame of what the agent sees: a browser page or the desktop. */
export interface BrowserFrame {
  src: string;
  url: string;
  title: string;
  tool: string;
  source: 'browser' | 'desktop';
  at: number;
}

/** A living document the agent created or changed (routes/document). */
export interface DocSnapshot {
  id: string;
  title: string;
  language: string;
  version: number;
  content: string;
}

/** W3-A: where `find` sits in the document RIGHT NOW, when
 *  `suggest_document` (`src/agent_tools/document_tools.py`) could compute
 *  one — same quote+context contract `src/document_comments.py` anchors a
 *  comment with. `before`/`after` are empty when `find` was not unique in
 *  the document at suggestion time (the server never guesses which
 *  occurrence was meant); the client's own locate-by-anchor check
 *  (`SidePanel.tsx`) then falls back to the existing occurrence picker. */
export interface DocSuggestionAnchor {
  quote: string;
  before: string;
  after: string;
}

export interface DocSuggestion {
  id: string;
  find: string;
  replace: string;
  reason: string;
  anchor?: DocSuggestionAnchor;
}

/** The raw `subagent` payload of a tool_progress event (delegate_agents);
 *  every field optional, the reducer in screens/studio/model.ts folds it. */
export type SubagentPayload = Record<string, unknown>;

/** Everything the stream can say, narrowed to what the screen renders. */
export type ToolResultStatus = 'succeeded' | 'failed' | 'cancelled' | 'conflict' | 'denied' | 'outcome_unknown' | 'partial';
/** What a call did to the world (H04): certainly nothing, confirmed, partly, or unknown. */
export type EffectCertainty = 'none' | 'confirmed' | 'partial' | 'unknown';
export interface ToolOutcomeFields {
  resultStatus?: ToolResultStatus;
  uncertainty?: { reason?: string; reconcileAction?: string };
  /** The attempt this result belongs to, and the effect-outbox row behind it. */
  attemptId?: string;
  effectId?: string;
  effectCertainty?: EffectCertainty;
}

export function toolOutcomeFrom(raw: Record<string, unknown>): ToolOutcomeFields {
  const statuses = ['succeeded', 'failed', 'cancelled', 'conflict', 'denied', 'outcome_unknown', 'partial'];
  const resultStatus = raw.result_status === undefined ? undefined
    : typeof raw.result_status === 'string' && statuses.includes(raw.result_status) ? raw.result_status as ToolResultStatus : 'outcome_unknown';
  const u = raw.uncertainty && typeof raw.uncertainty === 'object' ? raw.uncertainty as Record<string, unknown> : {};
  const reason = typeof u.reason === 'string' ? u.reason.slice(0, 512) : undefined;
  const reconcileAction = typeof u.reconcile_action === 'string' ? u.reconcile_action.slice(0, 512) : undefined;
  const certainties = ['none', 'confirmed', 'partial', 'unknown'];
  const effectCertainty = typeof raw.effect_certainty === 'string' && certainties.includes(raw.effect_certainty)
    ? raw.effect_certainty as EffectCertainty : undefined;
  const attemptId = typeof raw.attempt_id === 'string' && raw.attempt_id ? raw.attempt_id.slice(0, 64) : undefined;
  const effectId = typeof raw.effect_id === 'string' && raw.effect_id ? raw.effect_id.slice(0, 64) : undefined;
  return {
    resultStatus, uncertainty: reason || reconcileAction ? { reason, reconcileAction } : undefined,
    attemptId, effectId, effectCertainty,
  };
}

export type ChatEvent =
  | { type: 'delta'; text: string; thinking: boolean }
  | { type: 'response_replace'; text: string; discardedThinkingChars?: number }
  | { type: 'heartbeat'; phase: string; phaseAt: number; tool: string; detail: string; round: number }
  | { type: 'tool_start'; tool: string; command: string; fullCommand?: string; round: number }
  | { type: 'tool_progress'; tool: string; message: string }
  | {
      type: 'tool_output';
      tool: string;
      command: string;
      output: string;
      exitCode: number | null;
      resultStatus?: ToolResultStatus;
      uncertainty?: ToolOutcomeFields['uncertainty'];
      attemptId?: string;
      effectId?: string;
      effectCertainty?: EffectCertainty;
      diff?: StepDiff;
      docId?: string;
      /** A validated raster data: URL (desktop_screenshot and browser tools). */
      screenshot?: string;
      /** Live browser view (`src/browser_view.py`): the page the screenshot
       *  was taken on. The panel used to ignore these and caption the frame
       *  with the MCP tool name, so the Browser tab showed
       *  `mcp__builtin_browser__browser_navigate` and no URL. */
      browserUrl?: string;
      browserTitle?: string;
      /** CALL-03: `_validate_native_tool_call`'s (src/agent_loop.py) argument
       *  validation outcome for this call, forwarded from the wire's
       *  `argument_errors`/`repairs` — `model.ts`'s `argumentRepairFields`
       *  already reads these defensively off a `tool_output` event, so this
       *  is the one change that lights up the live path (history restore
       *  already worked off the persisted `tool_events[i]` entry). */
      argumentErrors?: { field: string; kind: string; detail: string }[];
      repairs?: { field: string; from: unknown; to: unknown; reason: string }[];
      /** Lote 50 (BENCH-03 wiring): `EvidenceRef`s the tool call itself
       *  attached to its result — the wire's `evidence_refs` on a
       *  `tool_output` event, same `src/contracts/tool.py::EvidenceRef`
       *  shape `adapters/evidence.ts` already round-trips through
       *  `/api/evidence/resolve`. Forwarded as-is so a tool card can offer
       *  "ver evidencia" per ref without a second fetch to discover them. */
      evidenceRefs?: EvidenceRef[];
      /** EXEC-01: where this ran (`src/native_env.py`'s `execution_target` —
       *  `{kind, cwd, shell}`, `kind` one of windows/wsl/posix/container/
       *  remote), folded into a bash/python tool's own result
       *  (`src/agent_tools/subprocess_tools.py::_execution_target`) but not
       *  yet forwarded onto the wire's `tool_output` event by
       *  `src/agent_loop.py` (a fichero ajeno to this lote — see the
       *  report's "Cambios necesarios en ficheros ajenos"). Reads it
       *  defensively either way: absent until that one-line addition lands,
       *  populated the moment it does, no further change needed here. */
      executionTarget?: { kind: string; cwd?: string; shell?: string };
      /** #255: the network a `run_code` call really had -- its `allowed_hosts`
       *  list, which enforcement applied and whether that is a hard boundary
       *  (`src/code_mode/net_allowlist.py::wire_summary`). Absent for every
       *  other tool and for a run without a list. */
      network?: NetworkSummary;
      /** OBS-01: this call's id (`src/agent_loop.py`'s `_call_id`), already
       *  on the wire's `tool_output` event — lets a tool card offer a
       *  "Ver traza" deep link to `/activity?trace=<call_id>` without a
       *  second lookup (`src/agent_runs.py::trace_for_call`, lote 61). */
      callId?: string;
      /** Wall time (src/tool_clock.py): how long this call took and how long
       *  the turn had been running when it finished — the same numbers the
       *  model reads on the result's first line. */
      durationMs?: number;
      turnElapsedMs?: number;
      /** `ui_control`'s request to the screen (theme, panel, toggle, mode,
       *  model, reply draft, highlight): `shell/uiEvents.ts`. */
      uiEvent?: UiEvent;
    }
  | {
      type: 'steer'; text: string; source: string; interrupt: boolean; agentMessage?: AgentMessageInfo;
      /** The id the sending client gave this instruction, when it gave one. */
      clientSteerId?: string;
    }
  | { type: 'subagent'; payload: SubagentPayload }
  | { type: 'frame'; frame: BrowserFrame }
  | { type: 'doc_open'; title: string; language: string }
  | { type: 'doc_delta'; content: string }
  | { type: 'doc_update'; doc: DocSnapshot }
  | { type: 'doc_suggestions'; docId: string; suggestions: DocSuggestion[] }
  | { type: 'round'; round: number }
  | { type: 'round_info'; activity: RoundActivity }
  | { type: 'ask_user'; ask: AskUser }
  | { type: 'ask_resolved' }
  /** UX-02/TASK-03: the outbox reconnected to a turn whose true outcome
   *  this tab does not know yet (the outbox row is still `accepted`/
   *  `running` and no live run exists to resubscribe to — most often a
   *  server restart mid-turn) — `_idempotent_replay_stream`
   *  (routes/chat_routes.py) emits this instead of a bare `[DONE]` a caller
   *  could otherwise read as "it finished, and finished cleanly". */
  | { type: 'uncertain'; status: string }
  /** MOD-06: a mid-task fallback switched to a model that does not
   *  announce every capability the previous one did
   *  (`recompute_capabilities_on_model_switch`, src/agent_loop.py) — `lost`
   *  is never empty when this event exists at all. */
  | { type: 'capabilities_changed'; fromModel: string; toModel: string; lost: string[] }
  | { type: 'metrics'; metrics: TurnMetrics }
  | { type: 'sources'; sources: WebSource[] }
  | { type: 'context_receipts'; receipts: ContextReceipt[] }
  /** CMP-09/CMP-12 (W3-A): the `strategy` SSE event, emitted once per turn
   *  (round 1 only, `src/agent_loop.py`) — what `strategy_policy.
   *  choose_strategy` decided for THIS turn, observable rather than a
   *  hidden heuristic. `docs/api/strategy.md`'s `Strategy` shape plus the
   *  active `profile`; `recipeId` is the persisted active recipe id, or
   *  `null` when none is active — never surfaced before this lot added
   *  this `case` (see `adapters/strategy.ts`'s own doc comment on the gap). */
  | { type: 'strategy'; method: string; profile: string; recipeId: string | null; reasons: string[]; steps: string[]; budget: Record<string, unknown> }
  /** Lot T: the reasoning mode this turn runs with (`src/think_mode.py`),
   *  sent once at the top of the stream for a thinking-capable model. */
  | { type: 'think_mode'; mode: 'fast' | 'think' | 'deep'; requested: string; source: string; reasons: string[]; budget: number | null }
  /** The turn reasoned and never wrote a final answer: the server kept an
   *  empty record of it (`routes/chat_helpers.save_empty_answer_record`) so the
   *  next Auto turn can read it. `length`: the token budget ran out; `paused`:
   *  the person stopped it before its first word; `stopped`: the whole task was
   *  cancelled while it was still reasoning. */
  | { type: 'empty_answer'; reason: 'length' | 'paused' | 'stopped' | 'other' }
  /** The person stopped the answer: what was written stays and the next message goes on from it. */
  | { type: 'paused' }
  | {
      type: 'research';
      phase: string;
      round: number;
      totalSources: number;
      message: string;
      startedAt: number;
      avgDuration: number;
      /** RES-01: per-subquestion coverage as of this `analyzing` event
       *  (`DeepResearcher._coverage_snapshot`, src/deep_research.py) — raw,
       *  mapped by `model.ts`'s `coverageFromRaw` the same way a plan's
       *  `steps` stay raw here and get typed downstream. Undefined on any
       *  phase that isn't `analyzing`, or from a server that predates it. */
      coverage?: unknown[];
    }
  /** The VRAM admission gate before the turn's first call (OBJ-1): what it
   *  is doing, and the ticket to answer while `phase` is `vram_blocked`. */
  | { type: 'vram'; phase: string; message: string; blocked?: VramBlocked }
  | { type: 'image'; url: string }
  /** `hedge`: the route that answered is a hedged first token (src/model_hedge.py);
   *  the preceding `hedge` event already says so. */
  | { type: 'fallback'; answeredBy: string; selected: string; hedge?: boolean }
  | { type: 'hedge'; winner: string; outcome: string; afterS: number; endpoint: string; model: string; kind?: string }
  | {
      type: 'terminal';
      failed: boolean;
      message?: string;
      /** OBS-03/ACT-01 passthrough — see the `error` variant below. */
      errorClass?: string;
      traceId?: string;
      stepId?: string;
      versionMismatch?: boolean;
    }
  | {
      type: 'error';
      message: string;
      /** The subscriber's own HTTP stream ended before the terminal marker. */
      interruptedStream?: true;
      /** `src/contracts/errors.py`'s taxonomy code (`category.subcode`), for
       *  `errorTaxonomy.ts`'s `describeError`/`friendlyError` to turn into an
       *  actionable title instead of raw provider prose. */
      errorClass?: string;
      /** OBS-01's per-turn/per-round correlation ids (`agent_runs.py`'s
       *  `_observability_fields`), already on every event's raw payload —
       *  forwarded here so a support report can name the exact stream. */
      traceId?: string;
      stepId?: string;
      /** ARCH-01: true when this tab already knows the server disagreed on
       *  wire version (`getVersionMismatch()`, set from the
       *  X-Faustus-Api-Version response header) — an error surfacing right
       *  after that is much more likely "reload the app" than a transient
       *  network blip. */
      versionMismatch?: boolean;
    }
  | { type: 'progress'; todos: Todo[] }
  | {
      type: 'plan';
      plan: string;
      /** TASK-01: the same structured checklist history restore already
       *  reads off the persisted tool event (model.ts's `planUpdateFromMeta`)
       *  — raw here (a screen maps it through `planStepFromRaw`, same as
       *  that path, so live and history render the plan the same way)
       *  rather than typed, since the shape belongs to `src/plan_state.py`,
       *  not this adapter. Undefined when the server hasn't sent it (an
       *  older build, or a plain markdown-only update). */
      steps?: unknown[];
      revision?: number;
      warnings?: string[];
    }
  | { type: 'check'; check: HarnessCheck }
  | { type: 'advice'; advice: AdvisorAdvice }
  | { type: 'summary'; summary: HarnessSummary }
  | { type: 'context'; percent?: number; tokens?: number; window?: number; ledger?: ContextLedger }
  /** OBJ-4/Lote 83: the agent's git policy acting on the turn's workspace
   *  (`src/agent_git_policy.py`'s `before_turn`/`after_turn`, called from
   *  `routes/chat_routes.py::_record_turn_side_effects`) — a branch created,
   *  a commit made, a push sent, or one of those skipped/failed. Same
   *  fallback story as `capabilities_changed`: absent entirely from a
   *  server that predates this lot. */
  | { type: 'git_policy'; event: GitPolicyEvent }
  | { type: 'done' };

function str(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function num(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined;
}

export function roundActivityFrom(raw: unknown, actor: RoundActivity['actor'] = 'principal'): RoundActivity | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const round = num(r.round);
  if (round === undefined || round < 1) return null;
  const timing = r.engine_timings && typeof r.engine_timings === 'object'
    ? r.engine_timings as Record<string, unknown> : {};
  return {
    actor,
    round,
    model: str(r.model) || undefined,
    inputTokens: num(r.input_tokens),
    outputTokens: num(r.output_tokens),
    cachedTokens: num(r.cached_tokens) ?? num(timing.cache_n),
    promptMs: num(timing.prompt_ms),
    decodeMs: num(timing.predicted_ms),
    requestDurationMs: num(r.request_duration_ms),
    requestDurationSource: str(r.request_duration_source) || undefined,
    timingSource: str(timing.source) || undefined,
    finishReason: str(r.finish_reason) || undefined,
  };
}

function roundActivityList(raw: unknown): RoundActivity[] {
  const byRound = new Map<number, RoundActivity>();
  for (const item of asArray<unknown>(raw)) {
    const activity = roundActivityFrom(item);
    if (activity) byRound.set(activity.round, activity);
  }
  return [...byRound.values()].sort((a, b) => a.round - b.round);
}

/**
 * OBS-01/OBS-03/ARCH-01 passthrough for the `error`/`terminal` ChatEvent
 * variants: `error_class` (`src/contracts/errors.py`'s taxonomy),
 * `trace_id`/`step_id` (`agent_runs.py`'s `_observability_fields`, already
 * additive on every event's raw payload) and `version_mismatch`. Every one
 * of these is optional and additive — an older server that has never heard
 * of them simply omits the keys, `str()`/`=== true` read that as absent, and
 * the event decodes exactly as it always did (COMUN.md back-compat rule).
 *
 * `version_mismatch` is not (yet) a field any backend sends on an event; this
 * also folds in `getVersionMismatch()` — the mismatch this tab already
 * detected from the `X-Faustus-Api-Version` response header, reused rather
 * than duplicated — so the field means something today, and starts also
 * reading a literal wire value the moment a future server sends one.
 */
function errorTraceFields(raw: Record<string, unknown>): {
  errorClass?: string; traceId?: string; stepId?: string; versionMismatch?: boolean;
} {
  return {
    errorClass: str(raw.error_class) || undefined,
    traceId: str(raw.trace_id) || undefined,
    stepId: str(raw.step_id) || undefined,
    versionMismatch: raw.version_mismatch === true || Boolean(getVersionMismatch()) || undefined,
  };
}

const METRIC_SOURCES = new Set<MetricSource>(['observed_client', 'reported_engine', 'computed', 'inferred', 'absent']);

/**
 * One `{"value": number|null, "source"}` off the wire. Defensive beyond
 * what the server already guarantees (`src/contracts/inference.py`): an
 * unrecognised or missing `source`, or a non-finite `value`, degrades to
 * `absent` rather than being trusted half-parsed — and `value` is forced
 * back to `null` whenever `source` ends up `absent`, so nothing downstream
 * can end up drawing a bar for a value that was never actually observed.
 */
function metricValueFrom(raw: unknown): MetricValue {
  const r = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const value = typeof r.value === 'number' && Number.isFinite(r.value) ? r.value : null;
  const rawSource = typeof r.source === 'string' ? r.source : 'absent';
  const source: MetricSource = METRIC_SOURCES.has(rawSource as MetricSource) ? (rawSource as MetricSource) : 'absent';
  return source === 'absent' || value === null ? { value: null, source: 'absent' } : { value, source };
}

function phasesFrom(raw: unknown): ExecutionPhases {
  const r = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  return {
    queueWaitMs: metricValueFrom(r.queue_wait_ms),
    loadMs: metricValueFrom(r.load_ms),
    prefillMs: metricValueFrom(r.prefill_ms),
    generationMs: metricValueFrom(r.generation_ms),
    toolsMs: metricValueFrom(r.tools_ms),
    totalMs: metricValueFrom(r.total_ms),
  };
}

function tokensFrom(raw: unknown): ExecutionTokens {
  const r = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  return { prompt: metricValueFrom(r.prompt), generated: metricValueFrom(r.generated) };
}

function engineIdentityFrom(raw: unknown): EngineIdentity | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const implementation = str(r.implementation);
  if (!implementation) return null;
  return {
    implementation,
    version: str(r.version) || undefined,
    build: str(r.build) || undefined,
    platform: str(r.platform) || undefined,
    host: str(r.host) || undefined,
    port: num(r.port),
    managed: str(r.managed, 'faustus'),
    generation: num(r.generation) ?? 1,
    sessionId: str(r.session_id) || undefined,
  };
}

/**
 * `meta.execution` (the SSE `metrics` event's `data.execution`, or the same
 * key on a saved response's `metadata` — same dict, see `TurnMetrics.
 * execution`'s doc comment) into the mirrored `ExecutionMetrics` shape.
 * `undefined` for anything older or malformed — additive, never required.
 */
export function executionMetricsFrom(raw: unknown): ExecutionMetrics | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  return {
    schemaVersion: num(r.schema_version) ?? 1,
    phases: phasesFrom(r.phases),
    tokens: tokensFrom(r.tokens),
    scope: str(r.scope),
    engine: engineIdentityFrom(r.engine),
    observedAt: str(r.observed_at) || null,
    notes: asArray<unknown>(r.notes).map(String).filter(Boolean),
  };
}

export function metricsFrom(meta: Record<string, unknown>): TurnMetrics {
  return {
    model: str(meta.model) || undefined,
    responseTime: num(meta.response_time),
    outputTokens: num(meta.output_tokens),
    inputTokens: num(meta.input_tokens),
    tokensPerSecond: num(meta.tokens_per_second),
    tpsSource: meta.tps_source === 'backend' ? 'backend' : meta.tps_source === 'computed' ? 'computed' : undefined,
    contextPercent: num(meta.context_percent),
    execution: executionMetricsFrom(meta.execution),
    prompt_cache: promptCacheFrom(meta.prompt_cache),
    prefix_cache: prefixCacheFrom(meta.prefix_cache),
    round_activity: roundActivityList(meta.usage_buckets),
    recovery_usage: asArray<Record<string, unknown>>(meta.recovery_usage),
    compaction_usage: asArray<Record<string, unknown>>(meta.compaction_usage),
    runId: str(meta.run_id) || str(meta.trace_id) || undefined,
    toolsOffered: toolsOfferedFrom(meta.tools_offered),
  };
}

const PREFIX_STATUSES: readonly PrefixCacheUse['status'][] = ['restored', 'saved', 'saving', 'warm', 'miss', 'off'];

function prefixCacheFrom(raw: unknown): PrefixCacheUse | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const status = PREFIX_STATUSES.find((s) => s === r.status);
  if (!status) return undefined;
  return {
    status,
    reason: str(r.reason) || undefined,
    earlierSave: r.earlier_save === 'failed' || r.earlier_save === 'discarded' ? r.earlier_save : undefined,
    slot: num(r.slot),
    prefixTokens: num(r.prefix_tokens),
    cacheN: num(r.cache_n),
    restoreMs: num(r.restore_ms),
    saveMs: num(r.save_ms),
    prefillSavedMs: num(r.prefill_saved_ms),
  };
}

function promptCacheFrom(raw: unknown): PromptCacheUse | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const rounds = num(r.rounds);
  if (!rounds) return undefined;
  return { rounds, processed: num(r.processed) ?? 0, cached: num(r.cached) ?? 0, lost_rounds: num(r.lost_rounds) ?? 0 };
}

const PHASE_DEFS: ReadonlyArray<{ phase: PhaseKey; get: (p: ExecutionPhases) => MetricValue }> = [
  { phase: 'queue_wait_ms', get: (p) => p.queueWaitMs },
  { phase: 'load_ms', get: (p) => p.loadMs },
  { phase: 'prefill_ms', get: (p) => p.prefillMs },
  { phase: 'generation_ms', get: (p) => p.generationMs },
  { phase: 'tools_ms', get: (p) => p.toolsMs },
  { phase: 'total_ms', get: (p) => p.totalMs },
];

/** Every phase whose duration can, in principle, overlap another rather
 *  than run strictly after it (`docs/api/execution_metrics.md` — the same
 *  three `_coherence_notes` in `src/execution_metrics.py` sums). */
const OVERLAPPING_PHASES: readonly PhaseKey[] = ['prefill_ms', 'generation_ms', 'tools_ms'];

/** Guards against float rounding flagging phases that sum to within a
 *  millisecond of `total_ms` — mirrors `src/execution_metrics.py`'s own
 *  `_OVERLAP_EPSILON_MS`, not a second, independently-tuned threshold. */
const OVERLAP_EPSILON_MS = 1;

export interface TimelineBar {
  phase: PhaseKey;
  valueMs: number;
  /** Never `absent` — a phase with that source never becomes a bar; see
   *  `absentPhases` instead. */
  source: 'observed_client' | 'reported_engine' | 'computed' | 'inferred';
  /** Relative to `total_ms`, NOT clamped to 100 — a phase that legitimately
   *  overlapped another (see `overlap`) can read over 100%, and rescaling
   *  it down to fit would quietly invent a precision the clocks do not
   *  have. A renderer may cap the drawn box's width for layout sanity, but
   *  must keep showing the true `valueMs` and must not use this field to
   *  "correct" that number. */
  widthPercent: number;
}

export interface Timeline {
  bars: TimelineBar[];
  /** Phase keys with no bar, in the same fixed order as `bars` would use —
   *  `absent` never draws, not even a zero-length one (see `MetricValue`'s
   *  doc comment: a zero-width bar reads as "0ms", which is a different,
   *  false claim from "not observed"). */
  absentPhases: PhaseKey[];
  /** `prefill + generation + tools` exceeds `total` (by more than
   *  `OVERLAP_EPSILON_MS`) — the phases are not additive, never corrected
   *  by shrinking one to fit. Independent of `notes`: this is recomputed
   *  from the same phases a caller already has, not merely a check for
   *  whether the server's own note string is present. */
  overlap: boolean;
  notes: string[];
  tokens: ExecutionTokens;
  engine: EngineIdentity | null;
}

/**
 * `ExecutionMetrics` → the pure view-model a "why did it take this long"
 * timeline draws from: one bar per non-`absent` phase (width scaled to
 * `total_ms`), the phases that have no bar at all, and whether the
 * observed phases overlap. No `t()`/formatting here — this stays a plain
 * adapter helper (`studio/checks/execution_timeline.check.mjs`,
 * `tests/test_inf03_timeline_js.py`) so a component can test its labels and
 * this can be tested without one.
 */
export function timelineBars(execution: ExecutionMetrics): Timeline {
  const { phases } = execution;
  const totalMv = phases.totalMs;
  const totalValue = totalMv.value ?? 0;

  const bars: TimelineBar[] = [];
  const absentPhases: PhaseKey[] = [];
  for (const { phase, get } of PHASE_DEFS) {
    const mv = get(phases);
    if (mv.source === 'absent' || mv.value === null) {
      absentPhases.push(phase);
      continue;
    }
    const widthPercent = totalValue > 0 ? (mv.value / totalValue) * 100 : mv.value > 0 ? 100 : 0;
    bars.push({ phase, valueMs: mv.value, source: mv.source, widthPercent });
  }

  const summed = OVERLAPPING_PHASES.reduce((acc, phase) => {
    const mv = PHASE_DEFS.find((d) => d.phase === phase)!.get(phases);
    return mv.source === 'absent' || mv.value === null ? acc : acc + mv.value;
  }, 0);
  const overlap = totalMv.source !== 'absent' && totalMv.value !== null && summed > totalMv.value + OVERLAP_EPSILON_MS;

  return { bars, absentPhases, overlap, notes: execution.notes, tokens: execution.tokens, engine: execution.engine };
}

/* ── Sessions ── */

interface RawSession {
  id: string;
  name?: string;
  model?: string;
  endpoint_url?: string;
  mode?: string | null;
  message_count?: number;
  last_message_at?: string | null;
  created_at?: string | null;
  folder?: string | null;
  is_important?: boolean;
  forked_from?: string | null;
  has_documents?: boolean;
  has_images?: boolean;
  total_tokens?: number;
}


/** Merge fork lineage into a parents map for sidebar indentation.
 *  Side-thread parents win when both exist (structural excursos stay primary). */
export function mergeForkParents(
  sessions: { id: string; forkedFrom?: string | null }[],
  parents: Record<string, string>,
): Record<string, string> {
  const out: Record<string, string> = { ...parents };
  const ids = new Set(sessions.map((s) => s.id));
  for (const s of sessions) {
    const parent = s.forkedFrom;
    if (!parent || parent === s.id || !ids.has(parent)) continue;
    if (!out[s.id]) out[s.id] = parent;
  }
  return out;
}

/** `mine` leaves out what machines opened, `apps` is only that, and `app` that of one of them; without it, everything. */
export async function listSessions(signal?: AbortSignal, scope: { origin?: 'mine' | 'apps'; app?: string } = {}): Promise<ChatSession[]> {
  const query = new URLSearchParams(Object.entries(scope).filter((entry): entry is [string, string] => Boolean(entry[1])));
  const raw = asArray<RawSession>(await getJson<unknown>(`/api/sessions${query.size ? `?${query}` : ''}`, signal));
  return raw
    .map((s) => ({
      id: s.id,
      name: s.name?.trim() || t('Untitled'),
      model: s.model ?? '',
      endpointUrl: s.endpoint_url ?? '',
      mode: (s.mode === 'agent' || s.mode === 'chat' ? s.mode : null) as ChatSession['mode'],
      messageCount: s.message_count ?? 0,
      lastMessageAt: s.last_message_at ?? null,
      createdAt: s.created_at ?? null,
      folder: s.folder ?? null,
      isImportant: Boolean(s.is_important),
      hasDocuments: Boolean(s.has_documents),
      hasImages: Boolean(s.has_images),
      totalTokens: typeof s.total_tokens === 'number' ? s.total_tokens : 0,
      forkedFrom: typeof s.forked_from === 'string' && s.forked_from ? s.forked_from : null,
      hoardOrigin: (s as RawSession & { hoard_origin?: ChatSession['hoardOrigin'] }).hoard_origin || null,
      origin: (s as RawSession & { origin?: ChatSession['origin'] }).origin || null,
    }))
    .sort((a, b) => (b.lastMessageAt ?? '').localeCompare(a.lastMessageAt ?? ''));
}

export interface SessionOrigins {
  mine: number;
  apps: number;
  by_app: { kind: string; name: string; count: number; last_message_at: string | null }[];
}

/** How many conversations are the person's and how many each app, task or job opened. */
export const sessionOrigins = (signal?: AbortSignal) => getJson<SessionOrigins>('/api/sessions/origins', signal);

/**
 * F3 (CONTRATO_CABLES2): a `system` row is kept ONLY when it is a condensed
 * summary (`metadata.condensed === true`) or the summary of messages that are
 * still in the chat (`metadata.fold_id`, `core/message_folds.py`). A summary
 * from before those messages were kept has nothing to unfold and stays
 * filtered out, and so does any other `system` row (there is nothing else to
 * show; the model's own system prompt never lives in `history`).
 *
 * `index` is assigned BEFORE the filter runs — the position in the SERVER's
 * own history, the same 0-based counting `anchor_index`/`truncate` already
 * use — never the position in this function's filtered/returned array.
 * `Studio.tsx::turnsFromHistory` reads `m.index` straight off this for its
 * own `historyIndex` rather than re-numbering the (further-filtered) list it
 * builds turns from; see that function's own doc comment for the bug this
 * fixes when a condensed row sits ahead of a later turn.
 */
export async function loadHistory(
  sessionId: string,
  signal?: AbortSignal,
  fresh = false,
): Promise<{ name: string; model: string; endpointUrl: string; history: HistoryMessage[] }> {
  const raw = await getJson<{ name?: string; model?: string; endpoint_url?: string; history?: unknown }>(
    `/api/history/${encodeURIComponent(sessionId)}`,
    signal,
    fresh,
  );
  const history = asArray<Partial<HistoryMessage>>(raw.history)
    .map((m, index) => ({ m, index }))
    .filter(({ m }) => {
      if (m.role === 'user' || m.role === 'assistant') return true;
      if (m.role === 'system') {
        const meta = (m.metadata && typeof m.metadata === 'object' ? m.metadata : {}) as Record<string, unknown>;
        return meta.condensed === true || (meta.compacted === true && Boolean(meta.fold_id));
      }
      return false;
    })
    .map(({ m, index }) => ({
      role: m.role as 'user' | 'assistant' | 'system',
      content: str(m.content),
      metadata: (m.metadata && typeof m.metadata === 'object' ? m.metadata : {}) as Record<
        string,
        unknown
      >,
      index,
    }));
  return { name: raw.name ?? '', model: raw.model ?? '', endpointUrl: raw.endpoint_url ?? '', history };
}

/** Native runtime result, independent of whether an assistant was saved. */
export interface NativeTurnStatus {
  sessionId: string;
  runId: string;
  state: string;
  active: boolean;
  error?: Record<string, unknown>;
}

export async function loadTurnStatus(
  sessionId: string,
  signal?: AbortSignal,
  runId?: string,
): Promise<NativeTurnStatus | null> {
  const query = runId ? `?run_id=${encodeURIComponent(runId)}` : '';
  let raw: Record<string, unknown>;
  try {
    raw = await getJson(`/api/hoard-copilot/turns/${encodeURIComponent(sessionId)}/status${query}`, signal);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
  const identity = str(raw.run_id);
  if (raw.session_id !== sessionId || !/^[0-9a-f]{32}$/.test(identity) || (runId && identity !== runId)) return null;
  return {
    sessionId, runId: identity, state: str(raw.state ?? raw.status), active: raw.active === true,
    error: raw.error && typeof raw.error === 'object' && !Array.isArray(raw.error)
      ? raw.error as Record<string, unknown> : undefined,
  };
}

/**
 * The todowrite list the agent keeps for this chat (`GET /api/agent/progress/{id}`).
 * Empty when the session has none yet, or the request fails — the Progress
 * panel treats that as "nothing to restore", never as an error banner.
 */
export async function loadAgentProgress(sessionId: string, signal?: AbortSignal): Promise<Todo[]> {
  try {
    const raw = await getJson<{ todos?: unknown }>(
      `/api/agent/progress/${encodeURIComponent(sessionId)}`,
      signal,
    );
    return todosFrom(raw.todos);
  } catch {
    return [];
  }
}

/**
 * The legacy sidebar creates a session with a name, a route and
 * skip_validation so the server does not probe /v1/models on every new
 * chat. Same call, same fields (static/js/sessions.js).
 */
export async function createSession(
  name: string,
  route: ModelRoute | null,
): Promise<string> {
  const fd = new FormData();
  fd.append('name', name);
  fd.append('endpoint_url', route?.endpointUrl ?? '');
  fd.append('model', route?.model ?? '');
  fd.append('skip_validation', 'true');
  if (route?.endpointId) fd.append('endpoint_id', route.endpointId);
  const response = await fetch('/api/session', {
    method: 'POST',
    body: fd,
    credentials: 'same-origin',
  });
  if (!response.ok) throw new ApiError(`/api/session responded ${response.status}`, response.status);
  const payload = (await response.json()) as { id?: string };
  if (!payload.id) throw new ApiError('/api/session returned no id', 500);
  return payload.id;
}

/* ── Models ── */

interface RawModelItem {
  url?: string;
  endpoint_id?: string;
  endpoint_name?: string;
  endpoint_kind?: string;
  models?: string[];
  models_display?: string[];
  model_type?: string;
}

export async function listModels(signal?: AbortSignal, refresh = false): Promise<ModelRoute[]> {
  const raw = await getJson<{ items?: unknown }>(`/api/models?background=false${refresh ? '&refresh=true' : ''}`, signal);
  const routes: ModelRoute[] = [];
  for (const item of asArray<RawModelItem>(raw.items)) {
    if (item.model_type && item.model_type !== 'llm') continue;
    const endpointId = item.endpoint_id ?? '';
    for (const model of item.models ?? []) {
      routes.push({
        id: `${endpointId}::${model}`,
        model,
        endpointId,
        endpointName: item.endpoint_name ?? item.url ?? 'endpoint',
        endpointUrl: item.url ?? '',
        kind: item.endpoint_kind ?? 'remote',
      });
    }
  }
  return routes;
}

/* ── The stream ── */

/** The header both `/api/chat_stream` and `/api/chat/resume` answer with,
 *  and the one `/api/chat/stop` demands before it cancels anything. */
export const RUN_ID_HEADER = 'X-Odysseus-Run-Id';

/** Explicit Stop cancels a pending send; closing a view only detaches it. */
export const STOP_CHAT_ABORT = Symbol('stop-chat');

/** Set on a `/api/chat_stream` response that answered a duplicate
 *  `client_message_id` from the outbox instead of starting a new turn
 *  (UX-02/TASK-03) — a live reconnect or a replayed final state, never a
 *  fresh generation. */
export const IDEMPOTENT_REPLAY_HEADER = 'X-Faustus-Idempotent-Replay';

// ---------------------------------------------------------------------------
// client_message_id outbox (UX-02/TASK-03)
//
// A send is a promise the server hasn't answered yet: the fetch can be lost
// to a dropped connection, and a reload mid-send loses the in-memory guard
// that stops a double click. Both look identical from here — "I sent this
// and do not know whether it landed" — so both get the same answer: an entry
// in localStorage, keyed by session, written BEFORE the request goes out and
// cleared the moment a response comes back (the server received it, whatever
// the stream does after that). An entry still `sending` after a reload is
// exactly the case worth retrying, and it retries with the SAME id — never a
// new one, so the server's outbox (src/chat_outbox.py) recognises it as the
// same turn instead of starting a second one.
// ---------------------------------------------------------------------------

export interface OutboxEntry {
  id: string;
  text: string;
  /** Upload ids already on the server (`/api/upload`), not full Attachment
   *  objects — enough to resend the same turn, not to redraw its thumbnails. */
  attachments: string[];
  status: 'sending' | 'acked';
  /** How the send was made (mode, privacy and agent switches), so a recovery
   *  resends the same turn and never a plain chat or a remembered one. */
  request?: OutboxRequest;
}

const OUTBOX_REQUEST_KEYS = [
  'mode', 'planMode', 'allowBash', 'allowWebSearch', 'useRag', 'useResearch', 'workspace', 'route',
  'genOverrides', 'thinkMode', 'reasoningEffort', 'initialResponseTimeoutS', 'thinkingEnabled',
  'incognito', 'autonomyPreset', 'contextOverrides', 'docContext', 'noMemory', 'noSkills',
  'inputTokenBudget', 'presetId', 'behaviorMode', 'activeDocId',
] as const;

export type OutboxRequest = Pick<SendOptions, (typeof OUTBOX_REQUEST_KEYS)[number]>;

function outboxRequest(options: SendOptions): OutboxRequest {
  const request: Record<string, unknown> = {};
  for (const key of OUTBOX_REQUEST_KEYS) {
    if (options[key] !== undefined) request[key] = options[key];
  }
  return request as unknown as OutboxRequest;
}

function outboxKey(sessionId: string): string {
  return `faustus_chat_outbox_${sessionId}`;
}

/** Incognito sends are recovered from memory only: nothing about them (text,
 *  documents, switches) is written to the browser's durable storage. */
const privateOutbox = new Map<string, OutboxEntry>();

function readOutbox(sessionId: string): OutboxEntry | null {
  const kept = privateOutbox.get(sessionId);
  if (kept) return kept;
  try {
    const raw = localStorage.getItem(outboxKey(sessionId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<OutboxEntry> | null;
    if (!parsed || typeof parsed.id !== 'string' || typeof parsed.text !== 'string') return null;
    return {
      id: parsed.id,
      text: parsed.text,
      attachments: Array.isArray(parsed.attachments) ? parsed.attachments.map(String) : [],
      status: parsed.status === 'acked' ? 'acked' : 'sending',
      ...(parsed.request && typeof parsed.request === 'object' &&
        (parsed.request.mode === 'chat' || parsed.request.mode === 'agent')
        ? { request: parsed.request } : {}),
    };
  } catch {
    return null; // private mode, or corrupted JSON — treat as nothing pending
  }
}

function writeOutbox(sessionId: string, entry: OutboxEntry): void {
  if (entry.request?.incognito) {
    privateOutbox.set(sessionId, entry);
    try {
      localStorage.removeItem(outboxKey(sessionId));
    } catch {
      /* private mode */
    }
    return;
  }
  privateOutbox.delete(sessionId);
  try {
    localStorage.setItem(outboxKey(sessionId), JSON.stringify(entry));
  } catch {
    /* private mode: retry-on-reload becomes best-effort, not the send itself */
  }
}

/** Drop the session's outbox entry, if any — a response arrived (acked), or
 *  the send was cancelled on purpose (Stop), so there is nothing to retry. */
export function clearOutboxFor(sessionId: string, expectedId?: string): void {
  const kept = privateOutbox.get(sessionId);
  if (kept && (expectedId === undefined || kept.id === expectedId)) privateOutbox.delete(sessionId);
  try {
    if (expectedId !== undefined && readOutbox(sessionId)?.id !== expectedId) return;
    localStorage.removeItem(outboxKey(sessionId));
  } catch {
    /* private mode */
  }
}

/** The saved conversation holds the pending send, recognised by the
 *  client_message_id the server keeps in the message metadata: it landed
 *  while its view was closed, so there is nothing left to resend. Words are
 *  never compared: a saved message without an id (older server or history)
 *  settles nothing, and a resend stays safe because the server answers a
 *  repeated id with the original turn. */
export function settleLandedOutbox(
  sessionId: string, turns: readonly { role: string; clientId?: string; steer?: boolean }[],
): boolean {
  const pending = pendingOutboxFor(sessionId);
  if (!pending) return false;
  if (!turns.some((turn) => turn.role === 'user' && !turn.steer && turn.clientId === pending.id)) return false;
  clearOutboxFor(sessionId, pending.id);
  return true;
}

/** An unacknowledged send left over from a reload or a dropped connection —
 *  the "still checking" case a screen retries with the SAME id, never a new
 *  one. `null` in the ordinary case: nothing pending. */
export function pendingOutboxFor(sessionId: string): OutboxEntry | null {
  const entry = readOutbox(sessionId);
  return entry && entry.status === 'sending' ? entry : null;
}

/** A fresh client-side id for a send or a steer. */
export function newClientId(): string {
  return newClientMessageId();
}

function newClientMessageId(): string {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  } catch {
    /* fall through to the timestamp form below */
  }
  return `cid_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
}

/** UX-07: what ContextPanel.tsx lets a person change for one turn. Every
 *  field narrows what a normal turn would send — there is no field here that
 *  can pull in something the global settings would not already offer, only
 *  ways to leave part of it out or pin a specific source. */
export interface ContextOverrides {
  /** `@file` paths (or other manifest source ids) excluded from THIS turn,
   *  including derived summaries/caches that still contain them — the server
   *  side of that guarantee lives in the context engine, not here. */
  excludeSources?: string[];
  /** Source ids explicitly kept in even if a budget cut would drop them. */
  pinSources?: string[];
  excludeProjectMemory?: boolean;
  excludeSkills?: boolean;
}

export function hasContextOverrides(overrides: ContextOverrides): boolean {
  return Boolean(
    overrides.excludeSources?.length ||
    overrides.pinSources?.length ||
    overrides.excludeProjectMemory ||
    overrides.excludeSkills,
  );
}

/** W3-A: a `{doc, ranges, quote}` reference collected via `docSession.ts`'s
 *  `sendComposerContext`/`COMPOSER_CONTEXT_EVENT` (CMP-03) and shown as a
 *  removable chip in `Composer.tsx` — travels with the turn as its OWN
 *  field, never inlined into `message` as though the quoted text were
 *  something the human typed. Additive, same posture as `contextOverrides`
 *  above: a server that does not yet read `doc_context` simply ignores the
 *  unknown form field (`ContextPanel.tsx`'s own doc comment describes the
 *  identical gap for its field, closed later by `chat_routes.py`, outside
 *  this lot's file scope) — wiring `Composer.tsx`'s `Knobs.docContext`
 *  through to this field is the orchestrator's job. */
export interface DocContextRef {
  docId: string;
  docTitle: string;
  ranges: { start: number; end: number }[];
  action: string;
  quotes: string[];
}

export interface SendOptions {
  sessionId: string;
  message: string;
  mode: 'chat' | 'agent';
  planMode?: boolean;
  allowBash?: boolean;
  allowWebSearch?: boolean;
  useRag?: boolean;
  /** Suppress automatic personal-memory retrieval without hiding project context. */
  noMemory?: boolean;
  noSkills?: boolean;
  inputTokenBudget?: number;
  /** Deep Research before answering: several rounds of search and reading (`use_research`). */
  useResearch?: boolean;
  workspace?: string;
  route?: ModelRoute | null;
  /** Upload ids from /api/upload. */
  attachments?: string[];
  /** Per-session sampling knobs (/temp, /maxtokens…), validated server-side. */
  genOverrides?: Record<string, number | boolean>;
  /** Lot T: the composer's reasoning mode (auto/fast/think/deep). */
  thinkMode?: string;
  /** The model's own reasoning level picked in the composer (low/medium/xhigh…). */
  reasoningEffort?: string;
  initialResponseTimeoutS?: number;
  /**
   * Independent Thinking switch (backend applies it after effort/mode so a
   * stored effort level cannot silently turn thinking back on). `null`/omit
   * leaves Auto/modes alone; only send when the engine exposes thinking_toggle.
   */
  thinkingEnabled?: boolean | null;
  /** Answering a tool approval: the message goes empty and these travel. */
  approval?: { id: string; decision: 'approve' | 'approve_action' | 'approve_task' | 'approve_workspace' | 'deny' };
  /** `/agents`: the delegation travels as its own field; the server swaps
   *  it in for the model and keeps `message` as the readable label. */
  delegateTasks?: Delegation;
  /** Nobody mode: nothing is persisted and memory tools stay closed. */
  incognito?: boolean;
  /** TASK-06: 'supervised' | 'bounded_autonomous' | 'read_only' — how far this
   *  turn may go before it must stop and check in (src/autonomy_budget.py).
   *  Omitted (or any other value) behaves exactly as before: the server
   *  defaults to 'supervised'. Only meaningful in agent mode. */
  autonomyPreset?: string;
  /** UX-07: per-turn context overrides picked in ContextPanel.tsx — pins and
   *  exclusions the sender wants for THIS turn only, without touching any
   *  global memory/project/skills setting. Sent as `context_overrides` so a
   *  server that already understands it (routes/chat_routes.py, outside this
   *  lot's owned files) can apply and echo it in the context ledger; a server
   *  that does not yet look at this field ignores an unknown form field, so
   *  older and newer clients both keep working against it either way. */
  contextOverrides?: ContextOverrides;
  /** W3-A: document context chips still attached in the composer when this
   *  turn was sent — see `DocContextRef`'s doc comment. */
  docContext?: DocContextRef[];
  /** A preset id from /api/presets (system prompt + sampling). */
  presetId?: string;
  /** The document open in the panel, so the model sees what you see. */
  activeDocId?: string;
  /** Compare pane: no memory, no documents, only the tools the mode allows (`compare_mode`). */
  compare?: boolean;
  /** The run's opaque id, as soon as the server answers: Stop needs it. */
  onRunId?: (runId: string | null) => void;
  signal?: AbortSignal;
  /** Reuse an existing id instead of minting one — retrying an
   *  unacknowledged send from `pendingOutboxFor` MUST pass its id back here;
   *  a fresh one would start a second turn instead of reconnecting to it. */
  clientMessageId?: string;
  /** CALL-07/TASK-04: answering a specific ask_user question — AskUser.questionId
   *  from the card being answered. The server checks it against the question
   *  it actually opened before the turn starts; absent, this send behaves
   *  exactly like a plain message (todo como hoy). */
  questionId?: string;
  /** The stable `AskOption.id`s the user picked, alongside `questionId`.
   *  Omitted (or empty) for a free-text answer. */
  optionIds?: string[];
  /** PENDIENTES.md M1 / this lote: `AskUser.revision` from the card being
   *  answered — the revision this question was at when it was rendered.
   *  The server checks it against the CURRENT revision before resolving
   *  (`routes/chat_routes.py`'s `_parse_question_revision`, already live —
   *  see `tests/test_l61_ux_ask_user_revision.py`) and answers 409
   *  `stale_revision` on a mismatch, surfaced by `questionRejectionMessage`
   *  below. Omitted exactly like `questionId` when there is nothing to
   *  check (a plain send, or a server that never put one on the card). */
  revision?: number;
  /** CONTRATO_MODOS Lote B: a behaviour mode id for THIS turn only — sent
   *  only for the very first message of a session that does not exist yet
   *  (Studio.tsx's `send()`), since the request body is the only place that
   *  id can travel before `setSessionMode` has anywhere to persist it to.
   *  Every later turn in that same session relies on the server's own
   *  session-level resolution (`src/behavior_modes.py::resolve`) instead —
   *  see `docs/api/behavior_modes.md`'s precedence. */
  behaviorMode?: string;
}

export interface DelegationTask {
  name: string;
  instruction: string;
  files?: string[];
  model?: string;
}

export interface Delegation {
  tasks: DelegationTask[];
  parallel: boolean;
  reviewer: boolean;
}

function timezoneHeaders(): Record<string, string> {
  let name = '';
  try {
    name = Intl.DateTimeFormat().resolvedOptions().timeZone ?? '';
  } catch {
    name = '';
  }
  return {
    'X-Tz-Offset': String(-new Date().getTimezoneOffset()),
    'X-Tz-Name': name,
  };
}

/** Only a raster data: URL may become an <img src>; the legacy renderer's
 *  safeToolScreenshotSrc applies the same rule (XSS through SVG/HTML). */
export function safeFrameSrc(raw: unknown): string {
  const src = String(raw ?? '').trim();
  return /^data:image\/(?:png|jpe?g|gif|webp);base64,[a-z0-9+/=\s]+$/i.test(src) ? src : '';
}

function frameFrom(raw: Record<string, unknown>): BrowserFrame | null {
  const src = safeFrameSrc(raw.screenshot);
  if (!src) return null;
  const tool = str(raw.tool);
  const source = raw.source === 'desktop' || /^desktop_/.test(tool) ? 'desktop' : 'browser';
  return {
    src,
    url: str(raw.url).slice(0, 2048),
    title: (str(raw.title) || (source === 'desktop' ? t('Desktop') : '')).slice(0, 300),
    tool,
    source,
    at: Date.now(),
  };
}

/** The server names the file of a diff with its last part alone: the whole path is in what was asked, or in the diff's own head. */
function diffPath(name: string, command: string, text: string): string {
  if (/[\\/]/.test(name)) return name;
  const asked = /^\s*\{/.test(command) ? /"(?:path|file_path|file)"\s*:\s*"((?:[^"\\]|\\.)*)"/.exec(command)?.[1].replace(/\\(["\\/])/g, '$1') : command.split('\n')[0].trim();
  const head = /^\+\+\+ b\/(.+)$/m.exec(text)?.[1].trim();
  return [asked, head].find((path) => path && path.split(/[\\/]/).pop() === name) ?? name;
}

export function diffFrom(raw: unknown, command = ''): StepDiff | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const d = raw as Record<string, unknown>;
  const text = str(d.text);
  if (!text) return undefined;
  return {
    text,
    file: diffPath(str(d.file, 'diff'), command, text),
    added: num(d.added) ?? 0,
    removed: num(d.removed) ?? 0,
    newFile: Boolean(d.new_file),
  };
}

/** CALL-03 passthrough: the wire's `argument_errors` on a `tool_output`
 *  event, same field names `_validate_native_tool_call` (src/agent_loop.py)
 *  attaches to both the live event and the persisted `tool_events[i]` entry
 *  — mirrors `model.ts`'s `argumentRepairFields` mapping so both readers of
 *  this shape agree on it. */
function argumentErrorsFrom(raw: unknown): { field: string; kind: string; detail: string }[] | undefined {
  const errors = asArray<Record<string, unknown>>(raw)
    .map((e) => ({ field: str(e.field), kind: str(e.kind), detail: str(e.detail) }))
    .filter((e) => e.field);
  return errors.length ? errors : undefined;
}

/** CALL-03 passthrough: the wire's `repairs` on a `tool_output` event —
 *  the bounded, same-meaning fixes `repair_tool_arguments` actually applied
 *  before the call ran. `from`/`to` are left as-is (their type depends on
 *  the field being repaired), same as `model.ts`'s own mapping. */
function repairsFrom(raw: unknown): { field: string; from: unknown; to: unknown; reason: string }[] | undefined {
  const repairs = asArray<Record<string, unknown>>(raw)
    .map((r) => ({ field: str(r.field), from: r.from, to: r.to, reason: str(r.reason) }))
    .filter((r) => r.field);
  return repairs.length ? repairs : undefined;
}

/** Lote 50 (BENCH-03 wiring): the wire's `evidence_refs` on a `tool_output`
 *  event — `EvidenceRef.to_mapping()` shapes, kept as-is (same posture as
 *  `adapters/evidence.ts`'s own `resolutionFrom`) rather than narrowed, so a
 *  field this reducer does not read yet is not silently dropped. */
function evidenceRefsFrom(raw: unknown): EvidenceRef[] | undefined {
  const refs = asArray<Record<string, unknown>>(raw)
    .filter((r) => typeof r.evidence_id === 'string' && r.evidence_id) as unknown as EvidenceRef[];
  return refs.length ? refs : undefined;
}

/** #255: what a `run_code` call's `allowed_hosts` meant for that run. */
export interface NetworkSummary {
  /** `null` is not sent; an empty list means no network at all. */
  hosts: string[];
  enforcement: string;
  hardBoundary: boolean;
  allowed: number;
  denied: number;
  deniedTargets: string[];
}

function networkFrom(raw: unknown): NetworkSummary | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const enforcement = str(r.enforcement);
  if (!enforcement || !Array.isArray(r.allowed_hosts)) return undefined;
  return {
    hosts: (r.allowed_hosts as unknown[]).map((h) => str(h)).filter(Boolean),
    enforcement,
    hardBoundary: r.hard_boundary === true,
    allowed: num(r.requests_allowed) ?? 0,
    denied: num(r.requests_denied) ?? 0,
    deniedTargets: asArray<unknown>(r.denied_targets).map((h) => str(h)).filter(Boolean),
  };
}

/** EXEC-01 passthrough: the wire's `execution_target` on a `tool_output`
 *  event (`src/native_env.py`'s `{kind, cwd, shell}` shape) — see the
 *  `tool_output` ChatEvent variant's doc comment for why this reads
 *  defensively, absent from every server today. */
function executionTargetFrom(raw: unknown): { kind: string; cwd?: string; shell?: string } | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const kind = str(r.kind);
  if (!kind) return undefined;
  return { kind, cwd: str(r.cwd) || undefined, shell: str(r.shell) || undefined };
}

/** W3-A: the wire's `anchor` on one `doc_suggestions` entry — absent from a
 *  server that predates it (same defensive-read posture as every other
 *  optional passthrough field in this file), or from a suggestion the
 *  server could not anchor to a real span at all. */
function anchorFrom(raw: unknown): DocSuggestionAnchor | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const r = raw as Record<string, unknown>;
  const quote = str(r.quote);
  if (!quote) return undefined;
  return { quote, before: str(r.before), after: str(r.after) };
}

/** `harness_summary` data, and the `harness` block history keeps. */
export function summaryFrom(data: Record<string, unknown>): HarnessSummary {
  const cs = (data.changeset && typeof data.changeset === 'object' ? data.changeset : null) as Record<string, unknown> | null;
  const verification = data.verification && typeof data.verification === 'object'
    ? (data.verification as Record<string, unknown>).outcome : undefined;
  return {
    toolCalls: num(data.tool_calls) ?? 0,
    failedCalls: num(data.failed_calls) ?? 0,
    mutations: asArray<unknown>(data.mutations).map(String),
    stopReason: str(data.stop_reason, 'complete'),
    notes: asArray<unknown>(data.notes).map(String),
    verification: verification === 'verified' || verification === 'uncertain' || verification === 'unverified'
      ? { outcome: verification } : undefined,
    checkpoint: str(data.checkpoint) || undefined,
    workspace: str(data.workspace) || undefined,
    tests: data.tests && typeof data.tests === 'object' ? (data.tests as Record<string, unknown>) : undefined,
    review: data.review && typeof data.review === 'object' ? (data.review as Record<string, unknown>) : undefined,
    canvasCheck: canvasCheckFrom(data.canvas_check),
    staticAnalysis:
      data.static_analysis && typeof data.static_analysis === 'object' ? (data.static_analysis as Record<string, unknown>) : undefined,
    uiVerify:
      data.ui_verify === 'ok' || data.ui_verify === 'ok_smoke' || data.ui_verify === 'missing' || data.ui_verify === 'skipped'
      ? data.ui_verify
      : undefined,
    changeset: cs
      ? {
          id: typeof cs.id === 'string' ? cs.id : undefined,
          stored: typeof cs.stored === 'boolean' ? cs.stored : undefined,
          verified: cs.evidence_verified === true,
          storageReason: typeof cs.storage_reason === 'string' ? cs.storage_reason : undefined,
          verdict: str(cs.verdict) || undefined,
          confidence: num(cs.confidence),
          unsupported: asArray<Record<string, unknown>>(cs.unsupported_claims).map((p) => str(p.path)),
          unclaimed: asArray<unknown>(cs.unclaimed_changes).map((p) =>
            typeof p === 'string' ? p : str((p as Record<string, unknown>).path),
          ),
          rendered: str(cs.rendered) || undefined,
        }
      : undefined,
  };
}

/** A persisted tool call (`metadata.tool_events[i]` of an assistant message). */
export interface HistoryToolEvent extends ToolOutcomeFields {
  round: number;
  tool: string;
  command: string;
  output: string;
  exitCode: number | null;
  diff?: StepDiff;
  screenshot?: string;
  docId?: string;
  ask?: AskUser;
  askResolved: boolean;
  /** The decision that closed the gate (`approve`, `approve_task`, `deny`). */
  askDecision?: string;
  subagents: SubagentPayload[];
  /** OBS-01: same `call_id` as the live `tool_output` event — see that
   *  `ChatEvent` variant's doc comment. Persisted alongside it since lote 70a. */
  callId?: string;
}

export function toolEventsFrom(meta: Record<string, unknown>): HistoryToolEvent[] {
  return asArray<Record<string, unknown>>(meta.tool_events).map((ev) => {
    const askRaw = (ev.ask_user && typeof ev.ask_user === 'object' ? ev.ask_user : null) as Record<string, unknown> | null;
    return {
      round: num(ev.round) ?? 1,
      tool: str(ev.tool, 'tool'),
      command: str(ev.command),
      output: str(ev.output),
      exitCode: num(ev.exit_code) ?? null,
      ...toolOutcomeFrom(ev),
      diff: diffFrom(ev.diff, str(ev.command)),
      screenshot: safeFrameSrc(ev.screenshot) || undefined,
      docId: str(ev.doc_id) || undefined,
      ask: askRaw
        ? {
            question: str(askRaw.question),
            description: str(askRaw.description) || undefined,
            options: askOptionsFrom(askRaw.options),
            multi: Boolean(askRaw.multi),
            kind: askRaw.kind === 'tool_approval' ? 'tool_approval' : 'question',
            approvalId: str(askRaw.approval_id) || undefined,
            questionId: str(askRaw.question_id) || undefined,
            revision: num(askRaw.revision),
          }
        : undefined,
      askResolved: Boolean(askRaw?.resolved) || Boolean(ev.approved),
      askDecision: typeof askRaw?.resolved === 'string' ? askRaw.resolved : undefined,
      subagents: asArray<SubagentPayload>(ev.subagents),
      callId: str(ev.call_id) || undefined,
    };
  });
}

/** One raw `data:` payload → zero or one typed events. */
export function decode(raw: Record<string, unknown>, sseEvent: string | null): ChatEvent | null {
  if (sseEvent === 'error') {
    // The server says `text`; older paths say `error` or `message`.
    return {
      type: 'error',
      message: serverSaid(str(raw.text ?? raw.error ?? raw.message ?? raw.detail, t('Server error'))),
      ...errorTraceFields(raw),
    };
  }
  if (typeof raw.delta === 'string') {
    return { type: 'delta', text: raw.delta, thinking: Boolean(raw.thinking) };
  }
  if (raw.type === 'response_replace') {
    const discarded = raw.discarded_thinking_chars;
    return {
      type: 'response_replace', text: str(raw.text),
      ...(typeof discarded === 'number' && Number.isSafeInteger(discarded) && discarded >= 0
        ? { discardedThinkingChars: discarded } : {}),
    };
  }
  const data = (raw.data && typeof raw.data === 'object' ? raw.data : {}) as Record<string, unknown>;
  switch (raw.type) {
    case 'tool_start':
      return {
        type: 'tool_start',
        tool: str(raw.tool, 'tool'),
        command: str(raw.command),
        fullCommand: str(raw.full_command) || undefined,
        round: num(raw.round) ?? 1,
      };
    case 'tool_progress':
      // delegate_agents reports its workers through tool_progress with a
      // `subagent` payload (src/agent_tools/subagent_tools.py).
      if (raw.subagent && typeof raw.subagent === 'object') {
        return { type: 'subagent', payload: raw.subagent as SubagentPayload };
      }
      return {
        type: 'tool_progress',
        tool: str(raw.tool, 'tool'),
        message: str(raw.message ?? raw.event),
      };
    case 'tool_output':
      return {
        type: 'tool_output',
        tool: str(raw.tool, 'tool'),
        command: str(raw.command),
        output: str(raw.output),
        exitCode: num(raw.exit_code) ?? null,
        ...toolOutcomeFrom(raw),
        diff: diffFrom(raw.diff, str(raw.command)),
        docId: str(raw.doc_id) || undefined,
        screenshot: safeFrameSrc(raw.screenshot) || undefined,
        browserUrl: str(raw.browser_url).slice(0, 2048) || undefined,
        browserTitle: str(raw.browser_title).slice(0, 300) || undefined,
        argumentErrors: argumentErrorsFrom(raw.argument_errors),
        repairs: repairsFrom(raw.repairs),
        evidenceRefs: evidenceRefsFrom(raw.evidence_refs),
        executionTarget: executionTargetFrom(raw.execution_target),
        network: networkFrom(raw.network),
        callId: str(raw.call_id) || undefined,
        durationMs: num(raw.duration_ms) ?? undefined,
        turnElapsedMs: num(raw.turn_elapsed_ms) ?? undefined,
        uiEvent: uiEventFrom(raw),
      };
    case 'browser_view': {
      const frame = frameFrom(raw);
      return frame ? { type: 'frame', frame } : null;
    }
    case 'doc_stream_open':
      return { type: 'doc_open', title: str(raw.title), language: str(raw.language) };
    case 'doc_stream_delta':
      return { type: 'doc_delta', content: str(raw.content) };
    case 'doc_update':
      return raw.doc_id
        ? {
            type: 'doc_update',
            doc: {
              id: String(raw.doc_id),
              title: str(raw.title),
              language: str(raw.language),
              version: num(raw.version) ?? 1,
              content: str(raw.content),
            },
          }
        : null;
    case 'doc_suggestions':
      return {
        type: 'doc_suggestions',
        docId: str(raw.doc_id),
        suggestions: asArray<Record<string, unknown>>(raw.suggestions)
          .map((s) => ({ id: String(s.id ?? ''), find: str(s.find), replace: str(s.replace), reason: str(s.reason), anchor: anchorFrom(s.anchor) }))
          .filter((s) => s.id && s.find),
      };
    case 'agent_step':
      return { type: 'round', round: num(raw.round) ?? 1 };
    case 'round_info': {
      const activity = roundActivityFrom(raw);
      return activity ? { type: 'round_info', activity } : null;
    }
    case 'steer':
      return {
        type: 'steer',
        text: str(raw.text),
        source: str(raw.source, 'user'),
        interrupt: Boolean(raw.interrupt),
        agentMessage: agentMessageFrom(raw.agent_message) ?? undefined,
        ...(typeof raw.client_steer_id === 'string' && raw.client_steer_id
          ? { clientSteerId: raw.client_steer_id } : {}),
      };
    // The server says the pending question has been answered — by this tab,
    // by another one, or by a continuation it is replaying. Either way the
    // card is stale and must go, or a second answer is sent for a decision
    // that has already been taken.
    case 'tool_approval_resolved':
    case 'ask_user_resolved':
      return { type: 'ask_resolved' };
    case 'ask_user':
      return {
        type: 'ask_user',
        ask: {
          question: str(data.question),
          description: str(data.description) || undefined,
          options: askOptionsFrom(data.options),
          multi: Boolean(data.multi),
          kind: data.kind === 'tool_approval' ? 'tool_approval' : 'question',
          approvalId: str(data.approval_id) || undefined,
          questionId: str(data.question_id) || undefined,
          revision: num(data.revision),
        },
      };
    // UX-02/TASK-03: `_idempotent_replay_stream` (routes/chat_routes.py)
    // replaying a turn whose true outcome this tab does not know yet.
    case 'uncertain':
      return { type: 'uncertain', status: str(raw.status) };
    case 'capabilities_changed':
      return {
        type: 'capabilities_changed',
        fromModel: str(data.from_model),
        toModel: str(data.to_model),
        lost: asArray<unknown>(data.lost).map(String).filter(Boolean),
      };
    case 'git_policy':
      return {
        type: 'git_policy',
        event: {
          action: raw.action === 'commit' || raw.action === 'push' ? raw.action : 'branch',
          ok: Boolean(raw.ok),
          branch: str(raw.branch) || undefined,
          sha: str(raw.sha) || undefined,
          detail: str(raw.detail) || undefined,
        },
      };
    case 'strategy':
      return {
        type: 'strategy',
        method: str(data.method),
        profile: str(data.profile),
        recipeId: str(data.recipe_id) || null,
        reasons: asArray<unknown>(data.reasons).map(String).filter(Boolean),
        steps: asArray<unknown>(data.steps).map(String).filter(Boolean),
        budget: data.budget && typeof data.budget === 'object' ? (data.budget as Record<string, unknown>) : {},
      };
    case 'think_mode': {
      const mode = data.mode === 'think' || data.mode === 'deep' ? data.mode : 'fast';
      return {
        type: 'think_mode',
        mode,
        requested: str(data.requested, 'auto'),
        source: str(data.source),
        reasons: asArray<unknown>(data.reasons).map(String).filter(Boolean),
        budget: num(data.budget) ?? null,
      };
    }
    case 'empty_answer':
      return {
        type: 'empty_answer',
        reason: data.reason === 'length' || data.reason === 'stopped' || data.reason === 'paused' ? data.reason : 'other',
      };
    case 'paused':
      return { type: 'paused' };
    case 'metrics': {
      const metrics = metricsFrom(data);
      // The run id travels on the outer envelope (every event carries it).
      return { type: 'metrics', metrics: { ...metrics, runId: metrics.runId || str(raw.trace_id) || undefined } };
    }
    case 'web_sources':
    case 'research_sources':
      return {
        type: 'sources',
        sources: asArray<Record<string, unknown>>(raw.data)
          .map(toWebSource)
          .filter((s) => s.url),
      };
    case 'context_receipts':
      return {
        type: 'context_receipts',
        receipts: asArray<Record<string, unknown>>(raw.data)
          .map(toContextReceipt)
          .filter((r) => r.ref),
      };
    case 'research_progress':
      return {
        type: 'research',
        phase: str(data.phase),
        round: num(data.round) ?? 0,
        totalSources: num(data.total_sources) ?? 0,
        message: str(data.message),
        startedAt: num(data.started_at) ?? 0,
        avgDuration: num(data.avg_duration) ?? 0,
        coverage: Array.isArray(data.coverage) ? data.coverage : undefined,
      };
    case 'queue_status':
      return {
        type: 'heartbeat', phase: 'waiting_model', phaseAt: 0, tool: '', round: 0,
        detail: raw.queued === true ? queueLabel(num(raw.position)) : '',
      };
    case 'run_activity':
      return {
        type: 'heartbeat',
        phase: str(data.phase, 'waiting_model'),
        phaseAt: (num(data.phase_since) ?? 0) * 1000,
        tool: str(data.tool),
        detail: queueLabel(num(data.queued_position)) || str(data.detail) || modelStateLabel(data.model_state),
        round: num(data.round) ?? 0,
      };
    case 'vram_admission': {
      const phase = str(data.phase);
      return {
        type: 'vram',
        phase,
        message: str(data.message),
        blocked: phase === 'vram_blocked' ? (vramBlockedFrom(data) ?? undefined) : undefined,
      };
    }
    case 'generated_image':
      return raw.url ? { type: 'image', url: str(raw.url) } : null;
    case 'fallback':
      return {
        type: 'fallback', answeredBy: str(raw.answered_by), selected: str(raw.selected_model),
        ...(raw.hedge === true ? { hedge: true } : {}),
      };
    case 'hedge':
      return {
        type: 'hedge', winner: str(raw.winner), outcome: str(raw.outcome),
        afterS: typeof raw.after_s === 'number' ? raw.after_s : Number(raw.after_s) || 0,
        endpoint: str(raw.answered_by_endpoint_label), model: str(raw.answered_by),
        ...(raw.hedge_kind ? { kind: str(raw.hedge_kind) } : {}),
      };
    case 'agent_terminal': {
      const failure = (data.failure && typeof data.failure === 'object' ? data.failure : {}) as Record<
        string,
        unknown
      >;
      return {
        type: 'terminal',
        failed: true,
        message: str(failure.message) || undefined,
        // trace_id/step_id/error_class travel on the outer envelope
        // (agent_runs.py stamps them on every event); error_class itself may
        // also be nested in `failure` when the terminal event carries its own.
        ...errorTraceFields({ ...raw, error_class: failure.error_class ?? raw.error_class }),
      };
    }
    case 'chat_terminal':
      return { type: 'terminal', failed: false };
    case 'error':
      return {
        type: 'error',
        message: serverSaid(str(raw.text ?? raw.error ?? raw.message, t('Server error'))),
        ...errorTraceFields(raw),
      };
    case 'progress_update':
      return {
        type: 'progress',
        todos: todosFrom(raw.todos),
      };
    case 'plan_update':
      return {
        type: 'plan',
        plan: str(data.plan),
        steps: Array.isArray(data.steps) ? data.steps : undefined,
        revision: num(data.revision),
        warnings: asArray<unknown>(data.warnings).map(String).filter(Boolean),
      };
    case 'harness_check':
      return {
        type: 'check',
        check: {
          status: str(raw.status, 'unknown'),
          round: num(raw.round),
          reasons: asArray<unknown>(raw.reasons).map(String),
          label: serverSaid(str(raw.label)) || undefined,
          model: str(raw.model) || undefined,
          detail: serverSaid(str(raw.detail ?? raw.reason ?? raw.message)) || undefined,
        },
      };
    case 'advisor_advice': {
      const advice = adviceFrom(raw);
      return advice ? { type: 'advice', advice } : null;
    }
    case 'harness_summary':
      return { type: 'summary', summary: summaryFrom(data) };
    case 'plan_tracker':
      // Long-implementation mode: a parsed plan with per-task state.
      return {
        type: 'check',
        check: {
          status: 'plan_tracker',
          round: undefined,
          reasons: [],
          label: str(raw.title) || undefined,
          detail: `${num(raw.done) ?? 0}/${num(raw.total) ?? 0}${raw.current ? ` · ${str(raw.current)}` : ''}`,
        },
      };
    case 'rewrite_policy_triggered':
      return {
        type: 'check',
        check: {
          status: 'rewrite_policy',
          round: num(raw.round),
          reasons: [],
          label: str(raw.path) || undefined,
          detail: `${str(raw.verdict)} ×${num(raw.count) ?? 0}`,
        },
      };
    case 'system_notice':
      return {
        type: 'check',
        check: {
          status: 'model_notice',
          round: num(raw.round),
          reasons: [],
          detail: serverSaid(str(raw.message ?? raw.detail)),
        },
      };
    case 'compacted':
      return { type: 'check', check: { status: 'compacted', round: num(raw.round), reasons: [] } };
    case 'context_compacted': {
      const before = num(data.tokens_before), after = num(data.tokens_after);
      return {
        type: 'check',
        check: {
          status: 'compacted', round: num(raw.round), reasons: [],
          detail: before && after && after < before ? `${Math.round(before / 1000)}k → ${Math.round(after / 1000)}k tokens` : undefined,
        },
      };
    }
    case 'loop_breaker_stop': {
      const tools = (Array.isArray(raw.tool) ? raw.tool : [raw.tool]).map((name) => str(name)).filter(Boolean);
      return { type: 'check', check: { status: 'loop_stopped', round: num(raw.round), reasons: [], detail: tools.join(', ') || undefined } };
    }
    case 'plan_coverage_gap':
      return { type: 'check', check: { status: 'plan_gap', round: num(raw.round), reasons: [], detail: asArray<unknown>(raw.uncovered).map((item) => str(item)).filter(Boolean).join(' · ') || undefined } };
    case 'teacher_takeover':
      return { type: 'check', check: { status: 'teacher_takeover', round: undefined, reasons: [], detail: str(raw.teacher_model) || undefined } };
    case 'escalation_failed':
      return { type: 'check', check: { status: 'teacher_failed', round: undefined, reasons: [], detail: str(raw.reason) || undefined } };
    case 'skill_save_failed':
      return { type: 'check', check: { status: 'skill_not_saved', round: undefined, reasons: [], detail: str(raw.reason) || undefined } };
    case 'context_ledger': {
      // The percentage is the headline; the sections are why. "The model
      // ignored my instructions" is usually 9k of tool schemas and skills
      // spent before the question ever arrived.
      const sections = asArray<Record<string, unknown>>(data.sections).map((s) => ({
        label: str(s.label),
        tokens: num(s.tokens) ?? 0,
        percent: num(s.pct ?? s.percent) ?? 0,
      }));
      const advice = asArray<Record<string, unknown>>(data.advice).map((a) => ({
        text: str(a.text),
        level: (str(a.level) || 'info') as 'info' | 'warn',
      }));
      const slimRaw = (data.tool_slim ?? {}) as Record<string, unknown>;
      return {
        type: 'context',
        percent: num(data.percent ?? data.context_percent ?? data.used_percent),
        tokens: num(data.total ?? data.tokens ?? data.used_tokens),
        window: num(data.window ?? data.context_length),
        ledger: sections.length
          ? {
              total: num(data.total) ?? 0,
              window: num(data.window ?? data.context_length) ?? 0,
              percent: num(data.percent ?? data.context_pct ?? data.context_percent) ?? 0,
              sections,
              advice,
              slim: slimRaw.slimmed
                ? { before: num(slimRaw.before) ?? 0, after: num(slimRaw.after) ?? 0, limit: num(slimRaw.limit) ?? 0 }
                : undefined,
            }
          : undefined,
      };
    }
    default:
      return null;
  }
}

/**
 * Reads one server-sent-event body and yields typed events until the server
 * says [DONE] (or the body ends).
 *
 * Shared by the POST that starts a turn and by the GET that reconnects to one
 * already running: a detached run replays its whole buffer to a late
 * subscriber, so the same decoder rebuilds the same turn either way.
 */
async function* streamEvents(
  body: ReadableStream<Uint8Array>, onSequence?: (sequence: number) => void,
): AsyncGenerator<ChatEvent> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let sseEvent: string | null = null;
  let terminal = false;

  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newline = buffer.indexOf('\n');
      while (newline !== -1) {
        const line = buffer.slice(0, newline).replace(/\r$/, '');
        buffer = buffer.slice(newline + 1);
        newline = buffer.indexOf('\n');

        if (line.startsWith('event:')) {
          sseEvent = line.slice(6).trim();
          continue;
        }
        if (!line.startsWith('data:')) {
          if (line === '') sseEvent = null;
          continue;
        }
        const payload = line.slice(5).trim();
        if (payload === '[DONE]') {
          yield { type: 'done' };
          return;
        }
        let raw: unknown;
        try {
          raw = JSON.parse(payload);
        } catch {
          continue;
        }
        if (raw && typeof raw === 'object') {
          const record = raw as Record<string, unknown>;
          if (sseEvent === 'error' || ['error', 'agent_terminal', 'chat_terminal', 'paused', 'cancelled'].includes(String(record.type))) {
            terminal = true;
          }
          const event = decode(record, sseEvent);
          if (event) {
            if (typeof record.sequence === 'number' && Number.isSafeInteger(record.sequence) && record.sequence >= 0) {
              onSequence?.(record.sequence);
            }
            yield event;
          }
        }
        sseEvent = null;
      }
    }
  } finally {
    reader.releaseLock();
  }
  if (!terminal) {
    yield {
      type: 'error',
      interruptedStream: true,
      errorClass: 'transport.incomplete_stream',
      message: t('The connection ended before the turn completed. What arrived is kept; reconnect to the running turn.'),
    };
  }
  yield { type: 'done' };
}

/**
 * CALL-07/TASK-04: localizes the `reason` the server gives for refusing an
 * ask_user answer (src/question_store.py's resolve outcomes), for the
 * `question_not_resolved` 409 from `/api/chat_stream`. Unknown reasons fall
 * back to a generic message rather than showing the raw server string.
 */
function questionRejectionMessage(reason: string): string {
  switch (reason) {
    case 'cancelled':
      return t('This question was replaced by a newer one — it can no longer be answered.');
    case 'stale_revision':
      return t('The plan changed since this question was asked — please answer the latest one.');
    case 'already_answered':
      return t('This question was already answered.');
    case 'expired':
      return t('This question has expired — please continue in a new turn.');
    case 'not_found':
      return t('This question no longer exists.');
    default:
      return t('This question can no longer be answered.');
  }
}

/**
 * Sends one turn and yields typed events until the server says [DONE].
 * The caller keeps an AbortController: aborting the fetch closes the
 * stream on our side, and `stopChat` tells the server to stop generating.
 */
export async function* sendTurn(options: SendOptions): AsyncGenerator<ChatEvent> {
  // Approvals, delegations and compare panes are not "a message the user
  // typed" in the sense a reload should retry: an approval is single-use at
  // the server regardless, a delegation has no plain-text form to resend,
  // and a compare pane is explicitly not resumable (routes/chat_routes.py —
  // "there's nothing to resume" for compare_mode). Only a plain send gets an
  // outbox entry and the id that comes with one.
  const trackOutbox = !options.approval && !options.delegateTasks && !options.compare;
  const clientMessageId = options.clientMessageId ?? (trackOutbox ? newClientMessageId() : '');
  if (trackOutbox && clientMessageId) {
    writeOutbox(options.sessionId, {
      id: clientMessageId,
      text: options.message,
      attachments: options.attachments ?? [],
      status: 'sending',
      request: outboxRequest(options),
    });
  }

  const fd = new FormData();
  fd.append('message', options.approval ? '' : options.message);
  fd.append('session', options.sessionId);
  fd.append('mode', options.mode);
  if (clientMessageId) fd.append('client_message_id', clientMessageId);
  if (options.planMode) fd.append('plan_mode', 'true');
  if (options.allowBash) fd.append('allow_bash', 'true');
  if (options.allowWebSearch) fd.append('allow_web_search', 'true');
  if (options.useRag) fd.append('use_rag', 'true');
  if (options.useResearch) fd.append('use_research', 'true');
  if (options.workspace) fd.append('workspace', options.workspace);
  if (options.route) {
    fd.append('selected_model', options.route.model);
    if (options.route.endpointUrl) fd.append('selected_endpoint_url', options.route.endpointUrl);
    if (options.route.endpointId) fd.append('selected_endpoint_id', options.route.endpointId);
  }
  if (options.attachments?.length) fd.append('attachments', JSON.stringify(options.attachments));
  if (options.genOverrides && Object.keys(options.genOverrides).length) {
    fd.append('gen_overrides', JSON.stringify(options.genOverrides));
  }
  if (options.thinkMode) fd.append('think_mode', options.thinkMode);
  if (options.reasoningEffort) fd.append('reasoning_effort', options.reasoningEffort);
  if (options.initialResponseTimeoutS != null) fd.append('initial_response_timeout_s', String(options.initialResponseTimeoutS));
  if (typeof options.thinkingEnabled === 'boolean') {
    fd.append('thinking_enabled', options.thinkingEnabled ? 'true' : 'false');
  }
  if (options.approval) {
    fd.append('tool_approval_id', options.approval.id);
    fd.append('tool_approval_decision', options.approval.decision);
  }
  if (options.delegateTasks) fd.append('delegate_tasks', JSON.stringify(options.delegateTasks));
  if (options.incognito) fd.append('incognito', 'true');
  if (options.autonomyPreset) fd.append('autonomy_preset', options.autonomyPreset);
  if (options.contextOverrides && hasContextOverrides(options.contextOverrides)) {
    fd.append('context_overrides', JSON.stringify(options.contextOverrides));
  }
  if (options.docContext?.length) fd.append('doc_context', JSON.stringify(options.docContext));
  if (options.noMemory || options.incognito || options.compare) fd.set('no_memory', 'true');
  if (options.noSkills) fd.set('no_skills', 'true');
  if (options.inputTokenBudget != null) fd.set('input_token_budget', String(options.inputTokenBudget));
  if (options.presetId) fd.append('preset_id', options.presetId);
  if (options.behaviorMode) fd.append('behavior_mode', options.behaviorMode);
  if (options.activeDocId) fd.append('active_doc_id', options.activeDocId);
  if (options.compare) {
    fd.append('compare_mode', 'true');
    fd.append('no_documents', 'true');
  }
  if (options.questionId) fd.append('question_id', options.questionId);
  if (options.optionIds?.length) fd.append('option_ids', JSON.stringify(options.optionIds));
  if (options.revision != null) fd.append('revision', String(options.revision));

  let response: Response;
  try {
    response = await fetch('/api/chat_stream', {
      method: 'POST',
      body: fd,
      headers: { ...timezoneHeaders(), [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
      credentials: 'same-origin',
      signal: options.signal,
    });
  } catch (error) {
    // Before headers, only an explicit Stop abandons the send. A view
    // change or transport failure leaves delivery uncertain, so keep the
    // same id for reconciliation.
    if (trackOutbox && options.signal?.reason === STOP_CHAT_ABORT) {
      clearOutboxFor(options.sessionId, clientMessageId);
    }
    throw error;
  }
  // A response — any response — means the server received the send. What
  // happens to the STREAM from here is a separate question (resumeTurn's
  // job); the send itself is no longer in doubt, so the outbox entry is done.
  if (trackOutbox) clearOutboxFor(options.sessionId, clientMessageId);
  checkVersion(response);

  // CALL-07/TASK-04: the server rejects an ask_user answer BEFORE starting a
  // turn — question_store.resolve found it cancelled (superseded by a newer
  // question), a stale revision, already answered, expired, or unknown. The
  // generic responseReason() below reads `detail`/`message`, not this
  // endpoint's `{error: 'question_not_resolved', reason, question_id}` body,
  // so it's handled here first with a localized reason instead of falling
  // through to a generic "responded 409".
  if (response.status === 409) {
    let payload: { error?: unknown; reason?: unknown } | null = null;
    try {
      payload = (await response.clone().json()) as { error?: unknown; reason?: unknown };
    } catch {
      payload = null;
    }
    if (payload && payload.error === 'question_not_resolved') {
      yield { type: 'error', message: questionRejectionMessage(String(payload.reason ?? '')) };
      yield { type: 'done' };
      return;
    }
  }

  if (!response.ok || !response.body) {
    yield { type: 'error', message: await responseReason(response, '/api/chat_stream') };
    yield { type: 'done' };
    return;
  }

  // The run's opaque identity. Stop is fail-closed on the server: without
  // this header back, `POST /api/chat/stop` refuses to cancel anything.
  options.onRunId?.(response.headers.get(RUN_ID_HEADER));
  yield* streamEvents(response.body);
}

/**
 * What the turn says when the wire broke, not the model.
 *
 * A server restart mid-turn (10-09-2026) ended the bubble with the browser's
 * own words - "Failed to fetch", "network error", "NetworkError when
 * attempting to fetch resource." - which name nothing the user can do. The
 * text that was streamed stays on screen; only the reason changes.
 */
export function streamFailureMessage(error: unknown): string {
  const raw = error instanceof Error ? error.message : String(error ?? '');
  const wire = error instanceof TypeError
    || /failed to fetch|network ?error|load failed|connection (was )?(reset|closed|refused|lost)|ERR_(CONNECTION|NETWORK|EMPTY)|socket hang up|aborted by the server/i.test(raw);
  if (wire) return t('The connection to the server dropped mid-turn. What arrived is kept; if the server restarted, send the message again.');
  return raw || t('The turn ended with an error.');
}

/**
 * Reconnects to a run that is still going server-side.
 *
 * A turn does not belong to the tab that started it: the server keeps the
 * run alive when the SSE client goes away (closed tab, a walk to another
 * screen) and replays its whole buffer to whoever subscribes next. Yields
 * nothing at all when there is no live run for the session — that is the
 * normal answer, not a failure.
 */
export async function* resumeTurn(
  sessionId: string,
  options: {
    signal?: AbortSignal;
    onRunId?: (runId: string | null) => void;
    /**
     * QA-09: the last `sequence` this tab already decoded from this run's
     * stream (see the `sequence` field every event now carries). Passed as
     * `?cursor=` so the server replays only what's newer instead of the
     * whole buffer again — omit it for the original full-replay behavior,
     * unchanged for any caller that doesn't know about cursors yet.
     */
    cursor?: number;
    onSequence?: (sequence: number) => void;
    runId?: string;
  } = {},
): AsyncGenerator<ChatEvent> {
  const params = new URLSearchParams();
  if (options.cursor != null) params.set('cursor', String(options.cursor));
  if (options.runId) params.set('run_id', options.runId);
  const qs = params.size ? `?${params}` : '';
  let response: Response;
  try {
    response = await fetch(`/api/chat/resume/${encodeURIComponent(sessionId)}${qs}`, {
      credentials: 'same-origin',
      signal: options.signal,
      headers: { [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
    });
  } catch (error) {
    if (options.signal?.aborted) return;
    throw error;
  }
  if (response.status >= 500) throw new Error(`Resume failed (${response.status})`);
  if (!response.ok || !response.body) return;
  checkVersion(response);
  options.onRunId?.(response.headers.get(RUN_ID_HEADER));
  yield* streamEvents(response.body, options.onSequence);
}

/** What is alive right now, for the whole account, in one call. */
export interface RunActivityDetail {
  runId: string;
  phase: string;
  phaseSince: number;
  lastEventAt: number;
  serverAliveAt: number;
  startedAt: number;
  elapsedS: number;
  round: number;
  tool: string;
  detail: string;
  queuedPosition: number;
  /** What the turn waits for instead of working: 'model' while it is not there or is busy with others; empty while it works. */
  waitingFor: string;
}

export interface SkillAuditJob {
  id: string;
  active: boolean;
  status: string;
  scope: string;
  owner: string | null;
  model: string;
  teacher: string;
  phase: string;
  phaseModel: string;
  attempt: number | null;
  total: number | null;
  done: number | null;
  current: string;
  startedAt: number | null;
  finishedAt: number | null;
  error: string;
}

export interface ChatActivity {
  /** Live native subagents, including those outside the detached-run registry. */
  workers?: Record<string, unknown>;
  /** Scheduled automation runs currently executing. */
  activeAutomations?: number;
  /** Those of them that wait for the model instead of working. */
  waitingAutomations?: number;
  /** Active Agora workers, read independently by the shell's shared poller. */
  agoraWorkers?: number;
  /** Sessions with a run going (queued ones included). */
  running: string[];
  /** Session → opaque run id, so a list can Stop what it shows. */
  runs: Record<string, string>;
  /** Session → current server-side phase of the detached run. */
  details: Record<string, RunActivityDetail>;
  /** Sessions parked on an approval card nobody has answered. */
  awaiting: string[];
  /** Session → position in the queue, while it waits for its lane. */
  queued: Record<string, number>;
  /** Existing skills jobs, including their latest terminal result; never chat IDs. */
  backgroundJobs?: SkillAuditJob[];
}

export const EMPTY_ACTIVITY: ChatActivity = { running: [], runs: {}, details: {}, awaiting: [], queued: {} };

export async function chatActivity(signal?: AbortSignal): Promise<ChatActivity> {
  const raw = await getJson<{
    running?: unknown;
    runs?: unknown;
    details?: unknown;
    awaiting_approval?: unknown;
    queued?: unknown;
    unverified?: unknown;
    background_jobs?: unknown;
    active_automations?: unknown;
    waiting_automations?: unknown;
    workers?: Record<string, unknown>;
  }>('/api/chat/activity', signal);
  // The server could not confirm some runs this time (a busy database): the
  // answer is partial, and "not listed" would read as "finished". Callers
  // treat a failed read as "keep the last picture".
  if ((num(raw.unverified) ?? 0) > 0) throw new ApiError('Activity is partial right now', 503);
  const ids = (value: unknown): string[] => asArray<unknown>(value).map(String).filter(Boolean);
  const map = <T>(value: unknown, cast: (v: unknown) => T): Record<string, T> => {
    const out: Record<string, T> = {};
    if (value && typeof value === 'object') {
      for (const [key, v] of Object.entries(value as Record<string, unknown>)) out[key] = cast(v);
    }
    return out;
  };
  const detailMap: Record<string, RunActivityDetail> = {};
  if (raw.details && typeof raw.details === 'object') {
    for (const [sessionId, value] of Object.entries(raw.details as Record<string, unknown>)) {
      if (!value || typeof value !== 'object') continue;
      const d = value as Record<string, unknown>;
      detailMap[sessionId] = {
        runId: str(d.run_id),
        phase: str(d.phase, 'starting'),
        phaseSince: (num(d.phase_since) ?? 0) * 1000,
        lastEventAt: (num(d.last_event_at) ?? 0) * 1000,
        serverAliveAt: (num(d.server_alive_at) ?? 0) * 1000,
        startedAt: (num(d.started_at) ?? 0) * 1000,
        elapsedS: num(d.elapsed_s) ?? 0,
        round: num(d.round) ?? 0,
        tool: str(d.tool),
        detail: str(d.detail),
        queuedPosition: num(d.queued_position) ?? 0,
        waitingFor: str(d.waiting_for),
      };
    }
  }
  if (raw.background_jobs !== undefined && !Array.isArray(raw.background_jobs)) {
    throw new ApiError('Skills audit activity is unavailable', 503);
  }
  const backgroundJobs = asArray<unknown>(raw.background_jobs).flatMap((value): SkillAuditJob[] => {
    if (!value || typeof value !== 'object') throw new ApiError('Skills audit activity is unavailable', 503);
    const job = value as Record<string, unknown>;
    if (job.kind !== 'skill_audit') return [];
    if (!str(job.id) || typeof job.active !== 'boolean') throw new ApiError('Skills audit activity is unavailable', 503);
    return [{
      id: str(job.id), active: job.active, status: str(job.status), scope: str(job.scope),
      owner: typeof job.owner === 'string' ? job.owner : null,
      model: str(job.model), teacher: str(job.teacher), phase: str(job.phase), phaseModel: str(job.phase_model),
      attempt: num(job.attempt) ?? null, total: num(job.total) ?? null, done: num(job.done) ?? null, current: str(job.current),
      startedAt: num(job.started) === undefined ? null : num(job.started)! * 1000,
      finishedAt: num(job.finished) === undefined ? null : num(job.finished)! * 1000,
      error: str(job.error),
    }];
  });
  return {
    running: ids(raw.running),
    workers: raw.workers ?? {},
    activeAutomations: num(raw.active_automations),
    waitingAutomations: num(raw.waiting_automations),
    runs: map(raw.runs, String),
    details: detailMap,
    awaiting: ids(raw.awaiting_approval),
    queued: map(raw.queued, (v) => num(v) ?? 0),
    backgroundJobs,
  };
}

/** TASK-04: the three things Stop can mean — see routes/chat_routes.py's
 *  POST /api/chat/stop docstring for exactly what each one tears down. */
export type StopScope = 'generation' | 'task' | 'work';

/**
 * Asks the server to cancel a run. `runId` comes from `sendTurn`'s callback
 * or from `chatActivity().runs`; without it the server fails closed on
 * purpose (a stale tab must not cancel the run another tab just started),
 * so a Stop with no id is a Stop that does nothing.
 *
 * `scope` omitted is the original, unscoped Stop (cancel the turn outright) —
 * every caller from before TASK-04 keeps this exact behavior. Passing a
 * scope switches to the new three-way contract: `'generation'` pauses
 * (resumable), `'task'`/`'work'` cancel for real and additionally propagate
 * to sub-agents (and, for `'work'`, this session's background jobs).
 */
export async function stopChat(
  sessionId: string,
  runId?: string | null,
  scope?: StopScope,
): Promise<boolean> {
  try {
    const response = await fetch(`/api/chat/stop/${encodeURIComponent(sessionId)}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        ...(runId ? { [RUN_ID_HEADER]: runId } : undefined),
        ...(scope ? { 'Content-Type': 'application/json' } : undefined),
      },
      body: scope ? JSON.stringify({ scope }) : undefined,
    });
    const body = (await response.json()) as { stopped?: unknown; paused?: unknown };
    // scope="generation" answers with `paused`, not `stopped` (see
    // routes/chat_routes.py's chat_stop) — read whichever field this
    // response actually carries rather than assuming `stopped`.
    return Boolean(scope === 'generation' ? body.paused : body.stopped);
  } catch {
    /* the abort already closed our side; the server will notice */
    return false;
  }
}

/**
 * UX-04: stop the current generation only, leaving the turn `waiting_user`
 * (resumable by the next ordinary send) — equivalent to
 * `stopChat(sessionId, runId, 'generation')`, kept as its own named call for
 * the Composer's Pause action.
 */
export async function pauseChat(sessionId: string, runId?: string | null): Promise<boolean> {
  try {
    const response = await fetch(`/api/chat/pause/${encodeURIComponent(sessionId)}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: runId ? { [RUN_ID_HEADER]: runId } : undefined,
    });
    const body = (await response.json()) as { paused?: unknown };
    return Boolean(body.paused);
  } catch {
    return false;
  }
}

/**
 * UX-04: send an instruction to the LIVE turn. `mode: 'steer'` (default) is
 * injected as a user message as soon as the model can take it (mid-generation
 * if it is thinking or writing; after the current tool if one is in flight);
 * `mode: 'queue'` ("Enviar después") is held and delivered as a new turn once this one ends,
 * never altering the work already in flight.
 */
export async function steerChat(
  sessionId: string,
  text: string,
  options: { runId?: string | null; mode?: 'steer' | 'queue'; clientSteerId?: string } = {},
): Promise<boolean> {
  const { runId, mode = 'steer', clientSteerId } = options;
  try {
    const response = await fetch(`/api/chat/steer/${encodeURIComponent(sessionId)}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        ...(runId ? { [RUN_ID_HEADER]: runId } : undefined),
      },
      body: JSON.stringify(clientSteerId ? { text, mode, client_steer_id: clientSteerId } : { text, mode }),
    });
    if (!response.ok) return false;
    const body = (await response.json()) as { ok?: unknown };
    return Boolean(body.ok);
  } catch {
    return false;
  }
}

/* ── CTX-02: what compaction did, and pinning a fragment against it ── */

/** One fragment pinned against compaction for this session
 *  (`src/context_engine/compaction_pins.py::pin_fragment`). */
export interface CompactionPin {
  fingerprint: string;
  excerpt: string;
}

/** The most recent compaction event for this session
 *  (`GET /api/context/compaction/{session_id}`), or `null` when compaction
 *  has never run for it. `evidenceRefs` names the untouched originals a
 *  folded turn still points back to. */
export interface CompactionEvent {
  kind: string;
  tokensBefore: number;
  tokensAfter: number;
  foldedCount: number;
  pinnedSkipped: number;
  evidenceRefs: string[];
  retention: CompactionRetention | null;
}

/** What a compaction kept: counts before and after, never message text. */
export interface CompactionRetention {
  instructions: { before: number; kept: number };
  citations: { before: number; kept: number };
  toolPairs: { before: number; kept: number };
  orphansAfter: number;
  tokensBefore: number;
  tokensAfter: number;
  ms: number | null;
}

function retentionFrom(raw: unknown): CompactionRetention | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, Record<string, unknown> | number | undefined>;
  const pair = (v: unknown, b: string, k: string) => {
    const o = (v && typeof v === 'object' ? v : {}) as Record<string, unknown>;
    return { before: num(o[b]) ?? 0, kept: num(o[k]) ?? 0 };
  };
  const tokens = pair(r.tokens, 'before', 'after');
  return {
    instructions: pair(r.instructions, 'before', 'kept'),
    citations: pair(r.citations, 'before', 'kept'),
    toolPairs: pair(r.tool_pairs, 'before', 'kept'),
    orphansAfter: pair(r.orphans, 'before', 'after').kept,
    tokensBefore: tokens.before,
    tokensAfter: tokens.kept,
    ms: num(r.ms) ?? null,
  };
}

function compactionEventFrom(raw: unknown): CompactionEvent | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  return {
    kind: str(r.kind),
    foldedCount: num(r.folded_count) ?? 0,
    tokensBefore: num(r.tokens_before) ?? 0,
    tokensAfter: num(r.tokens_after) ?? 0,
    pinnedSkipped: num(r.pinned_skipped) ?? 0,
    evidenceRefs: asArray<unknown>(r.evidence_refs).map(String).filter(Boolean),
    retention: retentionFrom(r.retention),
  };
}

/** What the most recent compaction pass did to this session — `null` when
 *  compaction has never run for it, same as the route's own `event: null`. */
export async function fetchCompactionEvent(sessionId: string): Promise<CompactionEvent | null> {
  const raw = await getJson<{ event?: unknown }>(
    `/api/context/compaction/${encodeURIComponent(sessionId)}`,
  );
  return compactionEventFrom(raw.event);
}

/** What the deterministic compaction would keep of this chat now (`GET /api/session/{id}/compaction/measure`).
 *  Nothing is compacted or recorded. */
export async function measureCompaction(sessionId: string): Promise<CompactionRetention | null> {
  const raw = await getJson<{ report?: unknown }>(`/api/session/${encodeURIComponent(sessionId)}/compaction/measure`);
  return retentionFrom(raw.report);
}

/** Every fragment this owner pinned against compaction for this session. */
export async function listCompactionPins(sessionId: string): Promise<CompactionPin[]> {
  const raw = await getJson<{ pins?: unknown }>(
    `/api/context/compaction/pins?session_id=${encodeURIComponent(sessionId)}`,
  );
  return asArray<Record<string, unknown>>(raw.pins)
    .map((p) => ({ fingerprint: str(p.fingerprint), excerpt: str(p.excerpt) }))
    .filter((p) => p.fingerprint);
}

/** Pins one message (identified by role+content, the same identity
 *  compaction itself hashes) so compaction never folds it away. Returns the
 *  pin's fingerprint, or `null` on failure — pinning is a courtesy action, a
 *  failed attempt should not read as a crash. */
export async function pinCompactionFragment(
  sessionId: string,
  role: string,
  content: string,
  excerpt: string,
): Promise<string | null> {
  try {
    const response = await fetch('/api/context/compaction/pins', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, role, content, excerpt }),
    });
    if (!response.ok) return null;
    const body = (await response.json()) as { pin?: { fingerprint?: unknown } };
    return str(body.pin?.fingerprint) || null;
  } catch {
    return null;
  }
}

export async function unpinCompactionFragment(sessionId: string, fingerprint: string): Promise<boolean> {
  try {
    const response = await fetch(
      `/api/context/compaction/pins/${encodeURIComponent(fingerprint)}?session_id=${encodeURIComponent(sessionId)}`,
      { method: 'DELETE', credentials: 'same-origin' },
    );
    if (!response.ok) return false;
    const body = (await response.json()) as { removed?: unknown };
    return Boolean(body.removed);
  } catch {
    return false;
  }
}

/** LLM-TRACE-01: one row of `GET /api/llm-traces/{session_id}` — a recorded
 *  model call, summarized (the full request/response is fetched separately
 *  on demand, see `fetchLlmTrace`). */
export interface LlmTraceRow {
  seq: number;
  ts: number;
  model: string;
  endpoint: string | null;
  provider: string | null;
  durationMs: number | null;
  responseChars: number;
  responsePreview: string;
  finishReason: string | null;
  error: string | null;
  hasToolCalls: boolean;
}

function llmTraceRowFrom(raw: Record<string, unknown>): LlmTraceRow {
  return {
    seq: num(raw.seq) ?? 0,
    ts: num(raw.ts) ?? 0,
    model: str(raw.model),
    endpoint: raw.endpoint == null ? null : str(raw.endpoint),
    provider: raw.provider == null ? null : str(raw.provider),
    durationMs: num(raw.duration_ms) ?? null,
    responseChars: num(raw.response_chars) ?? 0,
    responsePreview: str(raw.response_preview),
    finishReason: raw.finish_reason == null ? null : str(raw.finish_reason),
    error: raw.error == null ? null : str(raw.error),
    hasToolCalls: Boolean(raw.has_tool_calls),
  };
}

/** Every model call recorded for this session so far — newest last, same
 *  order they happened in (see src/llm_trace.py). */
export async function fetchLlmTraces(sessionId: string): Promise<LlmTraceRow[]> {
  const raw = await getJson<{ calls?: unknown }>(
    `/api/llm-traces/${encodeURIComponent(sessionId)}`,
  );
  return asArray<Record<string, unknown>>(raw.calls).map(llmTraceRowFrom);
}

/** The full recorded call (request + assembled response) for one row. */
export async function fetchLlmTrace(sessionId: string, seq: number): Promise<Record<string, unknown> | null> {
  try {
    return await getJson<Record<string, unknown>>(
      `/api/llm-traces/${encodeURIComponent(sessionId)}/${seq}`,
    );
  } catch {
    return null;
  }
}

/** Result of `POST /api/llm-traces/{session_id}/{seq}/fork`: the original
 *  call's output next to what the chosen model produced for the exact same
 *  request. */
export interface LlmTraceForkResult {
  original: { model: string; responseText: string; durationMs: number | null; error: string | null };
  fork: { model: string; endpoint: string | null; text: string; durationMs: number | null; error: string | null };
}

function llmTraceForkResultFrom(raw: Record<string, unknown>): LlmTraceForkResult {
  const o = (raw.original as Record<string, unknown>) || {};
  const f = (raw.fork as Record<string, unknown>) || {};
  return {
    original: {
      model: str(o.model),
      responseText: str(o.response_text),
      durationMs: num(o.duration_ms) ?? null,
      error: o.error == null ? null : str(o.error),
    },
    fork: {
      model: str(f.model),
      endpoint: f.endpoint == null ? null : str(f.endpoint),
      text: str(f.text),
      durationMs: num(f.duration_ms) ?? null,
      error: f.error == null ? null : str(f.error),
    },
  };
}

/** Re-sends one recorded call's exact request to another model (or an
 *  explicit endpoint) and returns both outputs side by side. Throws on a
 *  transport/HTTP failure; a failed fork attempt itself still resolves
 *  normally with `fork.error` set. */
export async function forkLlmTrace(
  sessionId: string,
  seq: number,
  model: string,
  endpointId?: string,
): Promise<LlmTraceForkResult> {
  const response = await fetch(`/api/llm-traces/${encodeURIComponent(sessionId)}/${seq}/fork`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model, endpoint_id: endpointId || undefined }),
  });
  if (!response.ok) {
    let detail = '';
    try {
      const body = (await response.json()) as { detail?: unknown; error?: unknown };
      detail = str(body.detail ?? body.error);
    } catch {
      /* ignore */
    }
    throw new Error(detail || `fork failed (${response.status})`);
  }
  return llmTraceForkResultFrom((await response.json()) as Record<string, unknown>);
}

/** The route a conversation was using: same model on the same server when
 * that is listed (a model name can be served by two endpoints, e.g. a GGUF
 * through Ollama and through llama-server), else the same model anywhere.
 * Endpoint URLs are compared without the `/chat/completions` tail the list
 * adds. */
export function routeForSession(routes: ModelRoute[], model: string, endpointUrl = ''): ModelRoute | null {
  if (!model) return null;
  const base = (u: string) => u.replace(/\/+$/, '').replace(/\/chat\/completions$/, '').replace(/\/v1$/, '').toLowerCase();
  const want = base(endpointUrl);
  const same = routes.filter((r) => r.model === model);
  return (want && same.find((r) => base(r.endpointUrl) === want)) || same[0] || null;
}

/** When each chat was last read ahead from this tab. */
const readAhead = new Map<string, number>();

/**
 * The person has started to write in this chat: its server reads it again
 * now if it had let go of it, instead of after the message is sent
 * (`src/read_ahead.py`). Once every 90 seconds at most; nothing waits for it.
 */
export function prepareChat(sessionId: string): void {
  const now = Date.now();
  if (now - (readAhead.get(sessionId) ?? -Infinity) < 90_000) return;
  readAhead.set(sessionId, now);
  void fetch(`/api/chat/prepare/${encodeURIComponent(sessionId)}`, { method: 'POST', credentials: 'same-origin' }).catch(() => {});
}
