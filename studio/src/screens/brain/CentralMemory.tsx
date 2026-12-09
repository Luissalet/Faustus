import { AlertTriangle, CheckCircle2, CircleSlash, Clock, RefreshCw, WifiOff, type LucideIcon } from 'lucide-react';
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
  ok: CheckCircle2,
};

function attentionLabel(attention: LaneAttention): string {
  switch (attention) {
    case 'off':
      return t('Not compared');
    case 'idle':
      return t('Waiting for the first comparison');
    case 'unreachable':
      return t('Central memory unreachable');
    case 'errors':
      return t('Recent errors');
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
      setLanes((current) => current?.map((lane) => (lane.key === key ? { ...lane, backend: now, effective: now === 'local' ? 'local' : 'shadow' } : lane)) ?? current);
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
      <p className="fs-muted">{t('Compares four knowledge reads with the central memory of the app family. Answers still come from the local store.')}</p>
      <ul className="fs-brain__cm-modes" aria-label={t('Modes')}>
        <li>
          <strong>{t('Local')}</strong>: {t('only the local store is read; the central memory is never asked.')}
        </li>
        <li>
          <strong>{t('Shadow')}</strong>: {t('the local store answers and the same read is repeated against the central memory in the background, to compare them.')}
        </li>
        <li>
          <strong>{t('Central memory')}</strong>: {t('meant to let the central memory answer; for now it behaves exactly like Shadow.')}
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
                    <Icon size={13} aria-hidden="true" /> {attentionLabel(attention)}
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
                {value === 'mopple' && <p className="fs-muted">{t('Behaves as Shadow for now.')}</p>}
                <dl className="fs-brain__cm-stats">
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