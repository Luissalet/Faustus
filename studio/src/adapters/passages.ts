import { ApiError, CLIENT_API_VERSION, CLIENT_VERSION_HEADER, getJson, responseReason } from './api';

export type PassageSource = 'documents' | 'brain';
export interface Passage {
  rank: number;
  filename: string;
  source: string;
  locator: string | null;
  text: string;
  used: boolean;
  note_truncated?: boolean;
  context_status: 'full' | 'partial' | 'below_threshold' | 'rank_limit' | 'context_limit' | 'empty';
  context_chars: number;
}

export async function searchPassages(query: string, source: PassageSource, document: string, signal: AbortSignal) {
  const path = '/api/rag/search';
  const response = await fetch(path, {
    method: 'POST', credentials: 'same-origin', signal,
    headers: { 'Content-Type': 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
    body: JSON.stringify({ query, source, k: 10, document_source: document || undefined }),
  });
  if (!response.ok) throw new ApiError(await responseReason(response, path), response.status);
  const data: { results: Passage[]; document_source?: string | null } = await response.json();
  // Older servers silently ignore unknown request fields. Never present an
  // unfiltered response as evidence from a particular document.
  if ((document && (data.document_source !== document || data.results.some(row => row.source !== document)))
    || data.results.some(row => !row.context_status)) {
    throw new ApiError('Incompatible passage search', 409);
  }
  return data.results;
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
