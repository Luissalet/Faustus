import { t } from '../i18n';
import { ApiError, CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from './api';

/**
 * Mini apps (`/api/miniapps`, src/miniapps): small apps made from a sentence. Each one has its own window at
 * `/apps/{id}`, which carries saving, changing, versions and data; Studio frames that window in the conversation and in
 * its screen, so there is one place where all of it lives.
 */
export interface MiniApp {
  id: string; name: string; icon: string; description: string; summary: string; version: number; state: 'draft' | 'saved';
  changed: string; url: string; size: [number, number]; request: string;
  test: { ok?: boolean; tested?: boolean; problems?: string[] }; health: { ok: boolean | null; problems?: string[] } | null;
}
export interface MiniAppJob {
  id: string; kind: 'make' | 'change' | 'fix'; app: string | null; state: 'running' | 'done' | 'failed' | 'stopped';
  text: string; step?: string; seconds: number; error?: string; result?: MiniApp;
}
export interface MiniAppExample { id: string; name: string; icon: string; about: string; request: string }

async function request<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api/miniapps${path}`, {
    method: body === undefined ? 'GET' : 'POST',
    credentials: 'same-origin',
    headers: { Accept: 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = (await response.json().catch(() => null)) as Record<string, unknown> | null;
  if (!response.ok || data?.ok === false) {
    throw new ApiError(String(data?.error || data?.detail || `${path} ${t('responded')} ${response.status}`), response.status);
  }
  return data as T;
}

const enc = encodeURIComponent;
export const listMiniApps = () => request<{ apps: MiniApp[]; running: MiniAppJob[] }>('?drafts=1');
export const makeMiniApp = (sentence: string) => request<MiniAppJob>('/make', { request: sentence });
export const miniAppJob = (id: string) => request<MiniAppJob>(`/jobs/${enc(id)}`);
export const stopMiniAppJob = (id: string) => request<{ ok: boolean }>(`/jobs/${enc(id)}/stop`, {}).catch(() => undefined);
export const listExamples = () => request<{ examples: MiniAppExample[] }>('/examples').then((r) => r.examples);
export const useExample = (id: string) => request<MiniApp>(`/examples/${enc(id)}/use`, {});
export const bringMiniApp = (html: string) => request<MiniApp>('/bring', { html });
export const miniAppIcon = (name: string) => `/api/miniapps/icon/${enc(name || 'layout-grid')}.svg`;

export function openMiniAppWindow(app: Pick<MiniApp, 'id'> & { size?: [number, number] }) {
  const [w, h] = app.size ?? [480, 720];
  window.open(`/apps/${enc(app.id)}`, `miniapp-${app.id}`, `popup,width=${w},height=${h}`);
}

/** The app a tool call made, changed or saved: its output names the address of the window (src/agent_tools/miniapp_tools.py). */
export function miniAppOf(step: { tool: string; output?: string }): { id: string; name: string } | null {
  if (!/(^|__)miniapp_(make|change|keep|data)$/.test(step.tool) || !step.output) return null;
  const id = /\/apps\/([a-z0-9][a-z0-9-]{0,47})/.exec(step.output)?.[1];
  return id ? { id, name: /«([^»]{1,60})»/.exec(step.output)?.[1] ?? id } : null;
}
