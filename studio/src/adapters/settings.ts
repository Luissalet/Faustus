import { ApiError, getJson } from './api';
import { modelIds } from '../lib/provider-presets';

/**
 * The app's settings (`/api/auth/settings`) as Studio needs them: the
 * keybinds the person configured in the previous interface apply here too,
 * merged over the same defaults (static/js/keyboard-shortcuts.js).
 */

export const DEFAULT_KEYBINDS: Record<string, string> = {
  search: 'ctrl+k',
  toggle_sidebar: 'ctrl+b',
  toggle_nav: 'ctrl+.',
  new_session: 'ctrl+alt+n',
  fav_session: 'ctrl+alt+f',
  delete_session: 'ctrl+alt+d',
  cancel: 'escape',
  tts: 'alt+shift+t',
  dictate: 'ctrl+space',
  talk_apps: 'ctrl+alt+h',
  incognito: 'ctrl+alt+i',
  settings: 'ctrl+,',
  focus_input: 'ctrl+/',
  open_calendar: 'ctrl+alt+c',
  open_compare: '',
  open_cookbook: '',
  open_research: '',
  open_gallery: '',
  open_library: '',
  open_memory: '',
  open_notes: '',
  open_tasks: '',
  open_theme: '',
};

let cached: Promise<Record<string, unknown>> | null = null;
let settingsGeneration = 0;
let confirmedSettings: Settings | null = null;
const settingsListeners = new Set<(value: Settings, saved: boolean) => void>();
export function subscribeSettings(listener: (value: Settings, saved: boolean) => void): () => void {
  settingsListeners.add(listener);
  return () => { settingsListeners.delete(listener); };
}
function publishSettings(value: Settings, saved = false): Settings {
  confirmedSettings = value;
  cached = Promise.resolve(value);
  settingsListeners.forEach(listener => listener(value, saved));
  return value;
}

export function getSettings(signal?: AbortSignal): Promise<Record<string, unknown>> {
  if (!cached) {
    const generation = settingsGeneration;
    cached = getJson<Record<string, unknown>>('/api/auth/settings', signal).then(value => generation === settingsGeneration ? publishSettings(value) : confirmedSettings ?? value).catch((e) => {
      cached = null;
      throw e;
    });
  }
  return cached;
}

export function invalidateSettings(): void {
  settingsGeneration++;
  cached = null;
}

export async function getKeybinds(): Promise<Record<string, string>> {
  try {
    const s = await getSettings();
    const raw = s.keybinds && typeof s.keybinds === 'object' ? (s.keybinds as Record<string, unknown>) : {};
    const out = { ...DEFAULT_KEYBINDS };
    for (const [k, v] of Object.entries(raw)) if (typeof v === 'string') out[k] = v;
    return out;
  } catch {
    return { ...DEFAULT_KEYBINDS };
  }
}

const IS_MAC = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform);

/**
 * AltGr arrives as Ctrl+Alt.
 *
 * On AZERTY, QWERTZ and most non-US layouts, AltGr is how you type
 * @ # { } [ ] | \ and €. The browser reports it as ctrlKey AND altKey, so
 * someone typing an ordinary character would silently fire a destructive
 * Ctrl+Alt shortcut — new chat, delete chat, incognito.
 *
 * `getModifierState('AltGraph')` is the real signal and is true for AltGr and
 * false for a genuine left Ctrl+Alt. It is not there in every browser, and on
 * macOS the Option key sets it too (where AltGr does not exist), so the
 * heuristic stays as the fallback: Ctrl+Alt plus a character that is not a
 * plain letter or digit is somebody typing, not somebody using a shortcut.
 */
function isAltGr(e: KeyboardEvent): boolean {
  if (IS_MAC) return false;
  if (!e.ctrlKey || !e.altKey || e.metaKey) return false;
  try {
    if (typeof e.getModifierState === 'function' && e.getModifierState('AltGraph')) return true;
  } catch {
    /* not every event implements it */
  }
  return e.key.length === 1 && !/^[a-z0-9]$/i.test(e.key);
}

export function matchesCombo(e: KeyboardEvent, combo: string): boolean {
  if (!combo) return false;
  if (isAltGr(e)) return false;
  const parts = combo.toLowerCase().split('+');
  const needCtrl = parts.includes('ctrl');
  const needAlt = parts.includes('alt');
  const needShift = parts.includes('shift');
  const key = parts.filter((p) => p !== 'ctrl' && p !== 'alt' && p !== 'shift')[0] ?? '';
  if (needCtrl !== (e.ctrlKey || e.metaKey)) return false;
  if (needAlt !== e.altKey) return false;
  if (needShift !== e.shiftKey) return false;
  // Settings saves the space bar by name; the event carries the character.
  return (e.key === ' ' ? 'space' : e.key.toLowerCase()) === key;
}

/* ── Ajustes: reading and writing the app settings (admin) ─────────────── */

export type Settings = Record<string, unknown>;

async function okr(response: Response, what: string): Promise<Response> {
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

/** Fresh copy, bypassing the cache used by the shortcuts. */
export async function loadSettings(signal?: AbortSignal): Promise<Settings> {
  const generation = settingsGeneration;
  const s = await getJson<Settings>('/api/auth/settings', signal);
  if (generation !== settingsGeneration) return confirmedSettings ?? s;
  return publishSettings(s);
}

/** Posts only `patch`; the server merges and returns the whole set. */
export async function saveSettings(patch: Settings): Promise<Settings> {
  settingsGeneration++;
  const r = await okr(
    await fetch('/api/auth/settings', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch) }),
    'auth/settings',
  );
  const s = (await r.json()) as Settings;
  settingsGeneration++;
  // Cards that mirror a setting (the spend-cap usage card) refetch on this.
  try { window.dispatchEvent(new Event(SETTINGS_SAVED_EVENT)); } catch { /* no window (tests) */ }
  return publishSettings(s, true);
}

/** Fired on `window` after `saveSettings` succeeds. */
export const SETTINGS_SAVED_EVENT = 'faustus:settings-saved';

export interface SchemaField {
  key: string;
  label: string;
  help: string;
  type: 'bool' | 'int' | 'float' | 'select' | 'list' | 'text' | 'secret' | string;
  min?: number;
  max?: number;
  step?: number;
  options?: { value: string; label: string }[];
  restart_hint?: boolean;
}

export interface SchemaGroup {
  /** The server's id for the group (`chat_bridges`, `loop`, …). */
  id?: string;
  key: string;
  title: string;
  help?: string;
  fields: SchemaField[];
}

/** The server's own description of every agent_* / browser_* / desktop_* key. */
export async function getAgentSchema(signal?: AbortSignal): Promise<{ groups: SchemaGroup[]; defaults: Settings }> {
  const data = await getJson<{ groups?: SchemaGroup[]; defaults?: Settings }>('/api/agent/settings/schema', signal);
  const groups = (data.groups ?? []).map((g) => ({
    ...g,
    fields: (g.fields ?? []).map((f) => ({
      ...f,
      options: Array.isArray(f.options) ? f.options.map((o) => (typeof o === 'string' ? { value: o, label: o } : (o as { value: string; label: string }))) : undefined,
    })),
  }));
  return { groups, defaults: data.defaults ?? {} };
}

/* ── Approval autonomy: shadow-log stats + manual promote/demote ───────── */

export interface AutonomyFamilyStat {
  owner: string;
  family: string;
  total: number;
  act_total: number;
  act_agree: number;
  destructive_disagree: number;
  agreement_rate: number;
  override: 'promoted' | 'demoted' | null;
  promoted: boolean;
}

export interface AutonomyMode {
  mode: 'off' | 'shadow' | 'active' | string;
  modes: string[];
  act_threshold: number;
  advise_threshold: number;
  promote_min_decisions: number;
  promote_min_agreement: number;
}

export async function getApprovalAutonomyMode(signal?: AbortSignal): Promise<AutonomyMode> {
  return getJson<AutonomyMode>('/api/approval-autonomy/mode', signal);
}

/** `owner=''` aggregates every owner (an admin-wide view). */
export async function getApprovalAutonomyStats(owner = '', signal?: AbortSignal): Promise<AutonomyFamilyStat[]> {
  const qs = owner ? `?owner=${encodeURIComponent(owner)}` : '';
  const data = await getJson<{ families?: AutonomyFamilyStat[] }>(`/api/approval-autonomy/stats${qs}`, signal);
  return data.families ?? [];
}

export interface AutonomyDecision {
  id: string;
  owner: string;
  family: string;
  tool_name: string;
  score: number;
  tier: 'act' | 'advise' | 'escalate' | string;
  source: string;
  destructive: boolean;
  actual_decision: 'approved' | 'denied' | null;
  agreed: boolean | null;
  created_at: string;
  decided_at: string | null;
}

/** One family's last `limit` shadow-log rows, newest first — the drilldown
 * behind a `family_stats` aggregate row. */
export async function getApprovalAutonomyDecisions(owner: string, family: string, limit = 20, signal?: AbortSignal): Promise<AutonomyDecision[]> {
  const qs = new URLSearchParams({ family, limit: String(limit) });
  if (owner) qs.set('owner', owner);
  const data = await getJson<{ decisions?: AutonomyDecision[] }>(`/api/approval-autonomy/decisions?${qs}`, signal);
  return data.decisions ?? [];
}

/** `status: ''` clears a manual override back to the computed value. */
export async function setApprovalAutonomyFamily(owner: string, family: string, status: 'promoted' | 'demoted' | ''): Promise<void> {
  await okr(
    await fetch('/api/approval-autonomy/family', {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ owner, family, status }),
    }),
    'approval-autonomy/family',
  );
}

/* ── Model endpoints ── */

export interface ModelEndpoint {
  id: string;
  name: string;
  baseUrl: string;
  hasKey: boolean;
  enabled: boolean;
  models: string[];
  online: boolean;
  status: string;
  pingError: string | null;
  kind: string;
  category: string;
  supportsTools: boolean | null;
  modelType: string;
}

function endpointFrom(raw: Record<string, unknown>): ModelEndpoint {
  return {
    id: String(raw.id ?? ''),
    name: typeof raw.name === 'string' ? raw.name : '',
    baseUrl: typeof raw.base_url === 'string' ? raw.base_url : '',
    hasKey: Boolean(raw.has_key),
    enabled: raw.is_enabled !== false,
    models: Array.isArray(raw.models) ? raw.models.map(String) : [],
    online: Boolean(raw.online),
    status: typeof raw.status === 'string' ? raw.status : '',
    pingError: typeof raw.ping_error === 'string' ? raw.ping_error : null,
    kind: typeof raw.endpoint_kind === 'string' ? raw.endpoint_kind : 'auto',
    category: typeof raw.category === 'string' ? raw.category : '',
    supportsTools: typeof raw.supports_tools === 'boolean' ? raw.supports_tools : null,
    modelType: typeof raw.model_type === 'string' ? raw.model_type : 'llm',
  };
}

export async function listEndpoints(signal?: AbortSignal): Promise<ModelEndpoint[]> {
  const data = await getJson<unknown>('/api/model-endpoints', signal);
  const list = Array.isArray(data) ? data : ((data as { endpoints?: unknown[] })?.endpoints ?? []);
  return (list as Record<string, unknown>[]).map(endpointFrom);
}

export async function addEndpoint(input: { name: string; baseUrl: string; apiKey: string; modelType: string; kind: string; pinnedModels?: string[]; shared?: boolean; requireModels?: boolean }, signal?: AbortSignal): Promise<void> {
  const fd = new FormData();
  fd.append('name', input.name);
  fd.append('base_url', input.baseUrl);
  fd.append('api_key', input.apiKey);
  fd.append('model_type', input.modelType);
  fd.append('endpoint_kind', input.kind);
  if (input.pinnedModels) fd.append('pinned_models', JSON.stringify(input.pinnedModels));
  if (input.shared !== undefined) fd.append('shared', String(input.shared));
  if (input.requireModels !== undefined) fd.append('require_models', String(input.requireModels));
  await okr(await fetch('/api/model-endpoints', { method: 'POST', credentials: 'same-origin', body: fd, signal }), 'model-endpoints');
}

export async function patchEndpoint(id: string, body: Record<string, unknown>): Promise<void> {
  await okr(
    await fetch(`/api/model-endpoints/${encodeURIComponent(id)}`, { method: 'PATCH', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
    'model-endpoints/patch',
  );
}

/** No body: the server toggles `is_enabled` (the previous interface's behaviour). */
export async function toggleEndpoint(id: string): Promise<void> {
  await okr(await fetch(`/api/model-endpoints/${encodeURIComponent(id)}`, { method: 'PATCH', credentials: 'same-origin' }), 'model-endpoints/toggle');
}

export async function deleteEndpoint(id: string): Promise<void> {
  await okr(await fetch(`/api/model-endpoints/${encodeURIComponent(id)}`, { method: 'DELETE', credentials: 'same-origin' }), 'model-endpoints/delete');
}

/** Re-reads the model list from the endpoint itself (`?refresh=true`). */
export async function refreshEndpointModels(id: string): Promise<string[]> {
  const data = await getJson<unknown>(`/api/model-endpoints/${encodeURIComponent(id)}/models?refresh=true`);
  return modelIds(data);
}

export async function testEndpoint(baseUrl: string, apiKey: string, signal?: AbortSignal): Promise<{ ok: boolean; models: string[]; error: string | null; privateConnectionsSupported: boolean }> {
  const fd = new FormData();
  fd.append('base_url', baseUrl);
  fd.append('api_key', apiKey);
  const r = await fetch('/api/model-endpoints/test', { method: 'POST', credentials: 'same-origin', body: fd, signal });
  const data = (await r.json().catch(() => ({}))) as Record<string, unknown>;
  const models = modelIds(data);
  return { ok: r.ok && data.ok !== false && !data.error && Boolean(data.online ?? true), models, privateConnectionsSupported: data.private_connections_supported === true, error: typeof data.error === 'string' ? data.error : typeof data.ping_error === 'string' ? data.ping_error : typeof data.detail === 'string' ? data.detail : null };
}

/**
 * What the last SearXNG call said about its engines (GET /api/search/health).
 * A result count is not health: on 09-09-2026 every query "returned 10
 * results" and all ten came from bing, which hands back the same pages for
 * any phrasing of a topic while the other engines sat suspended.
 */
export interface SearchHealth {
  instance: string;
  configuredEngines: string[];
  singleEngine: boolean;
  lastCall: null | {
    at: number;
    query: string;
    requested: string[];
    answered: Record<string, number>;
    unresponsive: { engine: string; reason: string }[];
    silent: string[];
    results: number;
  };
}

export async function searchHealth(signal?: AbortSignal): Promise<SearchHealth> {
  const d = await getJson<Record<string, unknown>>('/api/search/health', signal);
  const raw = (d.last_call && typeof d.last_call === 'object' ? d.last_call : null) as Record<string, unknown> | null;
  return {
    instance: typeof d.instance === 'string' ? d.instance : '',
    configuredEngines: Array.isArray(d.configured_engines) ? (d.configured_engines as string[]) : [],
    singleEngine: d.single_engine === true,
    lastCall: raw
      ? {
          at: Number(raw.at) || 0,
          query: String(raw.query ?? ''),
          requested: Array.isArray(raw.requested) ? (raw.requested as string[]) : [],
          answered: (raw.answered && typeof raw.answered === 'object' ? raw.answered : {}) as Record<string, number>,
          unresponsive: Array.isArray(raw.unresponsive) ? (raw.unresponsive as { engine: string; reason: string }[]) : [],
          silent: Array.isArray(raw.silent) ? (raw.silent as string[]) : [],
          results: Number(raw.results) || 0,
        }
      : null,
  };
}

/** One real query through the configured provider, so the health report has something to say. */
export async function probeSearch(query: string, provider = 'searxng', signal?: AbortSignal): Promise<{ results: number; error: string | null }> {
  const r = await fetch('/api/search/query', {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ query, provider, count: 10 }),
    signal,
  });
  const data = (await r.json().catch(() => ({}))) as { results?: unknown[]; error?: unknown };
  return { results: Array.isArray(data.results) ? data.results.length : 0, error: typeof data.error === 'string' && data.error ? data.error : r.ok ? null : `${r.status}` };
}

/** The combo a key event stands for, in the app's `ctrl+alt+x` spelling. */
export function comboFromEvent(e: KeyboardEvent): string | null {
  const key = e.key.toLowerCase();
  if (['control', 'alt', 'shift', 'meta'].includes(key)) return null;
  const parts: string[] = [];
  if (e.ctrlKey || e.metaKey) parts.push('ctrl');
  if (e.altKey) parts.push('alt');
  if (e.shiftKey) parts.push('shift');
  parts.push(key === ' ' ? 'space' : key);
  return parts.join('+');
}

export const KEYBIND_LABELS: Record<string, string> = {
  search: 'Search conversations',
  toggle_sidebar: 'Show or hide the conversations',
  toggle_nav: 'Show or hide the sidebar',
  new_session: 'New conversation',
  fav_session: 'Mark as favourite',
  delete_session: 'Delete the conversation (twice)',
  cancel: 'Cancel / stop',
  tts: 'Read the last reply',
  dictate: 'Dictate (hold it, or tap to start and stop)',
  talk_apps: 'Talk to the apps',
  incognito: 'Incognito mode',
  settings: 'Settings',
  focus_input: 'Go to the composer',
  open_calendar: 'Open the calendar',
  open_compare: 'Open Compare',
  open_cookbook: 'Open the Cookbook',
  open_research: 'Open Deep Research',
  open_gallery: 'Open the images',
  open_library: 'Open the Library',
  open_memory: 'Open the Memory',
  open_notes: 'Open the Notes',
  open_tasks: 'Open the Automations',
  open_theme: 'Open the theme',
};

/** The keys of a change that waits beside the chat (screens/beside/ChangeKeys.tsx): fixed, and only with the keyboard on it. */
export const CHANGE_KEYS: [string, string][] = [
  ['J, K', 'On a change: next and previous'],
  ['A', 'On a change: keep it'],
  ['X', 'On a change: discard it'],
  ['Z', 'On a change: undo the last decision'],
];

export interface SpendCapStatus {
  enabled: boolean;
  limit_usd: number;
  limit_tokens: number;
  day: string;
  spent_usd: number;
  tokens_today: number;
  /** Tokens the token cap judges (paid calls whose price is unknown). */
  tokens_counted_for_cap?: number;
  paid_calls: number;
  unknown_cost_calls: number;
  reached: boolean;
  reached_by: 'usd' | 'tokens' | null;
  resets_at: string;
  by_provider: { provider: string; usd: number; tokens: number; calls: number; unknown_cost_calls: number }[];
}

/** Today's paid-provider spend against the daily cap (`/api/spend-cap`). */
export async function getSpendCap(signal?: AbortSignal): Promise<SpendCapStatus> {
  return getJson<SpendCapStatus>('/api/spend-cap', signal);
}
