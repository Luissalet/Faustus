import { serverSaid } from '../lib/server-said';
import { ApiError, asArray } from './api';

/**
 * The "no room in VRAM — unload which?" question a loader asks before it
 * loads a model that does not fit next to what is resident (OBJ-1). The
 * loader publishes it as a progress event with `phase: "vram_blocked"`; the
 * screen shows the residents; the click goes back through `resolveAdmission`
 * and the loader continues — or not.
 */

export interface VramResident {
  name: string;
  inVramBytes: number;
  totalBytes: number;
  spillBytes: number;
  ctx: number;
  /** X-D: this is the owner's default chat model — Faustus keeps it loaded
   *  on its own and it yields automatically rather than needing a tick. */
  isDefault: boolean;
}

/** X-D: `phase: "yielding"` — the default model is stepping aside for a
 *  model the person explicitly picked; a one-line status, never a dialog. */
export interface VramYielding {
  message: string;
}

export interface VramBlocked {
  ticket: string;
  model: string;
  measured: boolean;
  sizeBytes: number;
  kvBytes: number;
  needBytes: number;
  budgetAlongsideBytes: number;
  budgetIfUnloadedBytes: number;
  shortfallBytes: number;
  vramTotalBytes: number;
  gpuCount: number;
  gpuName: string;
  residents: VramResident[];
  suggestion: string[];
  suggestionEnough: boolean;
  /** What "load anyway" means for system RAM: the shortfall spills there.
   *  Absent when the server could not read memory (no psutil). */
  ramAvailableBytes?: number;
  ramTotalBytes?: number;
  /** The spill would take more than three quarters of the free RAM — the
   *  shape of the 08-09-2026 crash. */
  forcedLoadDangerous?: boolean;
}

export type AdmissionAction = 'unload' | 'proceed' | 'cancel';

/** Parse a `yielding` progress event; undefined for anything else. */
export function vramYieldingFrom(raw: Record<string, unknown>): VramYielding | undefined {
  if (raw.phase !== 'yielding') return undefined;
  return { message: serverSaid(String(raw.message ?? '')) };
}

function num(v: unknown): number {
  return typeof v === 'number' && Number.isFinite(v) ? v : 0;
}

/** Parse a `vram_blocked` progress event; undefined for anything else. */
export function vramBlockedFrom(raw: Record<string, unknown>): VramBlocked | undefined {
  if (raw.phase !== 'vram_blocked' || typeof raw.ticket !== 'string' || !raw.ticket) return undefined;
  return {
    ticket: raw.ticket,
    model: String(raw.model ?? ''),
    measured: raw.measured === true,
    sizeBytes: num(raw.size_bytes),
    kvBytes: num(raw.kv_bytes),
    needBytes: num(raw.need_bytes),
    budgetAlongsideBytes: num(raw.budget_alongside_bytes),
    budgetIfUnloadedBytes: num(raw.budget_if_unloaded_bytes),
    shortfallBytes: num(raw.shortfall_bytes),
    vramTotalBytes: num(raw.vram_total_bytes),
    gpuCount: num(raw.gpu_count) || 1,
    gpuName: String(raw.gpu_name ?? ''),
    residents: asArray<Record<string, unknown>>(raw, 'residents').map((r) => ({
      name: String(r.name ?? ''),
      inVramBytes: num(r.in_vram_bytes),
      totalBytes: num(r.total_bytes),
      spillBytes: num(r.spill_bytes),
      ctx: num(r.ctx),
      isDefault: r.default === true,
    })).filter((r) => r.name),
    suggestion: asArray<unknown>(raw, 'suggestion').map(String),
    suggestionEnough: raw.suggestion_enough === true,
    ramAvailableBytes: num(raw.ram_available_bytes) || undefined,
    ramTotalBytes: num(raw.ram_total_bytes) || undefined,
    forcedLoadDangerous: raw.forced_load_dangerous === true,
  };
}

/**
 * `POST /api/model/serve`'s 409 `serve.vram_blocked` body — `{"error",
 * "error_class": "serve.vram_blocked", "ticket", ...assessment}`, the SAME
 * `assess()`-shaped keys as a loader's own `vram_blocked` progress event
 * (INF-05 B2's `admit_bytes`: "un assessment que tenga las MISMAS claves
 * que assess() devuelve … para que VramAdmissionDialog/vramBlockedFrom lo
 * pinte sin cambios"), just without the `phase` tag `vramBlockedFrom`
 * otherwise requires. Reuses `vramBlockedFrom` exactly the way
 * `adapters/localModels.ts::loadModel` already does for the Local models
 * "Load" button's own 409 (`{...detail.admission, phase: 'vram_blocked'}`)
 * — never a second parser for the same shape.
 */
export function vramBlockedFromServeError(raw: Record<string, unknown>): VramBlocked | undefined {
  if (raw.error_class !== 'serve.vram_blocked' || typeof raw.ticket !== 'string' || !raw.ticket) return undefined;
  return vramBlockedFrom({ ...raw, phase: 'vram_blocked' });
}

export async function resolveAdmission(ticket: string, action: AdmissionAction, names: string[] = []): Promise<void> {
  const res = await fetch(`/api/local-models/admission/${encodeURIComponent(ticket)}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, names }),
  });
  if (!res.ok) {
    let detail = '';
    try {
      detail = String(((await res.json()) as { detail?: unknown }).detail ?? '');
    } catch {
      /* not json */
    }
    throw new ApiError(detail || `admission responded ${res.status}`, res.status);
  }
}
