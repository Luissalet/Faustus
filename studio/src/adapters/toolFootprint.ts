import { ApiError, CLIENT_API_VERSION, CLIENT_VERSION_HEADER, getJson, responseReason } from './api';

/**
 * Tool-catalogue footprint (FAUSTUS §277 / OBJ-56) — prompt cost by source,
 * name collisions, near-duplicate descriptions, and oversized descriptions.
 * Read-only: never changes the catalogue.
 */

export interface FootprintSourceBucket {
  source: string;
  /** The MCP server's name ("Funes's Hoard"), Built-in, or the id when unnamed. */
  label?: string;
  tools: number;
  tokens: number;
  share?: number;
  avg_tokens?: number;
}

export interface FootprintCollision {
  short_name: string;
  tools: string[];
  sources: string[];
  tokens: number;
}

export interface FootprintNearDuplicate {
  a: string;
  b: string;
  similarity: number;
  same_source: boolean;
  tokens: number;
}

export interface FootprintOversized {
  name: string;
  source: string;
  source_label?: string;
  description_tokens: number;
}

export interface FootprintHeaviest {
  name: string;
  source: string;
  source_label?: string;
  tokens: number;
  description_tokens: number;
  schema_tokens: number;
  exposure?: string | null;
}

export interface ToolFootprintReport {
  model: string;
  count: number;
  total_tokens: number;
  offered_tokens: number;
  deferred_tokens: number;
  hidden_tokens: number;
  hidden_tools: number;
  by_source: FootprintSourceBucket[];
  by_exposure?: Record<string, { tools: number; tokens: number }>;
  heaviest: FootprintHeaviest[];
  oversized_descriptions: FootprintOversized[];
  name_collisions: FootprintCollision[];
  near_duplicates: FootprintNearDuplicate[];
  thresholds: {
    similarity: number;
    oversized_description_tokens: number;
    min_words_to_compare?: number;
  };
  fingerprint?: string;
  mcp_attached?: boolean;
  checked_at?: string;
}

export interface ToolFootprintFilter {
  source?: string;
  top?: number;
  similarity?: number;
  model?: string;
}

interface SavedToolTotals {
  count: number;
  tokens: number;
  schema_bytes: number;
  description_bytes: number;
}

export interface FootprintComparison {
  before: SavedToolTotals;
  after: SavedToolTotals;
  repeated_names: { name: string; before: number; after: number }[];
  collision_changes: { short_name: string; before: string[]; after: string[] }[];
  changes: {
    name: string;
    kind: 'added' | 'removed' | 'changed';
    before: SavedToolTotals;
    after: SavedToolTotals;
    token_delta: number;
    schema_changed?: boolean;
    description_changed?: boolean;
    required_added?: string[];
    required_removed?: string[];
  }[];
}

export async function compareToolFootprints(before: unknown, after: unknown): Promise<FootprintComparison> {
  const path = '/api/tools/footprint/compare';
  const response = await fetch(path, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
    body: JSON.stringify({ before, after }),
  });
  if (!response.ok) throw new ApiError(await responseReason(response, path), response.status);
  return response.json();
}

function qs(params: Record<string, string | number | undefined>): string {
  const parts: string[] = [];
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === '') continue;
    parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`);
  }
  return parts.length ? `?${parts.join('&')}` : '';
}

/** GET /api/tools/footprint — admin catalogue audit. */
export function loadToolFootprint(
  filter: ToolFootprintFilter = {},
  signal?: AbortSignal,
): Promise<ToolFootprintReport> {
  return getJson<ToolFootprintReport>(
    `/api/tools/footprint${qs({
      source: filter.source,
      top: filter.top,
      similarity: filter.similarity,
      model: filter.model,
    })}`,
    signal,
  );
}

/** Human label for a footprint source id (`builtin` → Built-in). */
export function footprintSourceLabel(source: string, label?: string): string {
  if (source === 'builtin') return 'Built-in';
  return label || source;
}
