import { ApiError, CLIENT_API_VERSION, CLIENT_VERSION_HEADER, getJson, responseReason } from './api';

export type PassageSource = 'documents' | 'brain';
export interface Passage {
  id?: string | null;
  rank: number;
  chunk_id?: number | null;
  filename: string;
  source: string;
  locator: string | null;
  text: string;
  used: boolean;
  note_truncated?: boolean;
  context_status: 'full' | 'partial' | 'below_threshold' | 'rank_limit' | 'context_limit' | 'empty';
  context_chars: number;
}

export interface PassageSearch {
  results: Passage[];
  document_source?: string | null;
  context?: string;
  context_chars?: number;
}

export async function searchPassages(query: string, source: PassageSource, document: string, signal: AbortSignal) {
  const path = '/api/rag/search';
  const response = await fetch(path, {
    method: 'POST', credentials: 'same-origin', signal,
    headers: { 'Content-Type': 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
    body: JSON.stringify({ query, source, k: 10, include_context: true, document_source: document || undefined }),
  });
  if (!response.ok) throw new ApiError(await responseReason(response, path), response.status);
  const data: PassageSearch = await response.json();
  // Older servers silently ignore unknown request fields. Never present an
  // unfiltered response as evidence from a particular document.
  if ((document && (data.document_source !== document || data.results.some(row => row.source !== document)))
    || data.results.some(row => !row.context_status)) {
    throw new ApiError('Incompatible passage search', 409);
  }
  return data;
}

export interface DocumentPage {
  sources: { source: string; filename: string; passages: number }[];
  total: number;
  offset: number;
  limit: number;
}

export function listDocuments(query: string, offset: number, signal: AbortSignal) {
  const params = new URLSearchParams({ query, offset: String(offset), limit: '6' });
  return getJson<DocumentPage>('/api/rag/sources?' + params, signal);
}

interface Neighbor {
  id: string;
  locator: string | null;
  text: string;
  chunk_id: number;
}

export interface PassageNeighbors {
  status: 'ok' | 'missing' | 'unordered' | 'conflict';
  document_source: string;
  passage_id: string;
  before: Neighbor | null;
  after: Neighbor | null;
}

export async function passageNeighbors(row: Passage, signal: AbortSignal) {
  const { source, id } = row;
  const path = '/api/rag/neighbors';
  const response = await fetch(path, {
    method: 'POST', credentials: 'same-origin', signal,
    headers: { 'Content-Type': 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
    body: JSON.stringify({ document_source: source, passage_id: id,
      expected_chunk_id: row.chunk_id ?? undefined, expected_locator: row.locator ?? '' }),
  });
  if (!response.ok) throw new ApiError(await responseReason(response, path), response.status);
  const data = await response.json() as PassageNeighbors;
  if (data.document_source !== source || data.passage_id !== id) {
    throw new ApiError('Incompatible passage response', 409);
  }
  return data;
}
