import { ApiError, getJson } from './api';
import { t } from '../i18n';

/**
 * Connectors (CONTRATO_CONECTORES Lote F3, Studio side).
 *
 * This adapter is written against the F1/F2 contract described in
 * `docs/api/app-connectors.md` and `docs/api/tool_selection.md` — routes that do
 * not exist yet in THIS worktree (F1/F2 are separate lots, integrated by the
 * orchestrator later). Nothing here re-implements the catalogue, the health
 * checks or the launch profiles: it only calls the routes those lots own,
 * the same way `adapters/integrations.ts` only calls `/api/mcp/*` rather
 * than keeping its own copy of what an MCP server is.
 *
 * A route that is not there yet answers with a 404 the normal way; screens
 * degrade with a message (`ApiError`'s own text) rather than throwing an
 * unhandled rejection, so the rest of Studio keeps working while F1/F2 land.
 */

const JSON_HEADERS = { 'Content-Type': 'application/json' };

async function ok(response: Response, what: string): Promise<Response> {
  if (response.ok) return response;
  let detail = '';
  try {
    const body = (await response.json()) as { detail?: unknown; error?: unknown };
    if (typeof body.detail === 'string') detail = body.detail;
    else if (typeof body.error === 'string') detail = body.error;
    else if (body.detail) detail = JSON.stringify(body.detail);
  } catch {
    /* not JSON */
  }
  throw new ApiError(detail || `${what} responded ${response.status}`, response.status);
}

async function json<T>(path: string, init: RequestInit, what: string): Promise<T> {
  const r = await ok(await fetch(path, { credentials: 'same-origin', ...init }), what);
  const text = await r.text();
  return (text ? JSON.parse(text) : {}) as T;
}

const post = <T,>(path: string, body: unknown, what: string) => json<T>(path, { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body) }, what);
const patch = <T,>(path: string, body: unknown, what: string) => json<T>(path, { method: 'PATCH', headers: JSON_HEADERS, body: JSON.stringify(body) }, what);
const del = (path: string, what: string) => json<unknown>(path, { method: 'DELETE' }, what);

/* ── Presets (F1.1) ── */

export interface ConnectorPreset {
  id: string;
  name: string;
  purpose: string;
  capabilities: string[];
  transport: string;
  /** Names the user has to fill (`JOBHUNT_DIR`, `APP_URL`…). Never a path of the user's own machine. */
  placeholders: string[];
  defaults: Record<string, string>;
  app_url_default?: string | null;
  ui_url_default?: string | null;
  /** A documented example argv for a launch profile — never executed as-is. */
  launch_profile_hint?: Record<string, unknown> | null;
}

export async function listPresets(): Promise<ConnectorPreset[]> {
  const d = await getJson<ConnectorPreset[] | { presets?: ConnectorPreset[] }>('/api/app-connectors/presets');
  return Array.isArray(d) ? d : (d.presets ?? []);
}

/* ── Connectors (F1.3/F1.5) ── */

export type ConnectorState = 'unconfigured' | 'app_off' | 'connecting' | 'available' | 'error' | 'disabled' | 'unknown' | 'orphaned';

export interface ConnectorAppStatus {
  reachable: boolean | null;
  checked_at: string | null;
  latency_ms: number | null;
  detail: string;
}

export interface ConnectorAdapterStatus {
  mcp_status: string;
  tool_count: number | null;
  last_error: string | null;
}

export interface ConnectorStatus {
  state: ConnectorState;
  app: ConnectorAppStatus;
  adapter: ConnectorAdapterStatus;
  reasons: string[];
}

export interface ConnectorServerInfo {
  id: string;
  name: string;
  is_enabled: boolean;
  status: string;
  tool_count: number;
  /** Skills the app carries, as collected when it connected; null before that. */
  skill_count?: number | null;
}

export interface Connector {
  /** Arrives as null for an MCP server listed here without a connector
   *  record (a plugin or a server added by hand): identify rows with
   *  `connectorKey`, never by `id` alone. */
  id: string | null;
  preset_id: string | null;
  owner: string | null;
  /** Already redacted server-side (F1 principle 2): any key containing
   *  TOKEN/KEY/SECRET/PASSWORD arrives blanked out, never as a real value. */
  values: Record<string, string>;
  app_url: string | null;
  ui_url: string | null;
  launch_profile_id: string | null;
  preset: ConnectorPreset | null;
  /** A saved preset can exist before its MCP server has been configured. */
  server: ConnectorServerInfo | null;
  status: ConnectorStatus;
  /** Set by `check`/`?check=1` when the app moved port and the connector
   *  followed it: the old URL it used to answer at. `app_url` is already
   *  the new one — this is only shown so the switch is not silent. */
  relocated_from?: string | null;
}

const STATE_LABEL: Record<ConnectorState, string> = {
  orphaned: 'Orphaned',
  unconfigured: 'Not set up',
  app_off: 'App not running',
  connecting: 'Connecting…',
  available: 'Available',
  error: 'Error',
  disabled: 'Disabled',
  unknown: 'Unknown',
};

/** Icon-independent tone for the status chip; the icon itself is picked in
 *  the component (this file stays free of lucide-react/JSX). */
const STATE_TONE: Record<ConnectorState, 'ok' | 'warn' | 'bad' | 'muted'> = {
  orphaned: 'warn',
  unconfigured: 'muted',
  app_off: 'warn',
  connecting: 'warn',
  available: 'ok',
  error: 'bad',
  disabled: 'muted',
  unknown: 'muted',
};

export function stateLabel(state: ConnectorState): string {
  return t(STATE_LABEL[state] ?? state);
}

export function stateTone(state: ConnectorState): 'ok' | 'warn' | 'bad' | 'muted' {
  return STATE_TONE[state] ?? 'muted';
}

/** "App: responds · Adapter: 12 tools" — the two health signals the contract
 *  requires to stay visually separate (F1.3: app health ≠ adapter handshake). */
export function statusLine(status: ConnectorStatus): string {
  if (status.state === 'orphaned') return status.reasons.map((reason) => t(reason)).join(' ');
  const app = status.app.reachable == null ? t('not checked') : status.app.reachable ? t('responds') : t('no response');
  const adapter = status.adapter.tool_count != null ? tCount(status.adapter.tool_count) : t(status.adapter.mcp_status || 'unknown');
  return t('App: {app} · Adapter: {adapter}', { app, adapter });
}
function tCount(n: number): string {
  return n === 1 ? t('{n} tool', { n }) : t('{n} tools', { n });
}

export async function listConnectors(check = false): Promise<Connector[]> {
  const q = check ? '?check=1' : '';
  const d = await getJson<Connector[] | { connectors?: Connector[] }>(`/api/app-connectors${q}`);
  return Array.isArray(d) ? d : (d.connectors ?? []);
}

/** One connector as the catalogue counts it (`GET /api/app-connectors/apps`). */
export interface CatalogApp {
  server_id: string;
  connector_id: string | null;
  preset_id: string | null;
  name: string;
  enabled: boolean;
  state: 'ready' | 'on_demand' | 'connecting' | 'off' | 'error';
  /** Tools listed under this app and nowhere else. */
  tools: number;
  shared_tools: number;
  /** Old names that another app answers. */
  aliased_tools: number;
  part_of: string | null;
  error: string;
}
export interface CatalogSummary {
  apps: CatalogApp[];
  totals: { tools: number; builtin: number; aliases: number; shared: number };
}
export const catalogSummary = () => getJson<CatalogSummary>('/api/app-connectors/apps');

export interface FamilyAdoption {
  ok: boolean;
  reason?: string;
  added: { preset_id: string; server_id: string; name: string }[];
  linked: string[];
  /** `needs`: what stops an installed app from having its connector. One the person removed has none. */
  skipped: { preset_id: string; why: string; name?: string; needs?: 'folder' | 'settings' }[];
}
export const addFamilyConnectors = () => post<FamilyAdoption>('/api/app-connectors/family', {}, 'connectors/family');

export interface CreateConnectorInput {
  preset_id: string;
  values: Record<string, string>;
  name?: string;
  launch_profile_id?: string | null;
}
export const createConnector = (body: CreateConnectorInput) => post<Connector>('/api/app-connectors', body, 'connectors/create');

export interface UpdateConnectorInput {
  values?: Record<string, string>;
  name?: string;
  launch_profile_id?: string | null;
  is_enabled?: boolean;
}
export const updateConnector = (id: string, body: UpdateConnectorInput) => patch<Connector>(`/api/app-connectors/${encodeURIComponent(id)}`, body, 'connectors/update');

export const deleteConnector = (id: string) => del(`/api/app-connectors/${encodeURIComponent(id)}`, 'connectors/delete');

export const checkConnector = (id: string) => post<Connector>(`/api/app-connectors/${encodeURIComponent(id)}/check`, {}, 'connectors/check');
export const connectConnector = (id: string) => post<Connector>(`/api/app-connectors/${encodeURIComponent(id)}/connect`, {}, 'connectors/connect');
export const disconnectConnector = (id: string) => post<Connector>(`/api/app-connectors/${encodeURIComponent(id)}/disconnect`, {}, 'connectors/disconnect');

export interface ConnectorTool {
  name: string;
  description?: string;
  is_disabled?: boolean;
}
export const listConnectorTools = (id: string) => getJson<ConnectorTool[]>(`/api/app-connectors/${encodeURIComponent(id)}/tools`);

/** What identifies a row on the Connectors screen. A server listed without a
 *  connector record has no id; matching `null` against an absent `?id=` opened
 *  its tools dialog on every visit and the dialog could not be closed. */
export const connectorKey = (c: Connector): string => c.id || (c.server?.id ? `server:${c.server.id}` : `preset:${c.preset_id ?? c.preset?.id ?? 'unconfigured'}`);

export function hasConnectorServer(c: Connector): c is Connector & { server: ConnectorServerInfo } {
  return Boolean(c.server?.id);
}

export function connectorName(c: Connector): string {
  return c.server?.name || c.preset?.name || c.preset_id || c.id || t('Not set up');
}

/** The tools of a row: through its connector when it has one, otherwise
 *  straight from its MCP server. */
export async function listToolsFor(c: Connector): Promise<ConnectorTool[]> {
  if (!hasConnectorServer(c)) throw new ApiError(t('Not set up'), 409);
  return c.id ? listConnectorTools(c.id) : getJson<ConnectorTool[]>(`/api/mcp/servers/${encodeURIComponent(c.server.id)}/tools`);
}

export interface RefreshToolsResult {
  ok: boolean;
  reconnected: boolean;
  changed?: boolean;
  previous_count?: number | null;
  tool_count: number;
  added?: string[];
  removed?: string[];
  modified?: string[];
  error?: string | null;
}
/** Re-read a connector's tool list; `reconnect` restarts the bridge process first. */
export const refreshConnectorTools = (id: string, reconnect = false) =>
  post<RefreshToolsResult>(`/api/app-connectors/${encodeURIComponent(id)}/refresh-tools`, { reconnect }, 'connectors/refresh-tools');

export async function refreshToolsFor(c: Connector, reconnect = false): Promise<RefreshToolsResult> {
  if (!hasConnectorServer(c)) throw new ApiError(t('Not set up'), 409);
  if (c.id) return refreshConnectorTools(c.id, reconnect);
  const sid = encodeURIComponent(c.server.id);
  if (reconnect) {
    await post<unknown>(`/api/mcp/servers/${sid}/reconnect`, {}, 'connectors/reconnect');
    const tools = await getJson<ConnectorTool[]>(`/api/mcp/servers/${sid}/tools`);
    return { ok: true, reconnected: true, tool_count: tools.length };
  }
  const r = await post<RefreshToolsResult>(`/api/mcp/servers/${sid}/refresh-tools`, {}, 'connectors/refresh-tools');
  return { ...r, reconnected: false };
}

/* ── Skills a connector carries (src/connector_skills.py) ── */

export interface ConnectorSkill {
  slug: string;
  name: string;
  description: string;
  /** The "Use when…" line (falls back to the description). */
  when_to_use: string;
  version?: string | null;
  category?: string;
  tags?: string[];
  files?: string[];
  source: 'tool' | 'prompt';
  /** The skill is also in Faustus's own library: one entry, served by both. */
  in_library?: boolean;
}

export interface ConnectorSkillCatalog {
  server_id: string;
  server_name: string;
  connector_id?: string | null;
  preset_id?: string | null;
  source: string;
  error?: string | null;
  collected_at?: number;
  count?: number;
  skills: ConnectorSkill[];
}

export const listConnectorSkills = (serverId: string, refresh = false) =>
  getJson<ConnectorSkillCatalog>(`/api/connector-skills/${encodeURIComponent(serverId)}${refresh ? '?refresh=1' : ''}`);

export const listAllConnectorSkills = (refresh = false) =>
  getJson<{ connectors: ConnectorSkillCatalog[]; count: number }>(`/api/connector-skills${refresh ? '?refresh=1' : ''}`);

export interface ConnectorSkillText {
  ok: boolean;
  slug: string;
  name?: string;
  version?: string | null;
  file?: string;
  files?: string[];
  text: string;
}
export const readConnectorSkill = (serverId: string, slug: string, file = '') =>
  getJson<ConnectorSkillText>(`/api/connector-skills/${encodeURIComponent(serverId)}/${encodeURIComponent(slug)}${file ? `?file=${encodeURIComponent(file)}` : ''}`);

export interface LaunchResult {
  launched: boolean;
  already_running?: boolean;
  ready?: boolean;
  pid?: number | null;
  detail?: string | null;
}
export const launchConnector = (id: string) => post<LaunchResult>(`/api/app-connectors/${encodeURIComponent(id)}/launch`, {}, 'connectors/launch');

export type OpenResult =
  | { kind: 'url'; url: string }
  | { kind: 'exe'; launched: boolean; already_running?: boolean; pid?: number | null; detail?: string | null };
export const openConnector = (id: string) => post<OpenResult>(`/api/app-connectors/${encodeURIComponent(id)}/open`, {}, 'connectors/open');

/* ── Launch profiles (F1.4/F1.5) — user-authored only; the model never
 *  creates or edits one (contract principle 4). ── */

export interface LaunchReadiness {
  url?: string;
  timeout_s?: number;
  expect?: Record<string, string>;
}
export interface LaunchProfile {
  id: string;
  owner?: string | null;
  name: string;
  kind: 'process' | 'open_url' | 'open_exe';
  executable: string;
  argv: string[];
  cwd: string;
  env: Record<string, string>;
  readiness?: LaunchReadiness | null;
  created_at?: number | string | null;
  updated_at?: number | string | null;
}

export async function listLaunchProfiles(): Promise<LaunchProfile[]> {
  const d = await getJson<LaunchProfile[] | { profiles?: LaunchProfile[] }>('/api/launch-profiles');
  return Array.isArray(d) ? d : (d.profiles ?? []);
}

export interface LaunchProfileInput {
  name: string;
  kind: 'process' | 'open_url' | 'open_exe';
  executable: string;
  argv: string[];
  cwd: string;
  env: Record<string, string>;
  readiness?: LaunchReadiness | null;
}
export function saveLaunchProfile(id: string | null, body: LaunchProfileInput): Promise<LaunchProfile> {
  return id
    ? patch<LaunchProfile>(`/api/launch-profiles/${encodeURIComponent(id)}`, body, 'launch-profiles/update')
    : post<LaunchProfile>('/api/launch-profiles', body, 'launch-profiles/create');
}
export const deleteLaunchProfile = (id: string) => del(`/api/launch-profiles/${encodeURIComponent(id)}`, 'launch-profiles/delete');

/* ── Nearby apps (discovery/adopt) ──
 * "Nearby apps" scans local ports the way a Bluetooth panel scans for
 * devices: `discoverApps()` is read-only and safe to call on mount and on
 * every "Scan" click; `adoptApp()` is the one write, turning a discovered
 * process into a real Connector via the same shape `createConnector`
 * already returns. */

export interface DiscoveredApp {
  port: number;
  url: string;
  pid: number | null;
  process: string;
  cwd: string | null;
  title: string | null;
  health: string;
  preset_id: string | null;
  preset_name: string | null;
  latency_ms: number | null;
  values: Record<string, string>;
  connector_id: string | null;
  missing: string[];
}

export interface DiscoverAppsResult {
  apps: DiscoveredApp[];
  scanned_at: string;
}

export async function discoverApps(): Promise<DiscoverAppsResult> {
  return getJson<DiscoverAppsResult>('/api/app-connectors/discover');
}

export interface AdoptAppInput {
  port: number;
  preset_id?: string;
  values?: Record<string, string>;
  name?: string;
  launch_profile_id?: string | null;
}
export const adoptApp = (body: AdoptAppInput) => post<Connector>('/api/app-connectors/adopt', body, 'connectors/adopt');
