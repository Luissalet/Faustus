import { AlertTriangle, CheckCircle2, CircleSlash, Clock, RefreshCw, RotateCcw, WifiOff, type LucideIcon } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Button, Skeleton } from '../../components';
import { relativeTime } from '../../adapters/home';
import {
  LANE_SETTINGS,
  formatOverlap,
  laneAttention,
  laneBackendFrom,
  loadStatus,
  saveLaneBackend,
  summarizeLaneError,
  type CentralMemoryLane,
  type LaneAttention,
  type LaneBackend,
  type LaneKey,
} from '../../adapters/brain';
import { t } from '../../i18n';

/** How often the counters are re-read while the section is on screen. */
const POLL_MS = 10_000;
/** How long "Saved" stays next to a selector. */
const SAVED_MS = 4_000;

type SaveState = { state: 'saving' | 'saved' | 'error'; message?: string };

function laneLabel(key: LaneKey): string {
  switch (key) {
    case 'brain':
      return t('Brain');
    case 'memory':
      return t('Memories#lane');
    case 'rag':
      return t('Documents');
    default:
      return t('Project concepts');
  }
}

function modeLabel(mode: LaneBackend): string {
  if (mode === 'local') return t('Local');
  if (mode === 'shadow') return t('Shadow');
  return t('Central memory');
}

const ATTENTION_ICON: Record<LaneAttention, LucideIcon> = {
  off: CircleSlash,
  idle: Clock,
  unreachable: WifiOff,
  errors: AlertTriangle,
  fallback: RotateCcw,
  ok: CheckCircle2,
};

/** Why a lane has no real read yet, from the server's stable code. */
function unavailableLabel(lane: CentralMemoryLane): string {
  switch (lane.readUnavailableCode) {
    case 'brain_live_vault':
      return t('the vault search is an instant index of your live notes, with a snippet the central memory cannot give, and the central memory only holds a one-off copy of the vault that is not kept up to date.');
    case 'rag_scores':
      return t('document results carry similarity scores that the chat filters with fixed thresholds; the central memory scores on another scale, and a search over every owner cannot be limited to one scope.');
    default:
      return lane.readUnavailableReason ?? t('this lane has no real read yet.');
  }
}

/** A fallback reason, as the server records it (`timeout`, `hub_down`, `client_error: X`...), in words. */
function fallbackReasonLabel(reason: string | null): string {
  const key = String(reason ?? '').split(':')[0].trim();
  switch (key) {
    case 'timeout':
      return t('too slow (past the deadline)');
    case 'hub_down':
      return t('hub unreachable');
    case 'app_down':
    case 'app_missing':
      return t('central memory not running');
    case 'auth':
      return t('not authorised');
    case 'empty':
      return t('found nothing');
    case 'unmapped':
      return t('nothing that matches the local data');
    case 'breaker_open':
      return t('paused after repeated failures');
    case 'busy':
      return t('too many reads at once');
    case 'mixed_owners':
      return t('the read mixed owners');
    case 'bad_answer':
      return t('unexpected answer');
    case '':
      return '—';
    default:
      return t('error');
  }
}

function breakerLabel(state: 'closed' | 'open' | 'half_open'): string {
  if (state === 'open') return t('Paused');
  if (state === 'half_open') return t('Trying again');
  return t('Active');
}

function ms(value: number | null): string {
  return value === null ? '—' : `${Math.round(value)} ms`;
}

function attentionLabel(attention: LaneAttention, realRead: boolean): string {
  switch (attention) {
    case 'off':
      return t('Not compared');
    case 'idle':
      return realRead ? t('Waiting for the first read') : t('Waiting for the first comparison');
    case 'unreachable':
      return t('Central memory unreachable');
    case 'errors':
      return t('Recent errors');
    case 'fallback':
      return t('Last read answered locally');
    default:
      return t('Responding');
  }
}

function reachableLabel(lane: CentralMemoryLane): string {
  if (lane.reachable === null) return t('Not asked yet');
  return lane.reachable ? t('Yes') : t('No');
}
/**
 * "Central memory": the four knowledge reads (vault, memories, documents,
 * project concepts) that can be compared in the background with the app
 * family's central memory. One row per lane with its mode, saved at once
 * through `PUT /api/brain/settings`, and the counters the server computes
 * from the comparison log (`GET /api/brain/status` -> `mopple_lanes`).
 * Re-read every few seconds while the section is on screen and the tab is
 * visible; rows are keyed by lane, so a refresh never takes the focus away
 * from a selector.
 */
export function CentralMemory() {
  const [lanes, setLanes] = useState<CentralMemoryLane[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const [pending, setPending] = useState<Partial<Record<LaneKey, LaneBackend>>>({});
  const [saves, setSaves] = useState<Partial<Record<LaneKey, SaveState>>>({});
  const [onScreen, setOnScreen] = useState(true);
  const sectionRef = useRef<HTMLElement | null>(null);
  const alive = useRef(true);
  const seq = useRef(0);
  const savedTimers = useRef<Partial<Record<LaneKey, number>>>({});

  useEffect(() => {
    alive.current = true;
    const timers = savedTimers.current;
    return () => {
      alive.current = false;
      for (const id of Object.values(timers)) window.clearTimeout(id);
    };
  }, []);

  const refresh = useCallback(async (quiet = false) => {
    const mine = ++seq.current;
    if (!quiet) setRefreshing(true);
    try {
      const status = await loadStatus();
      if (!alive.current || mine !== seq.current) return;
      setLanes(status.centralMemory);
      setLoadError(null);
      setUpdatedAt(Date.now());
    } catch (e) {
      if (!alive.current || mine !== seq.current) return;
      setLoadError(String((e as Error)?.message ?? e));
    } finally {
      if (alive.current && !quiet) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const el = sectionRef.current;
    if (!el || typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver((entries) => {
      const entry = entries[entries.length - 1];
      if (entry) setOnScreen(entry.isIntersecting);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!onScreen) return;
    const id = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh(true);
    }, POLL_MS);
    return () => window.clearInterval(id);
  }, [onScreen, refresh]);

  async function change(key: LaneKey, backend: LaneBackend) {
    const timer = savedTimers.current[key];
    if (timer) window.clearTimeout(timer);
    setPending((p) => ({ ...p, [key]: backend }));
    setSaves((s) => ({ ...s, [key]: { state: 'saving' } }));
    try {
      const saved = await saveLaneBackend(key, backend);
      if (!alive.current) return;
      const now = laneBackendFrom(saved[LANE_SETTINGS[key]] ?? backend);
      setLanes((current) => current?.map((lane) => (lane.key === key
        ? { ...lane, backend: now, effective: now === 'local' ? 'local' : now === 'mopple' && lane.readAvailable ? 'mopple' : 'shadow' }
        : lane)) ?? current);
      setSaves((s) => ({ ...s, [key]: { state: 'saved' } }));
      savedTimers.current[key] = window.setTimeout(() => {
        if (alive.current) setSaves((s) => (s[key]?.state === 'saved' ? { ...s, [key]: undefined } : s));
      }, SAVED_MS);
      void refresh(true);
    } catch (e) {
      if (!alive.current) return;
      setSaves((s) => ({ ...s, [key]: { state: 'error', message: String((e as Error)?.message ?? e) } }));
    } finally {
      if (alive.current) {
        setPending((p) => {
          const next = { ...p };
          delete next[key];
          return next;
        });
      }
    }
  }

  const nothingCompared = !!lanes && lanes.every((lane) => lane.backend === 'local' && lane.comparisons === 0);
  return (
    <section ref={sectionRef} className="fs-brain__cm" aria-labelledby="brain-central-memory-title" data-testid="central-memory">
      <header className="fs-brain__cm-head">
        <h3 id="brain-central-memory-title">{t('Central memory')}</h3>
        <Button variant="ghost" size="sm" icon={RefreshCw} label={t('Refresh')} loading={refreshing} onClick={() => void refresh()} testId="central-memory-refresh" />
      </header>
      <p className="fs-muted">{t('Four knowledge reads can be compared with, or answered by, the central memory of the app family. The local store is always the fallback.')}</p>
      <ul className="fs-brain__cm-modes" aria-label={t('Modes')}>
        <li>
          <strong>{t('Local')}</strong>: {t('only the local store is read; the central memory is never asked.')}
        </li>
        <li>
          <strong>{t('Shadow')}</strong>: {t('the local store answers and the same read is repeated against the central memory in the background, to compare them.')}
        </li>
        <li>
          <strong>{t('Central memory')}</strong>: {t('where the lane has a real read, the central memory answers within a short deadline and the local store answers whenever it fails, is slow or finds nothing; elsewhere it behaves like Shadow.')}
        </li>
      </ul>

      {!lanes && !loadError && <Skeleton label={t('Reading the comparison counters')} count={4} height="72px" />}
      {loadError && (
        <div className="fs-notice fs-brain__cm-error" data-tone="danger" role="alert" data-testid="central-memory-load-error">
          <span>{t('The comparison counters could not be read: {error}', { error: summarizeLaneError(loadError) })}</span>
          <Button variant="secondary" size="sm" label={t('Retry')} onClick={() => void refresh()} testId="central-memory-retry" />
        </div>
      )}
      {nothingCompared && (
        <p className="fs-notice" data-testid="central-memory-empty">
          {t('No lane is compared yet. Choose Shadow on a lane to start comparing it.')}
        </p>
      )}
      {lanes && (
        <ul className="fs-brain__cm-lanes">
          {lanes.map((lane) => {
            const attention = laneAttention(lane);
            const Icon = ATTENTION_ICON[attention];
            const value = pending[lane.key] ?? lane.backend;
            const save = saves[lane.key];
            const selectId = `central-memory-mode-${lane.key}`;
            const titleId = `central-memory-lane-${lane.key}-title`;
            return (
              <li key={lane.key} className="fs-brain__cm-lane" data-attention={attention} data-testid={`central-memory-lane-${lane.key}`} aria-labelledby={titleId}>
                <div className="fs-brain__cm-lane-head">
                  <h4 id={titleId}>{laneLabel(lane.key)}</h4>
                  <span className="fs-brain__cm-badge" data-attention={attention} data-testid={`central-memory-attention-${lane.key}`}>
                    <Icon size={13} aria-hidden="true" /> {attentionLabel(attention, lane.effective === 'mopple')}
                  </span>
                </div>
                <div className="fs-brain__cm-mode">
                  <label htmlFor={selectId}>{t('Mode')}</label>
                  <select
                    id={selectId}
                    className="fs-field"
                    value={value}
                    aria-busy={save?.state === 'saving' || undefined}
                    onChange={(e) => void change(lane.key, laneBackendFrom(e.target.value))}
                    data-testid={selectId}
                  >
                    <option value="local">{modeLabel('local')}</option>
                    <option value="shadow">{modeLabel('shadow')}</option>
                    <option value="mopple">{modeLabel('mopple')}</option>
                  </select>
                  <span className="fs-brain__cm-save" role="status" aria-live="polite" data-state={save?.state} data-testid={`central-memory-save-${lane.key}`}>
                    {save?.state === 'saving' && t('Saving…')}
                    {save?.state === 'saved' && t('Saved')}
                    {save?.state === 'error' && t('Not saved: {error}', { error: summarizeLaneError(save.message ?? '') })}
                  </span>
                </div>
                {lane.readAvailable === true && (
                  <p className="fs-brain__cm-read" data-available="true" data-testid={`central-memory-read-${lane.key}`}>
                    {t('Real read available: with Central memory, this lane is answered by the central memory.')}
                  </p>
                )}
                {lane.readAvailable === false && (
                  <p className="fs-brain__cm-read" data-available="false" data-testid={`central-memory-read-${lane.key}`}>
                    {value === 'mopple' ? t('Still as Shadow') : t('No real read yet')}: {unavailableLabel(lane)}
                  </p>
                )}
                {lane.effective === 'mopple' && lane.read && (
                  <dl className="fs-brain__cm-stats" data-testid={`central-memory-read-stats-${lane.key}`}>
                    <div>
                      <dt>{t('Served by the central memory')}</dt>
                      <dd data-testid={`central-memory-served-${lane.key}`}>{lane.read.servedByMopple}</dd>
                    </div>
                    <div>
                      <dt>{t('Answered locally instead')}</dt>
                      <dd data-testid={`central-memory-fallbacks-${lane.key}`}>{lane.read.fallbacks}</dd>
                    </div>
                    <div>
                      <dt>{t('Last reason')}</dt>
                      <dd data-testid={`central-memory-fallback-reason-${lane.key}`} title={lane.read.lastFallbackReason ?? undefined}>
                        {fallbackReasonLabel(lane.read.lastFallbackReason)}
                        {lane.read.lastFallbackTs && ` (${relativeTime(lane.read.lastFallbackTs) || lane.read.lastFallbackTs})`}
                      </dd>
                    </div>
                    <div>
                      <dt>{t('Central memory latency (median / p95)')}</dt>
                      <dd>{ms(lane.read.moppleMsP50)} / {ms(lane.read.moppleMsP95)}</dd>
                    </div>
                    <div>
                      <dt>{t('Deadline')}</dt>
                      <dd>{ms(lane.read.timeoutMs)}</dd>
                    </div>
                    <div>
                      <dt>{t('Central memory reads')}</dt>
                      <dd data-testid={`central-memory-breaker-${lane.key}`}>{breakerLabel(lane.read.breaker)}</dd>
                    </div>
                  </dl>
                )}
                {/* Under a real read no comparison is made: the comparison counters show only when there is history. */}
                {!(lane.effective === 'mopple' && lane.read && lane.comparisons === 0) && (
                <dl className="fs-brain__cm-stats" data-testid={`central-memory-compare-stats-${lane.key}`}>
                  <div>
                    <dt>{t('Comparisons')}</dt>
                    <dd data-testid={`central-memory-comparisons-${lane.key}`}>{lane.comparisons}</dd>
                  </div>
                  <div>
                    <dt>{t('Mean overlap')}</dt>
                    <dd>{formatOverlap(lane.meanOverlap)}</dd>
                  </div>
                  <div>
                    <dt>{t('Errors')}</dt>
                    <dd data-testid={`central-memory-errors-${lane.key}`}>{lane.errors}</dd>
                  </div>
                  <div>
                    <dt>{t('Central memory responds')}</dt>
                    <dd data-testid={`central-memory-reachable-${lane.key}`}>{reachableLabel(lane)}</dd>
                  </div>
                  <div>
                    <dt>{t('Skipped (queue full)')}</dt>
                    <dd>{lane.dropped}</dd>
                  </div>
                  <div>
                    <dt>{t('Last comparison')}</dt>
                    <dd>{lane.lastTs ? relativeTime(lane.lastTs) || lane.lastTs : t('never')}</dd>
                  </div>
                </dl>
                )}
                {lane.lastError && (
                  <p className="fs-brain__cm-last-error" title={lane.lastError.error} data-testid={`central-memory-last-error-${lane.key}`}>
                    <strong>{t('Last error')}</strong>
                    {lane.lastError.ts && ` (${relativeTime(lane.lastError.ts) || lane.lastError.ts})`}: {summarizeLaneError(lane.lastError.error)}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {lanes && updatedAt !== null && (
        <p className="fs-muted" data-testid="central-memory-updated">
          {t('Updated {when}. Refreshes on its own every {n} s while visible.', { when: relativeTime(updatedAt / 1000) || t('just now'), n: POLL_MS / 1000 })}
        </p>
      )}
    </section>
  );
}