import { asArray, getJson, ApiError } from './api';

/**
 * What the family's apps have waiting for the person: changes somebody
 * proposed on a chapter, a table or a set of slides, kept apart until they
 * are kept or discarded one by one. The Hub gathers them; Faustus relays it
 * (`routes/hoard_hub_routes.py`), so the page talks to its own server only.
 */
export type ProposalChangeStatus = 'pending' | 'kept' | 'discarded' | 'stale';

export interface ProposalChange {
  id: string;
  n: number;
  op: string;
  path: string;
  label: string;
  before: unknown;
  after: unknown;
  reason: string;
  status: ProposalChangeStatus;
  staleReason: string | null;
  anchor: { quote: string; prefix: string; suffix: string } | null;
}

export interface Proposal {
  id: string;
  app: string;
  appName: string;
  uri: string;
  title: string;
  request: string;
  summary: string;
  agent: string;
  session: string;
  status: string;
  pending: number;
  total: number;
  updatedAt: string;
  changes: ProposalChange[];
}

const str = (v: unknown, fallback = ''): string => (typeof v === 'string' ? v : fallback);
const num = (v: unknown): number => (typeof v === 'number' && Number.isFinite(v) ? v : 0);

function changeFrom(raw: Record<string, unknown>): ProposalChange {
  const anchor = raw.anchor && typeof raw.anchor === 'object' ? raw.anchor as Record<string, unknown> : null;
  const status = str(raw.status, 'pending');
  return {
    id: str(raw.id), n: num(raw.n), op: str(raw.op, 'set'), path: str(raw.path), label: str(raw.label) || str(raw.path),
    before: raw.before, after: raw.after, reason: str(raw.reason),
    status: status === 'kept' || status === 'discarded' || status === 'stale' ? status : 'pending',
    staleReason: typeof raw.stale_reason === 'string' ? raw.stale_reason : null,
    anchor: anchor ? { quote: str(anchor.quote), prefix: str(anchor.prefix), suffix: str(anchor.suffix) } : null,
  };
}

export function proposalFrom(raw: Record<string, unknown>): Proposal {
  const counts = (raw.counts && typeof raw.counts === 'object' ? raw.counts : {}) as Record<string, unknown>;
  return {
    id: str(raw.id), app: str(raw.app), appName: str(raw.app_name) || str(raw.app), uri: str(raw.uri), title: str(raw.title) || str(raw.uri),
    request: str(raw.request), summary: str(raw.summary), agent: str(raw.agent), session: str(raw.session), status: str(raw.status),
    pending: num(counts.pending) + num(counts.stale), total: num(counts.total), updatedAt: str(raw.updated_at) || str(raw.ready_at),
    changes: asArray<Record<string, unknown>>(raw.changes).map(changeFrom),
  };
}

const at = (app: string, id: string) => `/api/hoard/proposals/${encodeURIComponent(app)}/${encodeURIComponent(id)}`;

/** The ones waiting, newest first. An unreachable Hub is an empty list, not an error on the page. */
export async function listProposals(signal?: AbortSignal): Promise<Proposal[]> {
  const raw = await getJson<{ proposals?: unknown }>('/api/hoard/proposals', signal);
  return asArray<Record<string, unknown>>(raw.proposals).map(proposalFrom).filter((p) => p.id && p.app);
}

export async function getProposal(app: string, id: string, signal?: AbortSignal): Promise<Proposal> {
  const raw = await getJson<Record<string, unknown>>(at(app, id), signal);
  const inner = raw.proposal && typeof raw.proposal === 'object' ? raw.proposal as Record<string, unknown> : raw;
  return proposalFrom({ app, ...inner });
}

async function send(path: string, body: unknown): Promise<Record<string, unknown>> {
  const response = await fetch(path, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const raw = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok || raw.ok === false) throw new ApiError(str(raw.error) || str(raw.detail) || str(raw.message) || `${response.status}`, response.status);
  return raw;
}

/** What could not be applied comes back named; the rest is done. */
export async function decideProposal(app: string, id: string, choice: { keep?: string[] | 'all'; discard?: string[] | 'all' }): Promise<{ stale: number; failed: number }> {
  const raw = await send(`${at(app, id)}/decide`, choice);
  return { stale: asArray(raw.stale).length, failed: asArray(raw.failed).length };
}

export async function undoProposal(app: string, id: string): Promise<void> {
  await send(`${at(app, id)}/undo`, {});
}
