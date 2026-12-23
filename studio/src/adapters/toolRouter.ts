import { ApiError, CLIENT_API_VERSION, CLIENT_VERSION_HEADER, getJson, responseReason } from './api';

/** The small model that chooses the tools of a request (src/tool_router.py). */
export interface RouterStatus {
  enabled: boolean;
  in_use: boolean;
  model: string | null;
  tools: number;
  remembered: number;
}

export interface RoutedTool {
  name: string;
  title: string;
  app: string;
  score: number;
}

export interface RouteAnswer {
  tools: RoutedTool[];
  offered: string[];
  app: string;
  talk: number;
  sure: number;
  ms: number;
  procedure: { id: string; name: string; sure: boolean } | null;
}

async function postJson<T>(path: string, body: unknown): Promise<T> {
  const response = await fetch(path, {
    method: 'POST',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
    credentials: 'same-origin',
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new ApiError(await responseReason(response, path), response.status);
  return (await response.json()) as T;
}

export const loadRouterStatus = () => getJson<RouterStatus>('/api/tools/router');
export const routeRequest = (text: string) => postJson<RouteAnswer>('/api/tools/route', { text, limit: 12 });
