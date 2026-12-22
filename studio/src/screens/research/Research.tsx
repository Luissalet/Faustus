import {
  Check,
  ChevronDown,
  Copy,
  Cpu,
  Download,
  ExternalLink,
  Headphones,
  Library,
  ListPlus,
  MessageSquare,
  Maximize2,
  Pencil,
  Play,
  RefreshCw,
  Telescope,
  Trash2,
  X,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router';
import { Button, Dialog, EmptyState, IconButton, Menu, Skeleton, Toast } from '../../components';
import { listModels, type ModelRoute } from '../../adapters/chat';
import {
  activeResearch,
  applyResearchFit,
  cancelResearch,
  CATEGORIES,
  categoryLabel,
  deleteResearch,
  discussResearch,
  dismissResearch,
  exportFormats,
  exportUrl,
  followResearch,
  loadResearchLibrary,
  phaseLabel,
  reportUrl,
  researchFit,
  researchResult,
  resumeResearch,
  searchProviders,
  startResearch,
  type CoverageNode,
  type ResearchCheckpoint,
  type ResearchFit,
  type ResearchItem,
  type ResearchProgress,
  type ResearchResult,
  type ResearchSettings,
  type ResearchSource,
  type SearchProvider,
} from '../../adapters/research';
import { summarise } from '../../lib/researchVerdicts';
import { BlindReviewPanel, SourceVerdict, VerificationSummary } from './Verification';
import { relativeTime } from '../../adapters/home';
import { t, tn } from '../../i18n';
import { safeExternal } from '../../lib/markdown';
import { Rich } from '../rich';
import { Vitals } from '../studio/Vitals';
import { VramAdmissionDialog } from '../VramAdmissionDialog';
import { PodcastPanel } from './Podcast';
import { BrowsePage } from './BrowsePage';
import { ConnectedSources, ConnectedTimeline, ConnectedReport, ConnectedSourceLabel } from './ConnectedResearch';
import { connectedTitle, groupEntries, sourceGroup, sourceGroups, sourceLocation, splitConnectedBibliography } from './connectedSources';
import { OfficialOnlyFilter, SourceAuthorityFlags, officialCountOf, visibleSources } from './SourceAuthority';
import '../research.css';

/**
 * Deep Research: a question goes in, the agent searches, reads and
 * reflects for a few rounds, and a report with sources comes out. The
 * screen is the queue (what you want researched), what is running (with
 * its phase and clock), and what finished (report, sources, and what to
 * do with it). The library keeps every report; this is the workbench.
 */

type JobStatus = 'queued' | 'running' | 'done' | 'error' | 'cancelled' | 'interrupted';

interface Job {
  id: string;
  sessionId: string | null;
  query: string;
  settings: ResearchSettings;
  status: JobStatus;
  progress: ResearchProgress | null;
  startedAt: number;
  finishedAt: number;
  result: ResearchResult | null;
  error: string;
  sourceCount: number;
  /** What the run warned about on the way (one engine answering, a
   *  synthesis that failed, pages already read…) — kept, because a
   *  warning that scrolls past in the phase line explains a thin report. */
  warnings?: string[];
  /** Set only when status is 'interrupted' AND the marker has a checkpoint
   *  to resume from — an interrupted run with nothing confirmed yet has no
   *  Resume button, same as before this existed (see `follow` and the
   *  active-research adoption effect). */
  checkpoint?: ResearchCheckpoint;
}

const QUEUE_KEY = 'fs-research-queue';
const SETTINGS_KEY = 'fs-research-settings';
const DISMISSED_KEY = 'fs-research-dismissed';

/** Reasoning levels for a run (src/mode_effort.py). */
const EFFORTS: { value: string; label: string; short: string }[] = [
  { value: '', label: 'Auto (strongest)', short: 'max reasoning' },
  { value: 'max', label: 'Maximum', short: 'max reasoning' },
  { value: 'high', label: 'High', short: 'high reasoning' },
  { value: 'medium', label: 'Medium', short: 'medium reasoning' },
  { value: 'low', label: 'Low', short: 'low reasoning' },
  { value: 'off', label: 'Off (fastest)', short: 'no reasoning' },
];

const DEFAULT_SETTINGS: ResearchSettings = { maxRounds: 0, category: '', searchProvider: '', endpointId: '', model: '' };

function readJson<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}

function writeJson(key: string, value: unknown) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* private mode */
  }
}

function uid(): string {
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/** The Resume button's one-line explainer: what the checkpoint kept. */
function checkpointLine(cp: ResearchCheckpoint): string {
  return t('Keeps {rounds}, {sources} and {parts}', {
    rounds: tn(cp.roundsDone, '{n} round', '{n} rounds'),
    sources: tn(cp.sources, '{n} source', '{n} sources'),
    parts: tn(cp.reportParts, '{n} report part', '{n} report parts'),
  });
}

function elapsed(from: number, to: number): string {
  const s = Math.max(0, Math.floor(((to || Date.now()) - from) / 1000));
  const m = Math.floor(s / 60);
  return m ? `${m}m ${String(s % 60).padStart(2, '0')}s` : `${s}s`;
}

const HINTS = [
  'Compare the three best e-bikes under 2000 € sold in Spain',
  'What changed in the EU AI Act for open-weight models in 2026?',
  'How do I run a Postgres read replica on a Raspberry Pi 5?',
  'Is intermittent fasting worth it for someone who lifts three times a week?',
];

/* ── Pieces ── */

/** The run's warnings, kept on the card: a phase line scrolls past, a thin
 *  report does not explain itself. */
function JobWarnings({ warnings }: { warnings?: string[] }) {
  if (!warnings || warnings.length === 0) return null;
  return (
    <ul className="fs-rs__warnings" data-testid="research-warnings">
      {warnings.map((w) => (
        <li key={w}>{w}</li>
      ))}
    </ul>
  );
}

function Clock({ from }: { from: number }) {
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => tick((n) => n + 1), 1000);
    return () => window.clearInterval(timer);
  }, []);
  return <span className="fs-rs__clock">{elapsed(from, 0)}</span>;
}

function Orbit({ progress, maxRounds }: { progress: ResearchProgress | null; maxRounds: number }) {
  const round = progress?.round ?? 0;
  const total = maxRounds || Math.max(round, 3);
  const phases = ['planning', 'searching', 'reading', 'analyzing', 'writing'];
  const at = phases.indexOf(progress?.phase ?? '');
  return (
    <div className="fs-rs__orbit" aria-hidden="true">
      {Array.from({ length: Math.min(total, 8) }, (_, i) => (
        <span key={i} className="fs-rs__dot" data-done={i + 1 < round || progress?.phase === 'writing' || undefined} data-now={i + 1 === round && progress?.phase !== 'writing' ? true : undefined} />
      ))}
      <span className="fs-rs__phase-bar">
        {phases.map((p, i) => (
          <span key={p} className="fs-rs__phase" data-on={i <= at || undefined} />
        ))}
      </span>
    </div>
  );
}

const COVERAGE_LABEL: Record<CoverageNode['status'], string> = {
  covered: t('Covered'),
  insufficient: t('Thin — one source so far'),
  pending: t('Not touched yet'),
};

/**
 * RES-01: the brief's own schema — every bullet it was broken into, none
 * dropped — against how much of it the evidence gathered SO FAR actually
 * addresses. Deterministic word-overlap, no model call
 * (`src/deep_research.py::_coverage_snapshot`), refreshed once per round.
 * Empty for a short, single-topic query — there is no schema to map, not a
 * missing feature.
 */
export function CoverageMap({ coverage }: { coverage: CoverageNode[] }) {
  if (coverage.length === 0) return null;
  const counts = { covered: 0, insufficient: 0, pending: 0 };
  for (const node of coverage) counts[node.status]++;
  return (
    <details className="fs-rs__coverage" data-testid="research-coverage-map">
      <summary className="fs-sum">
        {t('Coverage of the brief')} ·{' '}
        {t('{covered} covered, {thin} thin, {pending} not yet', { covered: counts.covered, thin: counts.insufficient, pending: counts.pending })}
      </summary>
      <ol className="fs-rs__coverage-list">
        {coverage.map((node) => (
          <li key={node.index} className="fs-rs__coverage-row" data-status={node.status}>
            <span className="fs-rs__coverage-q">{node.question}</span>
            <span className="fs-rs__coverage-status">{COVERAGE_LABEL[node.status]}</span>
          </li>
        ))}
      </ol>
    </details>
  );
}

/** The numbers the run itself recorded (rounds, URLs, pruning, confidence,
 *  why it stopped, how much of the report is cited), as the server sent them. */
const STAT_ORDER = ['Duration', 'Rounds', 'Queries', 'URLs', 'Pruned', 'Confidence', 'Stopped', 'Citations', 'Claims cited', 'Model', 'Search', 'Category'];

function ResearchStats({ stats }: { stats: Record<string, string> }) {
  const keys = [...STAT_ORDER.filter((k) => stats[k]), ...Object.keys(stats).filter((k) => !STAT_ORDER.includes(k) && stats[k])];
  if (keys.length === 0) return null;
  return (
    <dl className="fs-rs__stats" data-testid="research-stats">
      {keys.map((k) => (
        <div key={k} className="fs-rs__stat">
          <dt>{t(k)}</dt>
          <dd>{stats[k]}</dd>
        </div>
      ))}
    </dl>
  );
}

function SourceLink({ source, connected }: { source: ResearchSource; connected?: boolean }) {
  const title = connected ? connectedTitle(source) : source.title || source.url;
  const location = connected ? sourceLocation(source) : {};
  const label = <>
    <span className={connected ? 'fs-rs__citation-title' : undefined} title={connected ? title : undefined}>{title}</span>
    {location.line && <span className="fs-rs__citation-location">{t('Line {n}', { n: location.line })}</span>}
    {location.chunk && <span className="fs-rs__citation-location">{t('Excerpt {n}', { n: location.chunk })}</span>}
    {location.page && <span className="fs-rs__citation-location">{t('Page {n}', { n: location.page })}</span>}
  </>;
  const url = safeExternal(source.url);
  const className = connected ? 'fs-rs__citation-link' : undefined;
  return url
    ? <a className={className} href={url} target="_blank" rel="noopener noreferrer">{label}</a>
    : <span className={className}>{label}</span>;
}

function SourceDetails({ source: s, checked }: { source: ResearchSource; checked: boolean }) {
  return <>
    <SourceAuthorityFlags source={s} />
    {s.excerpt && <span className="fs-rs__source-flag" data-tone="info">{t('Partial')}</span>}
    {s.duplicateOf && <span className="fs-rs__source-flag" data-tone="info" title={s.duplicateOf}>{t('duplicate content')}</span>}
    {s.stale && <span className="fs-rs__source-flag" data-tone="warning">
      {s.ageDays != null ? t('stale · {n}d old', { n: Math.round(s.ageDays) }) : t('stale')}
    </span>}
    {s.fromCapture && <span className="fs-rs__source-flag" data-tone="info" title={s.captureModel || undefined}>{t('read from a screenshot')}</span>}
    {checked && <SourceVerdict source={s} />}
  </>;
}

/** The sources of a report, each with what the citation check made of it. */
export function SourceList({ sources, connectedProgress }: { sources: ResearchSource[]; connectedProgress?: ResearchProgress }) {
  const [officialOnly, setOfficialOnly] = useState(false);
  if (sources.length === 0) return null;
  const checked = summarise(sources).checked;
  const officialCount = officialCountOf(sources);
  const shown = visibleSources(sources, officialOnly);
  const names = sourceGroups(connectedProgress?.timeline ?? [], sources);
  const groups = connectedProgress && groupEntries(shown, s => (
    names.get(s.sourceId ?? '') ?? sourceGroup(s.sourceId ?? '', s.appId)
  ));
  const renderRows = (entries: ResearchSource[]) => entries.map((s, i) => (
    <li key={`${s.url}-${i}`}>
      <SourceLink source={s} connected={!!connectedProgress} />
      <SourceDetails source={s} checked={checked} />
    </li>
  ));
  return (
    <details className="fs-rs__sources" data-testid="research-sources">
      <summary className="fs-sum">{connectedProgress ? t('Consulted sources ({n})', { n: sources.length }) : tn(sources.length, '{n} source', '{n} sources')}{officialCount > 0 ? ` · ${t('{n} official', { n: officialCount })}` : ''}</summary>
      <OfficialOnlyFilter count={officialCount} checked={officialOnly} onChange={setOfficialOnly} />
      {groups ? groups.map(group => <section key={group.key}>
        <h4 className="fs-rs__source-heading"><ConnectedSourceLabel group={group} /></h4>
        <ul className="fs-rs__citation-rows">{renderRows(group.entries)}</ul>
      </section>) : <ol>{renderRows(shown)}</ol>}
    </details>
  );
}

function ReportContents({ id, result }: { id: string; result: ResearchResult }) {
  const { sources, connectedProgress } = result;
  const report = connectedProgress ? splitConnectedBibliography(result.result, sources) : null;
  const names = sourceGroups(connectedProgress?.timeline ?? [], sources);
  const citations = groupEntries(report?.citations ?? [], ({ source }) => (
    names.get(source.sourceId ?? '') ?? sourceGroup(source.sourceId ?? '', source.appId)
  ));
  return <ConnectedReport id={id} sources={sources}>
    <div className="fs-prose fs-rs__prose"><Rich text={report?.before ?? result.result} /></div>
    {citations.length > 0 && <section className="fs-rs__bibliography" data-testid="connected-research-bibliography">
      <h3>{t('Sources')}</h3>
      {citations.map(group => <section key={group.key}>
        <h4 className="fs-rs__source-heading"><ConnectedSourceLabel group={group} /></h4>
        <ol className="fs-rs__citation-rows" aria-label={t(group.name)}>
          {group.entries.map(({ number, source }) => <li key={number} value={number}>
            <SourceLink source={source} connected />
          </li>)}
        </ol>
      </section>)}
    </section>}
    {report?.after && <div className="fs-prose fs-rs__prose"><Rich text={report.after} /></div>}
    <SourceList sources={sources} connectedProgress={connectedProgress} />
  </ConnectedReport>;
}

/** The report of a run this browser did not start (it is listed from the server
 *  after a reload): read on demand, with what the run recorded about itself. */
function RecentReport({ id, open }: { id: string; open: boolean }) {
  const [result, setResult] = useState<ResearchResult | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const asked = useRef(false);
  useEffect(() => {
    if (!open || asked.current) return;
    asked.current = true;
    setLoading(true);
    setError('');
    researchResult(id).then(setResult)
      .catch((e: unknown) => { asked.current = false; setError(e instanceof Error ? e.message : String(e)); })
      .finally(() => setLoading(false));
  }, [open, id]);
  return (
    <>
      {open && (
        <div className="fs-rs__report" data-testid="research-recent-report">
          {loading && <Skeleton label={t('Loading the report')} count={3} height="20px" />}
          {error && <p className="fs-rs__meta">{t('Could not load the report: {e}', { e: error })}</p>}
          {result?.stats && <ResearchStats stats={result.stats} />}
          <ConnectedTimeline progress={result?.connectedProgress} sources={result?.sources} />
          {result && <VerificationSummary sources={result.sources} review={result.blindReview} />}
          {result && <BlindReviewPanel review={result.blindReview} />}
          {result && <ReportContents id={id} result={result} />}
        </div>
      )}
    </>
  );
}

function ResultCard({ job, formats, onDiscuss, onDelete, onDismiss, say }: { job: Job; formats: string[]; onDiscuss: () => void; onDelete: () => void; onDismiss: () => void; say: (m: string, tone?: 'ok' | 'warn') => void }) {
  const [open, setOpen] = useState(false);
  const [podcast, setPodcast] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const r = job.result;
  const copy = async () => {
    if (!r) return;
    try {
      await navigator.clipboard.writeText(r.result);
      say(t('Report copied.'));
    } catch {
      say(t('Could not copy.'), 'warn');
    }
  };
  const sources = r?.sources ?? [];
  return (
    <article className="fs-rs__job" data-status="done" data-testid="research-done">
      <header className="fs-rs__job-head">
        <Check size={14} className="fs-rs__ok" aria-hidden="true" />
        <div className="fs-rs__job-text">
          <h3 className="fs-rs__query">{job.query}</h3>
          <p className="fs-rs__meta">
            {job.startedAt && job.finishedAt ? `${elapsed(job.startedAt, job.finishedAt)} · ` : ''}
            {tn(sources.length || job.sourceCount, '{n} source', '{n} sources')}
            {r?.category ? ` · ${categoryLabel(r.category)}` : ''}
            {sources.length === 0 && job.sourceCount === 0 ? ` · ${t('nothing could be read: check the search provider')}` : ''}
          </p>
          <JobWarnings warnings={job.warnings} />
        </div>
        <IconButton icon={X} label={t('Clear from the list')} size="sm" onClick={onDismiss} />
      </header>
      {r && (
        <>
          <Button variant="ghost" size="sm" icon={ChevronDown} label={open ? t('Hide the report') : t('Show the report')} onClick={() => setOpen((o) => !o)} testId="research-toggle-report" />
          {open && (
            <div className="fs-rs__report">
              <ConnectedTimeline progress={r.connectedProgress} sources={sources} />
              {r.stats && <ResearchStats stats={r.stats} />}
              <VerificationSummary sources={sources} review={r.blindReview} />
              <BlindReviewPanel review={r.blindReview} />
              <ReportContents id={job.sessionId ?? ''} result={r} />
            </div>
          )}
        </>
      )}
      <footer className="fs-rs__actions">
        {job.sessionId && (
          <a className="fs-btn" data-variant="secondary" data-size="sm" href={reportUrl(job.sessionId)} target="_blank" rel="noopener">
            <ExternalLink size={16} aria-hidden="true" />
            <span>{t('Visual report')}</span>
          </a>
        )}
        <Button variant="secondary" size="sm" icon={MessageSquare} label={t('Discuss')} loading={busy === 'discuss'} onClick={() => { setBusy('discuss'); onDiscuss(); }} title={t('A chat that starts with this report as context')} />
        {job.sessionId && (
          <Menu
            trigger={<Button variant="ghost" size="sm" icon={Download} label={t('Export')} />}
            items={formats.map((f) => ({ label: f.toUpperCase(), onSelect: () => window.open(exportUrl(job.sessionId as string, f), '_blank', 'noopener') }))}
          />
        )}
        {job.sessionId && (
          <Button variant="ghost" size="sm" icon={Headphones} label={t('Podcast')} onClick={() => setPodcast((v) => !v)} title={t('Make or play the podcast of this report')} testId="research-podcast-toggle" />
        )}
        <IconButton icon={Copy} label={t('Copy the report')} size="sm" onClick={() => void copy()} />
        <span className="fs-spacer" />
        <Button variant="ghost" size="sm" icon={Trash2} label={t('Delete')} onClick={onDelete} />
      </footer>
      {podcast && job.sessionId && <PodcastPanel researchId={job.sessionId} autostart say={say} />}
    </article>
  );
}

function FitCard({ say }: { say: (m: string, tone?: 'ok' | 'warn') => void }) {
  const [fit, setFit] = useState<ResearchFit | null | 'loading'>(null);
  const [busy, setBusy] = useState(false);
  const load = () => {
    setFit('loading');
    researchFit()
      .then(setFit)
      .catch((err: Error) => {
        setFit(null);
        say(err.message || t('Could not read the recommendation.'), 'warn');
      });
  };
  const apply = async (fixes: boolean) => {
    setBusy(true);
    try {
      const r = await applyResearchFit(fixes);
      say(tn(r.applied.length, 'Profile «{tier}» applied: {n} setting changed.', 'Profile «{tier}» applied: {n} settings changed.', { tier: r.tier }));
      load();
    } catch (err) {
      say((err as Error).message || t('Could not apply the profile.'), 'warn');
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="fs-rs__fit" aria-labelledby="rs-fit">
      <header className="fs-rs__fit-head">
        <Cpu size={14} aria-hidden="true" />
        <h2 id="rs-fit">{t('Fit for this machine')}</h2>
        <span className="fs-spacer" />
        {fit === null && <Button variant="ghost" size="sm" label={t('Check')} onClick={load} testId="research-fit" />}
        {fit && fit !== 'loading' && <IconButton icon={RefreshCw} label={t('Check again')} size="sm" onClick={load} />}
      </header>
      {fit === null && <p className="fs-muted">{t('Faustus can pick rounds, timeouts and concurrency for the GPU it finds, and fix a search provider that would leave it with nothing to read.')}</p>}
      {fit === 'loading' && <Skeleton label={t('Checking the hardware')} count={2} height="20px" />}
      {fit && fit !== 'loading' && (
        <div className="fs-rs__fit-body">
          <p>
            <b>{t('Profile «{tier}»', { tier: fit.tier })}</b>
            {fit.gpuName || fit.vramGb ? ` · ${fit.gpuName}${fit.vramGb ? ` ${fit.vramGb} GB VRAM` : ''}${fit.ramGb ? ` · ${fit.ramGb} GB RAM` : ''}` : ''}
          </p>
          <p className="fs-muted">{fit.note}</p>
          {fit.changes.length > 0 && (
            <ul className="fs-rs__changes">
              {fit.changes.map((c) => (
                <li key={c.key}>
                  <code>{c.key}</code>: {String(c.from ?? '—')} → <b>{String(c.to)}</b>
                </li>
              ))}
            </ul>
          )}
          {fit.blockers.length > 0 && (
            <ul className="fs-rs__blockers">
              {fit.blockers.map((b) => (
                <li key={b.key}>
                  {b.text}
                  {b.fixLabel ? <i> — {b.fixLabel}</i> : null}
                </li>
              ))}
            </ul>
          )}
          <div className="fs-inline">
            {fit.alreadyApplied ? <span className="fs-muted">{t('Already applied.')}</span> : <Button variant="secondary" size="sm" label={t('Apply')} loading={busy} onClick={() => void apply(false)} />}
            {fit.blockers.some((b) => b.hasFix) && <Button variant="primary" size="sm" label={t('Apply and fix the search')} loading={busy} onClick={() => void apply(true)} />}
          </div>
        </div>
      )}
    </section>
  );
}

/* ── Screen ── */

export function ResearchScreen() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const [query, setQuery] = useState(() => params.get('q') ?? '');
  const [settings, setSettings] = useState<ResearchSettings>(() => ({ ...DEFAULT_SETTINGS, ...readJson<Partial<ResearchSettings>>(SETTINGS_KEY, {}) }));
  const [showSettings, setShowSettings] = useState(false);
  const [expandedPrompt, setExpandedPrompt] = useState(false);
  const [jobs, setJobs] = useState<Job[]>(() => readJson<Job[]>(QUEUE_KEY, []).filter((j) => j.status === 'queued'));
  const [dismissed, setDismissed] = useState<Set<string>>(() => new Set(readJson<string[]>(DISMISSED_KEY, [])));
  const [openReports, setOpenReports] = useState<ReadonlySet<string>>(() => new Set());
  const [podcastFor, setPodcastFor] = useState<string | null>(null);
  const [recent, setRecent] = useState<ResearchItem[] | null>(null);
  const [providers, setProviders] = useState<SearchProvider[]>([]);
  const [modelRoutes, setModelRoutes] = useState<ModelRoute[]>([]);
  const [modelsError, setModelsError] = useState(false);
  const endpoints = [...new Map(modelRoutes.map(route => [route.endpointId, { id: route.endpointId, name: route.endpointName }])).values()];
  const [formats, setFormats] = useState<string[]>(['md']);
  const [editing, setEditing] = useState<Job | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<Job | null>(null);
  const [notice, setNotice] = useState<{ text: string; tone: 'ok' | 'warn' } | null>(null);
  const [hint] = useState(() => t(HINTS[Math.floor(Math.random() * HINTS.length)]));
  const followers = useRef<Map<string, AbortController>>(new Map());
  const queryRef = useRef<HTMLTextAreaElement>(null);
  const noticeTimer = useRef<number | null>(null);

  const say = useCallback((text: string, tone: 'ok' | 'warn' = 'ok') => {
    setNotice({ text, tone });
    if (noticeTimer.current) window.clearTimeout(noticeTimer.current);
    noticeTimer.current = window.setTimeout(() => setNotice(null), tone === 'warn' ? 7000 : 4000);
  }, []);

  useEffect(() => writeJson(SETTINGS_KEY, settings), [settings]);
  useEffect(() => writeJson(QUEUE_KEY, jobs.filter((j) => j.status === 'queued')), [jobs]);
  useEffect(() => writeJson(DISMISSED_KEY, [...dismissed]), [dismissed]);

  useEffect(() => {
    if (params.get('q')) {
      const next = new URLSearchParams(params);
      next.delete('q');
      setParams(next, { replace: true });
      queryRef.current?.focus();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const patch = useCallback((id: string, p: Partial<Job>) => setJobs((cur) => cur.map((j) => (j.id === id ? { ...j, ...p } : j))), []);

  const follow = useCallback(
    (job: Job) => {
      if (!job.sessionId || followers.current.has(job.id)) return;
      const c = new AbortController();
      followers.current.set(job.id, c);
      let lastMessage = '';
      let resolvedModel = job.progress?.model;
      void followResearch(
        job.sessionId,
        (p) => {
          if (p.message) lastMessage = p.message;
          resolvedModel = p.model || resolvedModel;
          if (p.phase === 'warning' && p.message) {
            const warning = p.message;
            setJobs((cur) => cur.map((j) => (j.id === job.id && !(j.warnings ?? []).includes(warning) ? { ...j, warnings: [...(j.warnings ?? []), warning] } : j)));
          }
          patch(job.id, { progress: { ...p, model: resolvedModel } });
        },
        c.signal,
      ).then(async (status) => {
        // Only this follower's own entry: a retry may already have put the
        // new run's controller under the same job id.
        if (followers.current.get(job.id) === c) followers.current.delete(job.id);
        if (status === 'aborted') return;
        let outcome = status;
        if (outcome !== 'done' && outcome !== 'completed' && outcome !== 'warning' && outcome !== 'cancelled') {
          // The stream can close before the final event, and the in-memory
          // status disappears once the report is on disk: ask for the report.
          try {
            const saved = await researchResult(job.sessionId as string);
            if (saved.result) outcome = 'done';
          } catch {
            /* really failed */
          }
        }
        if (outcome === 'done' || outcome === 'completed' || outcome === 'warning') {
          try {
            const result = await researchResult(job.sessionId as string);
            patch(job.id, { status: 'done', finishedAt: Date.now(), result, sourceCount: result.sources.length });
            if (document.hidden && 'Notification' in window && Notification.permission === 'granted') new Notification(t('Research finished'), { body: job.query.slice(0, 120) });
          } catch (err) {
            patch(job.id, { status: 'error', finishedAt: Date.now(), error: (err as Error).message || t('The report could not be read.') });
          }
        } else if (outcome === 'cancelled') patch(job.id, { status: 'cancelled', finishedAt: Date.now() });
        else if (outcome === 'interrupted') {
          // A checkpoint survives the restart: offer Resume instead of
          // silently discarding it. /api/research/active is the source of
          // truth for that — ask it again rather than growing this stream's
          // own event shape.
          const checkpoint = await activeResearch()
            .then((active) => active.find((a) => a.id === job.sessionId)?.checkpoint)
            .catch(() => undefined);
          if (checkpoint) {
            patch(job.id, { status: 'interrupted', finishedAt: Date.now(), checkpoint,
              error: t('The server restarted while this research was running. Retry starts it again.') });
          } else {
            void dismissResearch(job.sessionId as string);
            patch(job.id, { status: 'error', finishedAt: Date.now(), error: t('The server restarted while this research was running. Retry starts it again.') });
          }
        } else patch(job.id, { status: 'error', finishedAt: Date.now(), error: lastMessage || t('The research failed.') });
        loadResearchLibrary({ limit: 8 }).then((r) => setRecent(r.items)).catch(() => undefined);
      });
    },
    [patch],
  );

  /* Adopt jobs still running on the server (a reload, another tab). */
  useEffect(() => {
    const c = new AbortController();
    activeResearch(c.signal)
      .then((active) => {
        setJobs((cur) => {
          const known = new Set(cur.map((j) => j.sessionId));
          const adopted: Job[] = active
            .filter((a) => !known.has(a.id))
            .map((a) => {
              const startedAt = a.startedAt ? a.startedAt * 1000 : Date.now();
              const base: Job = { id: uid(), sessionId: a.id, query: a.query, settings: { ...DEFAULT_SETTINGS, category: a.category }, status: 'running', progress: a.progress, startedAt, finishedAt: 0, result: null, error: '', sourceCount: 0 };
              if (a.status !== 'interrupted') return base;
              if (a.checkpoint) {
                // A checkpoint survives the restart: offer Resume instead of
                // discarding it. The marker stays until Resume, Retry from
                // scratch, or a manual dismiss deals with it.
                return { ...base, status: 'interrupted', finishedAt: Date.now(), checkpoint: a.checkpoint,
                  error: t('The server restarted while this research was running. Retry starts it again.') };
              }
              // A restart killed it with nothing confirmed yet: show the card
              // as failed, with Retry, and tell the server it has been seen
              // so it is not shown twice.
              void dismissResearch(a.id);
              return { ...base, status: 'error', finishedAt: Date.now(), error: t('The server restarted while this research was running. Retry starts it again.') };
            });
          return adopted.length ? [...adopted, ...cur] : cur;
        });
      })
      .catch(() => undefined);
    loadResearchLibrary({ limit: 8 }, c.signal).then((r) => setRecent(r.items)).catch(() => setRecent([]));
    searchProviders(c.signal).then(setProviders);
    listModels(c.signal).then(setModelRoutes).catch(() => { if (!c.signal.aborted) setModelsError(true); });
    exportFormats().then(setFormats);
    if ('Notification' in window && Notification.permission === 'default') void Notification.requestPermission();
    return () => c.abort();
  }, []);

  useEffect(() => {
    for (const j of jobs) if (j.status === 'running' && j.sessionId) follow(j);
  }, [jobs, follow]);

  useEffect(() => {
    const map = followers.current;
    return () => {
      for (const c of map.values()) c.abort();
    };
  }, []);

  const launch = async (job: Job) => {
    // A retry keeps the card but must not keep the old run: the follower
    // effect fires on `running && sessionId`, so a stale sessionId meant it
    // re-attached to the FINISHED stream, took its final status, and marked
    // the fresh run "failed" while the server was still working on it.
    followers.current.get(job.id)?.abort();
    followers.current.delete(job.id);
    patch(job.id, { status: 'running', sessionId: null, startedAt: Date.now(), finishedAt: 0, progress: null, error: '', result: null, sourceCount: 0, warnings: [] });
    try {
      const sessionId = await startResearch(job.query, job.settings);
      patch(job.id, { sessionId });
    } catch (err) {
      patch(job.id, { status: 'error', finishedAt: Date.now(), error: (err as Error).message || t('Could not start.') });
    }
  };

  /** Resume: a NEW run seeded with the checkpoint's rounds/sources/report
   *  parts. The server dismisses the old marker once the new one is
   *  running, so — unlike Retry from scratch — this card's job just takes
   *  over the new session id. */
  const resume = async (job: Job) => {
    if (!job.sessionId) return;
    followers.current.get(job.id)?.abort();
    followers.current.delete(job.id);
    patch(job.id, { status: 'running', sessionId: null, startedAt: Date.now(), finishedAt: 0, progress: null, error: '', result: null, sourceCount: 0, warnings: [], checkpoint: undefined });
    try {
      const out = await resumeResearch(job.sessionId);
      patch(job.id, { sessionId: out.sessionId });
    } catch (err) {
      patch(job.id, { status: 'error', finishedAt: Date.now(), error: (err as Error).message || t('Could not resume.') });
    }
  };

  const makeJob = (q: string): Job => ({ id: uid(), sessionId: null, query: q, settings: { ...settings }, status: 'queued', progress: null, startedAt: 0, finishedAt: 0, result: null, error: '', sourceCount: 0 });

  /** Create alternative: a fresh, editable job with the interrupted run's
   *  brief — queued, not started — leaving the interrupted card untouched
   *  so Resume is still there if the alternative isn't wanted after all. */
  const createAlternative = (job: Job) => {
    setJobs((cur) => [...cur, makeJob(job.query)]);
  };

  const addToQueue = () => {
    if (settings.dataScope === 'connected' && settings.sourceIds?.length === 0) return;
    const q = query.trim();
    if (!q) {
      queryRef.current?.focus();
      return;
    }
    setJobs((cur) => [...cur, makeJob(q)]);
    setQuery('');
  };

  const startNow = () => {
    if (settings.dataScope === 'connected' && settings.sourceIds?.length === 0) return;
    const q = query.trim();
    if (q) {
      const job = makeJob(q);
      setJobs((cur) => [job, ...cur]);
      setQuery('');
      void launch(job);
      return;
    }
    const queued = jobs.filter((j) => j.status === 'queued');
    if (queued.length === 1) void launch(queued[0]);
    else queryRef.current?.focus();
  };

  const startAll = async (sequential: boolean) => {
    const queued = jobs.filter((j) => j.status === 'queued');
    if (!sequential) {
      for (const j of queued) void launch(j);
      return;
    }
    for (const j of queued) {
      await launch(j);
      await new Promise<void>((resolve) => {
        const check = () => {
          const running = followers.current.has(j.id);
          if (!running) resolve();
          else window.setTimeout(check, 1500);
        };
        window.setTimeout(check, 1500);
      });
    }
  };

  const cancel = async (job: Job) => {
    if (job.sessionId) await cancelResearch(job.sessionId).catch(() => undefined);
    followers.current.get(job.id)?.abort();
    followers.current.delete(job.id);
    patch(job.id, { status: 'cancelled', finishedAt: Date.now() });
  };

  const remove = (job: Job) => {
    followers.current.get(job.id)?.abort();
    followers.current.delete(job.id);
    setJobs((cur) => cur.filter((j) => j.id !== job.id));
  };

  const discuss = async (sessionId: string) => {
    try {
      const out = await discussResearch(sessionId);
      navigate(`/studio?s=${encodeURIComponent(out.sessionId)}`);
    } catch (err) {
      say((err as Error).message || t('Could not open the chat.'), 'warn');
    }
  };

  const doDelete = async (job: Job) => {
    setConfirmDelete(null);
    if (job.sessionId) {
      try {
        await deleteResearch(job.sessionId);
      } catch (err) {
        say((err as Error).message, 'warn');
        return;
      }
    }
    remove(job);
    setRecent((cur) => (cur ? cur.filter((r) => r.id !== job.sessionId) : cur));
    say(t('Deleted.'));
  };

  const queued = jobs.filter((j) => j.status === 'queued');
  const running = jobs.filter((j) => j.status === 'running');
  // A run waiting on "no room in VRAM — unload which?" (OBJ-1). One dialog
  // at a time; `answered` hides it the instant the click lands, before the
  // stream catches up and moves the phase on.
  const [answered, setAnswered] = useState<string | null>(null);
  const blocked = running.map((j) => j.progress?.vram).find((v) => v && v.ticket !== answered) ?? null;
  const finished = jobs.filter((j) => j.status === 'done' || j.status === 'error' || j.status === 'cancelled' || j.status === 'interrupted');
  const sessionIds = useMemo(() => new Set(jobs.map((j) => j.sessionId).filter(Boolean)), [jobs]);
  const recentOthers = (recent ?? []).filter((r) => !sessionIds.has(r.id) && !dismissed.has(r.id));
  const endpoint = endpoints.find((e) => e.id === settings.endpointId);

  const submit = (e: React.KeyboardEvent) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      startNow();
    }
  };

  return (
    <div className="fs-screen fs-rs" data-testid="research">
      <header className="fs-screen__head">
        <div>
          <h1 className="fs-screen__title" title={t('Ask something worth several searches. Faustus plans, reads, reflects and writes a report with its sources.')}>{t('Deep Research')}</h1>
        </div>
        <div className="fs-inline">
          <Link className="fs-btn" data-variant="ghost" data-size="sm" to="/library?type=research">
            <Library size={16} aria-hidden="true" />
            <span>{t('All reports')}</span>
          </Link>
        </div>
      </header>

      <section className="fs-rs__ask" aria-label={t('New research')}>
        <label className="fs-rs__setting"><span>{t('Research in')}</span><select className="fs-field" value={settings.dataScope ?? 'web'} onChange={e => setSettings(s => ({ ...s, dataScope: e.target.value as 'web' | 'connected' }))} data-testid="research-data-scope">
          <option value="web">{t('Web')}</option><option value="connected">{t('My connected data')}</option>
        </select></label>
        {settings.dataScope !== 'connected' && <BrowsePage onAdd={url => {
          setQuery(q => q.includes(url) ? q : [q.trimEnd(), url].filter(Boolean).join('\n'));
          queryRef.current?.focus();
        }} />}
        <div className="fs-rs__prompt-heading">
          <label htmlFor="research-prompt">{t('Research instructions')}</label>
          <span className="fs-spacer" />
          {!expandedPrompt && <Vitals busy={running.length > 0} />}
          <Button variant="ghost" size="sm" icon={Maximize2} label={t('Expand editor')} onClick={() => setExpandedPrompt(true)} testId="research-expand" />
        </div>
        <textarea id="research-prompt" ref={queryRef} className="fs-rs__query" rows={query.length > 1000 ? 10 : 5} value={query} onChange={(e) => setQuery(e.target.value)} onKeyDown={submit} placeholder={hint} autoFocus data-testid="research-query" />
        {settings.dataScope === 'connected' && <ConnectedSources query={query} settings={settings} onChange={setSettings} />}
        <div className="fs-rs__ask-row">
          <button type="button" className="fs-rs__settings-toggle" aria-expanded={showSettings} onClick={() => setShowSettings((s) => !s)}>
            <ChevronDown size={12} aria-hidden="true" data-open={showSettings || undefined} />
            {t('Rounds {r} · {f} · {p} · {m} · {e}', {
              r: settings.maxRounds || t('auto'),
              f: t(CATEGORIES.find((c) => c.value === settings.category)?.label ?? 'Auto'),
              p: providers.find((p) => p.id === settings.searchProvider)?.label ?? t('default search'),
              m: settings.model || endpoint?.name || t('default model'),
              e: t(EFFORTS.find((o) => o.value === (settings.effort ?? ''))?.short ?? 'max reasoning'),
            })}
          </button>
          <span className="fs-spacer" />
          <Button variant="secondary" size="sm" icon={ListPlus} label={t('Queue')} onClick={addToQueue} testId="research-queue" />
          <Button variant="primary" size="sm" icon={Play} label={t('Start')} disabled={settings.dataScope === 'connected' && settings.sourceIds?.length === 0} onClick={startNow} testId="research-start" title="Ctrl+Enter" />
        </div>
        {showSettings && (
          <div className="fs-rs__settings">
            <label className="fs-rs__setting">
              <span>{t('Rounds')}</span>
              <select className="fs-field" value={settings.maxRounds} onChange={(e) => setSettings((s) => ({ ...s, maxRounds: Number(e.target.value) }))}>
                <option value={0}>{t('Auto')}</option>
                {Array.from({ length: 20 }, (_, i) => i + 1).map((n) => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
              </select>
              <small>{t('Search → read → reflect cycles. Auto lets the agent stop when it has enough (up to 20).')}</small>
            </label>
            <label className="fs-rs__setting">
              <span>{t('Reasoning')}</span>
              <select className="fs-field" value={settings.effort ?? ''} onChange={(e) => setSettings((s) => ({ ...s, effort: e.target.value }))} data-testid="research-effort">
                {EFFORTS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {t(o.label)}
                  </option>
                ))}
              </select>
              <small>{t('How hard the model thinks while it plans, weighs sources and writes. Auto uses the strongest setting each model has (Settings › Agent › Reasoning per mode); lower is faster.')}</small>
            </label>
            <label className="fs-rs__setting">
              <span>{t('Time for the rounds')}</span>
              <select className="fs-field" value={settings.maxMinutes ?? 0} onChange={(e) => setSettings((s) => ({ ...s, maxMinutes: Number(e.target.value) }))} data-testid="research-max-minutes">
                <option value={0}>{t('Sized for the model')}</option>
                {[5, 10, 15, 30, 45, 60, 90, 120].map((n) => (
                  <option key={n} value={n}>
                    {t('{n} min', { n })}
                  </option>
                ))}
              </select>
              <small>{t('How long the rounds may run before the report is written. A local 27B needs 4–5 minutes per round; sized for the model gives it up to 60 % of the run\'s wall clock.')}</small>
            </label>
            <label className="fs-rs__setting">
              <span>{t('Format')}</span>
              <select className="fs-field" value={settings.category} onChange={(e) => setSettings((s) => ({ ...s, category: e.target.value }))}>
                {CATEGORIES.map((c) => (
                  <option key={c.value} value={c.value}>
                    {t(c.label)}
                  </option>
                ))}
              </select>
              <small>{t('Auto lets the model pick the shape of the report.')}</small>
            </label>
            <label className="fs-rs__setting">
              <span>{t('Search')}</span>
              <select className="fs-field" value={settings.searchProvider} onChange={(e) => setSettings((s) => ({ ...s, searchProvider: e.target.value }))}>
                <option value="">{t('Default')}</option>
                {providers.map((p) => (
                  <option key={p.id} value={p.id} disabled={!p.available}>
                    {p.label}
                    {p.available ? '' : ` · ${t('not set up')}`}
                  </option>
                ))}
              </select>
            </label>
            <label className="fs-rs__setting">
              <span>{t('Endpoint')}</span>
              <select className="fs-field" value={settings.endpointId} onChange={(e) => setSettings((s) => ({ ...s, endpointId: e.target.value, model: '' }))}>
                <option value="">{t('Default')}</option>
                {endpoints.map((e) => (
                  <option key={e.id} value={e.id}>
                    {e.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="fs-rs__setting">
              <span>{t('Model')}</span>
              <select className="fs-field" value={settings.model ? `${settings.endpointId}::${settings.model}` : ''} onChange={(e) => {
                const route = modelRoutes.find(r => r.id === e.target.value);
                setSettings(s => ({ ...s, model: route?.model ?? '', endpointId: route?.endpointId ?? s.endpointId }));
              }}>
                <option value="">{t('Default')}</option>
                {modelRoutes.filter(r => !settings.endpointId || r.endpointId === settings.endpointId).map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.model} · {r.endpointName}
                  </option>
                ))}
              </select>
              {modelsError && <span role="alert">{t('Models could not be loaded. Reload this page to retry.')}</span>}
            </label>
          </div>
        )}
      </section>

      {queued.length > 0 && (
        <section className="fs-rs__group" aria-label={t('Queued')}>
          <header className="fs-rs__group-head">
            <h2>{tn(queued.length, '{n} queued', '{n} queued')}</h2>
            <span className="fs-spacer" />
            {queued.length > 1 && (
              <Menu
                trigger={<Button variant="secondary" size="sm" icon={Play} label={t('Start all')} testId="research-start-all" />}
                align="end"
                items={[
                  { label: t('All at once'), onSelect: () => void startAll(false) },
                  { label: t('One after another'), onSelect: () => void startAll(true) },
                ]}
              />
            )}
          </header>
          <ul className="fs-rs__list">
            {queued.map((job) => (
              <li key={job.id} className="fs-rs__job" data-status="queued" data-testid="research-queued">
                <div className="fs-rs__job-head">
                  <div className="fs-rs__job-text">
                    <h3 className="fs-rs__query">{job.query}</h3>
                    <p className="fs-rs__meta">
                      {t('Rounds {r} · {f}', { r: job.settings.maxRounds || t('auto'), f: t(CATEGORIES.find((c) => c.value === job.settings.category)?.label ?? 'Auto') })}
                    </p>
                  </div>
                  <Button variant="primary" size="sm" icon={Play} label={t('Start')} onClick={() => void launch(job)} />
                  <IconButton icon={Pencil} label={t('Edit the question')} size="sm" onClick={() => setEditing(job)} />
                  <IconButton icon={X} label={t('Remove')} size="sm" onClick={() => remove(job)} />
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      {running.length > 0 && (
        <section className="fs-rs__group" aria-label={t('Running')}>
          <header className="fs-rs__group-head">
            <h2>{tn(running.length, '{n} running', '{n} running')}</h2>
          </header>
          <ul className="fs-rs__list">
            {running.map((job) => (
              <li key={job.id} className="fs-rs__job" data-status="running" aria-live="polite" data-testid="research-running">
                <div className="fs-rs__job-head">
                  <div className="fs-rs__job-text">
                    <h3 className="fs-rs__query">{job.query}</h3>
                    <p className="fs-rs__meta fs-rs__meta--live">
                      <Telescope size={12} aria-hidden="true" />
                      {phaseLabel(job.progress, job.settings.maxRounds)} · <Clock from={job.startedAt} />
                    </p>
                    <p className="fs-rs__meta">{t('Model')}: {job.progress?.model || job.settings.model || t('Resolving model…')}</p>
                    <JobWarnings warnings={job.warnings} />
                  </div>
                  <Button variant="ghost" size="sm" icon={X} label={t('Cancel')} onClick={() => void cancel(job)} />
                </div>
                <Orbit progress={job.progress} maxRounds={job.settings.maxRounds} />
                <CoverageMap coverage={job.progress?.coverage ?? []} />
                <ConnectedTimeline progress={job.progress} />
              </li>
            ))}
          </ul>
        </section>
      )}

      {(finished.length > 0 || recentOthers.length > 0 || recent === null) && (
        <section className="fs-rs__group" aria-label={t('Finished')}>
          <header className="fs-rs__group-head">
            <h2>{t('Finished')}</h2>
          </header>
          <ul className="fs-rs__list">
            {finished.map((job) =>
              job.status === 'done' ? (
                <li key={job.id}>
                  <ResultCard job={job} formats={formats} onDiscuss={() => void discuss(job.sessionId as string)} onDelete={() => setConfirmDelete(job)} onDismiss={() => remove(job)} say={say} />
                </li>
              ) : job.status === 'interrupted' ? (
                <li key={job.id} className="fs-rs__job" data-status="interrupted" data-testid="research-interrupted">
                  <div className="fs-rs__job-head">
                    <div className="fs-rs__job-text">
                      <h3 className="fs-rs__query">{job.query}</h3>
                      <p className="fs-rs__meta">{job.error || t('The research failed.')}</p>
                      {job.checkpoint && <p className="fs-rs__meta" data-testid="research-checkpoint-summary">{checkpointLine(job.checkpoint)}</p>}
                      <JobWarnings warnings={job.warnings} />
                    </div>
                  </div>
                  <div className="fs-rs__job-head">
                    <span className="fs-spacer" />
                    {job.checkpoint && <Button variant="primary" size="sm" icon={RefreshCw} label={t('Resume')} onClick={() => void resume(job)} testId="research-resume" />}
                    {/* Retry from scratch and Dismiss both give the checkpoint up:
                        tell the server, or the interrupted marker (and the
                        Resume it offers) comes back on the next reload. */}
                    <Button variant="secondary" size="sm" icon={RefreshCw} label={t('Retry from scratch')} onClick={() => { if (job.checkpoint && job.sessionId) void dismissResearch(job.sessionId); void launch({ ...job, sessionId: null }); }} />
                    <Button variant="ghost" size="sm" icon={ListPlus} label={t('Create alternative')} onClick={() => createAlternative(job)} title={t('A new, editable job with the same brief — this card is left as is')} />
                    <IconButton icon={Pencil} label={t('Edit and retry')} size="sm" onClick={() => setEditing(job)} />
                    <IconButton icon={X} label={t('Dismiss')} size="sm" onClick={() => { if (job.checkpoint && job.sessionId) void dismissResearch(job.sessionId); remove(job); }} />
                  </div>
                </li>
              ) : (
                <li key={job.id} className="fs-rs__job" data-status={job.status} data-testid={`research-${job.status}`}>
                  <div className="fs-rs__job-head">
                    <div className="fs-rs__job-text">
                      <h3 className="fs-rs__query">{job.query}</h3>
                      <p className="fs-rs__meta">{job.status === 'cancelled' ? t('Cancelled.') : job.error || t('The research failed.')}</p>
                      <JobWarnings warnings={job.warnings} />
                    </div>
                    <Button variant="secondary" size="sm" icon={RefreshCw} label={t('Retry')} onClick={() => void launch({ ...job, sessionId: null })} />
                    <IconButton icon={Pencil} label={t('Edit and retry')} size="sm" onClick={() => setEditing(job)} />
                    <IconButton icon={X} label={t('Dismiss')} size="sm" onClick={() => remove(job)} />
                  </div>
                </li>
              ),
            )}
            {recent === null && finished.length === 0 && <Skeleton label={t('Loading recent reports')} count={3} height="64px" />}
            {recentOthers.map((r) => (
              <li key={r.id} className="fs-rs__job" data-status="done" data-testid="research-recent">
                <div className="fs-rs__job-head">
                  {r.thumbnail && <img className="fs-rs__thumb" src={r.thumbnail} alt="" loading="lazy" />}
                  <div className="fs-rs__job-text">
                    <h3 className="fs-rs__query">
                      <button type="button" aria-expanded={openReports.has(r.id)} title={openReports.has(r.id) ? t('Hide the report') : t('Show the report')} data-testid="research-recent-toggle"
                        onClick={() => setOpenReports((cur) => { const next = new Set(cur); if (!next.delete(r.id)) next.add(r.id); return next; })}>
                        <ChevronDown size={14} aria-hidden="true" /> {r.query}
                      </button>
                    </h3>
                    <p className="fs-rs__meta">
                      {r.completedAt ? relativeTime(r.completedAt) : ''}
                      {r.duration ? ` · ${r.duration}` : ''} · {tn(r.sourceCount, '{n} source', '{n} sources')}
                      {r.category ? ` · ${categoryLabel(r.category)}` : ''}
                    </p>
                  </div>
                  <a className="fs-btn" data-variant="secondary" data-size="sm" href={reportUrl(r.id)} target="_blank" rel="noopener">
                    <ExternalLink size={16} aria-hidden="true" />
                    <span>{t('Visual report')}</span>
                  </a>
                  <Button variant="ghost" size="sm" icon={MessageSquare} label={t('Discuss')} onClick={() => void discuss(r.id)} />
                  <Button variant="ghost" size="sm" icon={Headphones} label={t('Podcast')} onClick={() => setPodcastFor((cur) => (cur === r.id ? null : r.id))} title={t('Make or play the podcast of this report')} />
                  <IconButton icon={X} label={t('Clear from the list')} size="sm" onClick={() => setDismissed((d) => new Set(d).add(r.id))} />
                </div>
                <RecentReport id={r.id} open={openReports.has(r.id)} />
                {podcastFor === r.id && <PodcastPanel researchId={r.id} autostart say={say} />}
              </li>
            ))}
          </ul>
        </section>
      )}

      {jobs.length === 0 && recent && recentOthers.length === 0 && (
        <EmptyState icon={Telescope} title={t('Nothing researched yet')} body={t('Write a question above and press Start. Reports land in the Library too.')} />
      )}

      <FitCard say={say} />

      <VramAdmissionDialog blocked={blocked} onDone={() => setAnswered(blocked?.ticket ?? null)} say={say} />

      <Dialog open={expandedPrompt} onOpenChange={setExpandedPrompt}
        title={t('Research instructions')} className="fs-rs__prompt-dialog" testId="research-expanded-editor"
        description={t('Edit the full prompt. Closing this editor keeps your changes without starting research.')}
        footer={<>
          {expandedPrompt && <Vitals busy={running.length > 0} />}
          <span className="fs-spacer" />
          <Button variant="primary" label={t('Done')} onClick={() => setExpandedPrompt(false)} />
        </>}>
        <textarea className="fs-rs__query fs-rs__expanded-query" aria-label={t('Research instructions')}
          value={query} onChange={e => setQuery(e.target.value)} placeholder={hint} autoFocus />
      </Dialog>

      {editing && (
        <Dialog
          open
          onOpenChange={(o) => !o && setEditing(null)}
          title={t('Edit the question')}
          testId="research-edit"
          className="fs-rs__prompt-dialog"
          footer={
            <>
              <Button variant="ghost" size="sm" label={t('Cancel')} onClick={() => setEditing(null)} />
              <Button
                variant="primary"
                size="sm"
                label={editing.status === 'queued' ? t('Save') : t('Retry')}
                onClick={() => {
                  const q = editing.query.trim();
                  if (!q) return;
                  if (editing.status === 'queued') patch(editing.id, { query: q });
                  else void launch({ ...editing, query: q, sessionId: null });
                  setEditing(null);
                }}
              />
            </>
          }
        >
          <textarea className="fs-rs__query fs-rs__expanded-query" aria-label={t('Research instructions')} value={editing.query} onChange={(e) => setEditing({ ...editing, query: e.target.value })} autoFocus />
        </Dialog>
      )}

      {confirmDelete && (
        <Dialog
          open
          onOpenChange={(o) => !o && setConfirmDelete(null)}
          title={t('Delete this report?')}
          description={t('The report and its sources are removed from the library. This cannot be undone.')}
          testId="research-delete"
          footer={
            <>
              <Button variant="ghost" size="sm" label={t('Keep it')} onClick={() => setConfirmDelete(null)} />
              <Button variant="danger-solid" size="sm" label={t('Delete')} onClick={() => void doDelete(confirmDelete)} />
            </>
          }
        />
      )}

      {notice && (
        <Toast>
          {notice.tone === 'warn' ? <X size={12} aria-hidden="true" /> : <Check size={12} aria-hidden="true" />} {notice.text}
        </Toast>
      )}
    </div>
  );
}
