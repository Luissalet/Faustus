import { AlertTriangle, ArrowDown, BookmarkPlus, Check, ChevronLeft, ChevronRight, Copy, Expand, FileText, FoldVertical, GitBranch, GitBranchPlus, GitCommit, GitFork, Pause, Pencil, Quote, RefreshCw, Square, Telescope, Theater, Trash2, UploadCloud, Volume2, VolumeX, X } from 'lucide-react';
import { useVirtualizer } from '@tanstack/react-virtual';
import { Link } from 'react-router';
import { Fragment, Suspense, memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject, type SyntheticEvent } from 'react';
import { lazyChunk } from '../../shell/lazyChunk';
import { createPortal } from 'react-dom';
import { Button, describeError, ExecutionTimeline, errorInWords, friendlyError, IconButton, TurnCostBreakdown } from '../../components';
import { TurnActivity } from './TurnActivity';
import { TurnLoop } from '../../components/agentloop/TurnLoop';
import { DebatePanel } from '../group/DebatePanel';
import { ToolsOfferedLine } from './ToolsOfferedLine';
import { AgentMessageTurn } from './AgentMessageTurn';
import { fetchCompactionEvent, measureCompaction, pinCompactionFragment, fetchLlmTraces, forkLlmTrace, faviconStripEntries, type AdvisorAdvice, type AskUser, type CompactionEvent, type CompactionRetention, type ContextLedger, type ContextReceipt, type DelegationTask, type LlmTraceRow, type NetworkSummary, type WebSource } from '../../adapters/chat';
import { createRecipeFromRun } from '../../adapters/strategy';
import type { AnswerVersion } from '../../adapters/sessions';
import type { EvidenceRef } from '../../adapters/evidence';
import { attachmentUrl, isImage } from '../../adapters/composer';
import { Rich } from '../rich';
import { ResponseSources } from '../../components/ResponseSources';
import { WalkthroughButton } from '../../components/WalkthroughButton';
import { Foldable } from './FoldView';
import { issueIdRegex } from '../../adapters/board';
import { IssueChip, renderIssueSegments } from '../board/IssueChips';
import { splitMentions } from '../../lib/mentions';
import { LARGE_MESSAGE_THRESHOLD, completeMessageEdit, findInMessage, messageContext, messageSections, sectionAt, startMessageEdit, textareaChange, textareaOffset, updateMessageEdit } from '../../lib/large-message';
import { hueIndex, initials } from '../../lib/mail';
import { writeClipboardText } from '../../lib/clipboard-write';
import { safeExternal } from '../../lib/markdown';
import { stripExecutedFences, toolFenceRegex } from '../../lib/fences';
import { frameBatcher } from '../../lib/frame-batch';
import { foldedTitle, formatMetrics, liveTps, SCROLL_TO_TURN_EVENT, type CoverageItem, type LiveRate, type PlanStepView, type Step, type Thought, type Turn, type TurnStrategy } from './model';
import { locale, t, tn, useLang } from '../../i18n';
import { commandGuardCardText } from '../../lib/command-guard-i18n';
import { getDisplay } from '../../shell/display';
import { nextStreamAnnouncement } from '../../adapters/streamAnnounce';
import { listModes, modeLabel, violationsLabel, type BehaviorMode } from '../../adapters/behaviorModes';
import { appTone, describeStep, foldedLine, stepTime } from './steps';

/**
 * A11Y-02 — a `polite` live region fed grouped chunks
 * (`adapters/streamAnnounce.ts::nextStreamAnnouncement`), never the whole
 * growing message: an assistive tech re-reading the full text on every
 * delta is exactly the "hundreds of announcements" this requirement rules
 * out. On the turn's last delta (`active` going false) whatever tail never
 * made it past the interval gate is flushed once, so the ending of a short
 * answer is never silently skipped.
 */
function useGroupedStreamAnnouncement(text: string, active: boolean): string {
  const [announcement, setAnnouncement] = useState('');
  const progress = useRef({ length: 0, at: 0 });
  const wasActive = useRef(active);
  useEffect(() => {
    if (active) {
      const next = nextStreamAnnouncement(progress.current.length, text, progress.current.at, Date.now());
      if (next) {
        progress.current = { length: next.length, at: next.at };
        setAnnouncement(next.chunk);
      }
    } else if (wasActive.current && text.length > progress.current.length) {
      setAnnouncement(text.slice(progress.current.length));
      progress.current = { length: 0, at: 0 };
    } else if (wasActive.current) {
      progress.current = { length: 0, at: 0 };
    }
    wasActive.current = active;
  }, [text, active]);
  return announcement;
}

/**
 * PERF-01/UX-05: paint a fast-changing value at most once per animation
 * frame instead of once per state update — see `lib/frame-batch.ts`'s doc
 * comment for why. `active` opts a value in only while it is worth
 * batching (a turn still streaming); once it settles, the exact final
 * value is delivered immediately, with nothing left pending in the batcher.
 */
function useFrameBatched<T>(value: T, active: boolean): T {
  const [shown, setShown] = useState(value);
  const batcherRef = useRef<ReturnType<typeof frameBatcher<T>> | null>(null);
  if (!batcherRef.current) batcherRef.current = frameBatcher<T>((v) => setShown(v));
  useEffect(() => () => batcherRef.current?.cancel(), []);
  useEffect(() => {
    if (!active) {
      batcherRef.current?.cancel();
      setShown(value);
      return;
    }
    batcherRef.current?.push(value);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value, active]);
  return active ? shown : value;
}

/** Loaded on the first click: the speech adapter is not part of the eager bundle. */
const readSpeech = (text: string, options: import('../../adapters/speech').ReadSpeechOptions) =>
  import('../../adapters/speech').then((m) => m.readSpeech(text, options));

/* The harness card carries diff, revert and commit: a chunk that arrives
   with the first agent turn that has something to show, not on page load.
   Same for the sub-agent board: most turns never delegate. */
const Harness = lazyChunk(() => import('./Harness'));
const SubagentBoard = lazyChunk(() => import('./SubagentBoard'));

import { approvalChoices, type Decision } from './approval-scopes';
import MiniAppCards from '../miniapps/MiniAppCard';

export type { Decision };

/** Everything the transcript asks of its owner. Give it steady (lib/steady.ts): the rows are memoized over it. */
export type TranscriptHandlers = Pick<TranscriptProps, 'onApproval' | 'onAnswer' | 'onEdit' | 'onRegenerate' | 'onDelete' | 'onNotice' | 'onUseVersion' | 'onOpenFile' | 'onOpenDoc'
  | 'onOpenEvidence' | 'onRerun' | 'onFork' | 'onQuote' | 'onExplore' | 'onCondense' | 'onExpandCondensed' | 'onOpenSourceControl' | 'onOpenBoardIssue' | 'onResume'>;

export interface TranscriptProps {
  turns: Turn[];
  busy: boolean;
  /** CTX-02: which session's compaction log/pins the Ledger's "Qué se
   *  compactó" reads and writes — `null` before a session exists yet
   *  (nothing to fetch, the affordance simply does not render). */
  sessionId: string | null;
  onApproval: (turn: Turn, decision: Decision) => void;
  /** CALL-07/TASK-04: `optionIds` are the stable `AskOption.id`s the user
   *  picked (Studio.tsx pairs these with `turn.ask?.questionId` to answer a
   *  specific question); absent for a free-text answer. */
  onAnswer: (turn: Turn, text: string, optionIds?: string[]) => void;
  /** Save the user's edit; with `regenerate` the reply is redone from it. */
  onEdit: (turn: Turn, text: string, regenerate: boolean) => void;
  onRegenerate: (turn: Turn) => void;
  /** Go on with a turn the person paused or stopped. */
  onResume?: () => void;
  onDelete: (turn: Turn) => void;
  onNotice: (text: string, tone?: 'info' | 'warning' | 'danger') => void;
  /** Earlier answers to each question still in the chat, keyed by the
   *  question's `historyIndex` (`GET /api/session/{id}/alternatives`). */
  answerVersions?: Record<string, AnswerVersion[]>;
  /** Make an earlier answer the current one (the chat's tail from there). */
  onUseVersion?: (versionId: string) => void;
  /** Side panel hooks: a workspace file, a living document, a worker to re-run. */
  onOpenFile?: (path: string, folder?: string) => void;
  onOpenDoc?: (docId: string, title?: string) => void;
  /** Lote 50 (BENCH-03 wiring): open the evidence inspector for one
   *  `EvidenceRef` a tool call attached to its result (`step.evidenceRefs`). */
  onOpenEvidence?: (ref: EvidenceRef) => void;
  onRerun?: (task: DelegationTask) => void;
  /** A new conversation with everything up to and including this reply. */
  onFork?: (turn: Turn) => void;
  /** Selected text from a reply, quoted into the composer. */
  onQuote?: (text: string) => void;
  /** B2 (CONTRATO_EXCURSOS.md): branch a new excurso from this point — a
   *  quoted passage (the floating selection button, alongside "Citar") or
   *  the whole turn (the turn's own "Explorar desde aquí", no `passage`).
   *  `historyIndex` is the SAME 0-based position `forkFrom` (Studio.tsx)
   *  already reads off `turn.historyIndex ?? index` — the excurso's anchor
   *  is "everything up to and including this reply", exactly what a fork
   *  from here would have kept. */
  onExplore?: (input: { historyIndex: number; passage?: string }) => void;
  /** F3 (CONTRATO_CABLES2): "Condense up to here" on an assistant turn —
   *  opens `CondenseDialog.tsx` seeded with `historyIndex` as the range's
   *  end (Studio.tsx picks the start). */
  onCondense?: (input: { historyIndex: number }) => void;
  /** F3: "Expand" on a condensed summary row — `historyIndex` is that row's
   *  own position (`turn.historyIndex`), the `summary_index` `POST
   *  .../condense/{index}/expand` expects. */
  onExpandCondensed?: (historyIndex: number) => void;
  /** Summaries of earlier messages that are open: their messages follow them in `turns`. */
  openFolds?: ReadonlySet<string>;
  onToggleFold?: (id: string) => void;
  /** Lote 86: a `git_policy` chip opens the Source control panel. */
  onOpenSourceControl?: () => void;
  /** Lote 93: the project's board key ("FAU") — `FAU-12`-shaped ids in the
   *  transcript (user text and assistant replies) become clickable chips.
   *  Absent/empty is a no-op: nothing is scanned, zero risk to existing
   *  renders until a caller actually has a key to give. */
  boardKey?: string;
  /** The project these ids belong to — the fallback navigation target
   *  (`/projects/{id}?tab=board&issue=…`) when `onOpenBoardIssue` is not
   *  given (e.g. the assistant's markdown body, which always navigates
   *  rather than opening inline — see `AssistantTurn`'s doc comment). */
  projectId?: string;
  /** Opens the issue inline (the chat's own Board tab) instead of
   *  navigating away. Used for the user's own text; the assistant's body
   *  goes through `<Rich>` (a fichero ajeno to this lote) and always falls
   *  back to a plain navigable link instead. */
  onOpenBoardIssue?: (id: string) => void;
}

/** Keep manual speech interruptible while the first audio is being prepared. */
function SpeakButton({ text, sessionId }: { text: string; sessionId: string | null }) {
  const pending = useRef<AbortController | null>(null);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState(false);
  const [notice, setNotice] = useState('');
  useEffect(() => () => pending.current?.abort(), []);
  return (
    <>
      <IconButton
        icon={reading ? VolumeX : Volume2}
        label={reading ? t('Stop reading') : error ? t('No voice available') : t('Read aloud')}
        size="sm"
        onClick={() => {
          if (pending.current) {
            pending.current.abort();
            pending.current = null;
            setReading(false);
            return;
          }
          const controller = new AbortController();
          pending.current = controller;
          setNotice('');
          setError(false);
          setReading(true);
          void readSpeech(text, {
            sessionId, signal: controller.signal,
            onUnavailable: (message) => { if (!controller.signal.aborted) setNotice(message); },
          }).catch(() => {
            if (!controller.signal.aborted) setError(true);
          }).finally(() => {
            if (pending.current !== controller) return;
            pending.current = null;
            setReading(false);
          });
        }}
        testId="turn-speak"
      />
      {notice && <small role="status">{notice}</small>}
    </>
  );
}

/** Selecting text inside a reply offers to quote it into the composer, or
 *  (B2, CONTRATO_EXCURSOS.md) to branch a side thread from it. `turnId` is
 *  the selected assistant turn's `data-nav-id` (set on `AssistantTurn`'s
 *  root `<article>`), captured here so the caller can resolve it back to a
 *  `Turn`/`historyIndex` without this hook knowing anything about `Turn`
 *  itself. */
function useQuoteSelection(onQuote?: (text: string) => void, exploreEnabled?: boolean) {
  const [pos, setPos] = useState<{ x: number; y: number; text: string; turnId: string | null } | null>(null);
  const holder = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!onQuote && !exploreEnabled) return;
    const onUp = () => {
      window.setTimeout(() => {
        const sel = window.getSelection();
        const text = sel?.toString().trim() ?? '';
        if (!text || !sel || sel.rangeCount === 0 || !holder.current) {
          setPos(null);
          return;
        }
        const range = sel.getRangeAt(0);
        const node = range.commonAncestorContainer;
        const el = node.nodeType === 1 ? (node as Element) : node.parentElement;
        const turnEl = el?.closest('.fs-turn--assistant');
        if (!el || !holder.current.contains(el) || !turnEl) {
          setPos(null);
          return;
        }
        const rect = range.getBoundingClientRect();
        const host = holder.current.getBoundingClientRect();
        setPos({ x: rect.left - host.left + rect.width / 2, y: rect.top - host.top, text, turnId: turnEl.getAttribute('data-nav-id') });
      }, 0);
    };
    const onDown = (e: MouseEvent) => {
      if (!(e.target as Element).closest?.('.fs-studio__quote')) setPos(null);
    };
    document.addEventListener('mouseup', onUp);
    document.addEventListener('mousedown', onDown);
    return () => {
      document.removeEventListener('mouseup', onUp);
      document.removeEventListener('mousedown', onDown);
    };
  }, [onQuote, exploreEnabled]);
  return { holder, pos, clear: () => setPos(null) };
}

const FILE_TOOLS = /^(read_file|write_file|edit_file|apply_patch|create_file|multi_edit|replace_across_files)$/;

/**
 * EXEC-02: a command preview must not hand a secret to whoever is looking
 * over the approver's shoulder — or sit in a screenshot — just because the
 * model happened to interpolate one into an argument. Value-shaped, not
 * key-shaped: `sk_…`/`pk_…`/`AKIA…` tokens are masked wherever they occur,
 * and `token=`/`password=`/… are masked by what follows the `=`/`:`, never
 * the key name itself, so the command still reads as what it does.
 * Client-side only, and only for what is SHOWN: the real argv still runs
 * unmodified (`src/agent_tools/subprocess_tools.py`'s `create_subprocess_exec`,
 * never shell=True) — this never touches execution, only the preview.
 */
const SECRET_PATTERNS: [RegExp, string][] = [
  [/\b((?:sk|pk|rk)[-_][A-Za-z0-9_-]{10,})\b/gi, '****'],
  [/\b(AKIA[0-9A-Z]{16})\b/g, '****'],
  [/\b(Bearer\s+)[A-Za-z0-9._-]{10,}/gi, '$1****'],
  [/\b((?:api[_-]?key|token|secret|password|passwd|pwd)\s*[:=]\s*)(['"]?)([^\s'"]{3,})(\2)/gi, '$1$2****$4'],
];

export function maskSecrets(command: string): string {
  return SECRET_PATTERNS.reduce((out, [re, replacement]) => out.replace(re, replacement), command);
}

/**
 * Lote 93: the assistant's reply goes through `<Rich>` (markdown → React, a
 * fichero ajeno to this lote — no hook there to turn a matched run into a
 * clickable button), so a `FAU-12` id becomes a real markdown link instead,
 * pointing at the board tab on this project — `<Rich>`'s own `RichLink`
 * then renders it exactly like any other link in a reply. A no-op unless
 * BOTH `boardKey` and `projectId` are known (no id is ever falsely turned
 * into a broken link with nowhere to point). Known limitation: a plain
 * string replace does not know about code fences/inline code, so an id
 * quoted verbatim in code would also linkify — cosmetic, not functional.
 */
export function linkifyBoardIds(text: string, boardKey: string | undefined, projectId: string | undefined): string {
  if (!boardKey || !projectId) return text;
  return text.replace(issueIdRegex(boardKey), (m) => `[${m}](/projects/${encodeURIComponent(projectId)}?tab=board&issue=${encodeURIComponent(m)})`);
}

/** What a cited tool result says, in one line: `input = decimal` for a
 *  calculation, else the start of the output. */
function citedResultLine(step: Step): string {
  const raw = String(step.output || '').trim();
  try {
    const data = JSON.parse(raw) as Record<string, unknown>;
    const input = typeof data.input === 'string' ? data.input : '';
    const value = data.decimal ?? data.result ?? data.value ?? data.answer;
    if (input && value !== undefined && value !== null) return `${input} = ${String(value)}`;
    if (typeof data.summary === 'string' && data.summary.trim()) return data.summary.trim();
  } catch { /* not JSON: the text itself */ }
  const flat = raw.replace(/\s+/g, ' ');
  return flat.length > 160 ? `${flat.slice(0, 157)}…` : flat;
}

/**
 * An app tool hands out result ids for the model to cite (`[L-000011]` for a
 * calculation, `[N-000123]` for an analysis step; the harness checks they
 * exist, src/agent_harness.py `cite_ids`). Shown raw they read as noise, so a
 * cited id that a step of this turn returned becomes a footnote whose note
 * says what that result was. An id no step returned stays as written.
 */
export function citeToolResults(text: string, steps: Step[]): string {
  if (!text || !steps.length || !/\[[A-Z]{1,3}-\d{6}\]/.test(text)) return text;
  const notes: string[] = [];
  const seen = new Set<string>();
  const out = text.replace(/\[([A-Z]{1,3}-\d{6})\](?!\()/g, (whole, id: string) => {
    const step = steps.find((s) => String(s.output || '').includes(id));
    if (!step) return whole;
    if (!seen.has(id)) {
      seen.add(id);
      const line = citedResultLine(step).replace(/\n/g, ' ');
      // The tool's own short name: the step label repeats the arguments the
      // note already shows ("mcp 26a426d3 calc · {\"expression\": …}").
      const name = String(step.tool || step.label || '').split('__').pop() || '';
      notes.push(`[^${id}]: ${line}${line && name ? ' · ' : ''}${name} (${id})`);
    }
    return `[^${id}]`;
  });
  return notes.length ? `${out}\n\n${notes.join('\n')}` : out;
}

/** #255: the one line a `run_code` card shows about its network, and the
 *  hover text that says how strongly that was enforced. */
function networkLabel(net: NetworkSummary): string {
  const scope = net.hosts.length
    ? t('network: only {hosts}', { hosts: net.hosts.join(', ') })
    : t('network: none');
  return `${scope} · ${net.hardBoundary ? t('hard boundary') : t('best effort, not a boundary')}`;
}

function networkTitle(net: NetworkSummary): string {
  const counts = t('requests: {allowed} allowed, {denied} refused', { allowed: net.allowed, denied: net.denied });
  const refused = net.deniedTargets.length ? ` · ${t('refused')}: ${net.deniedTargets.join(', ')}` : '';
  return `${net.enforcement} · ${counts}${refused}`;
}

/** EXEC-01: a short label for `Step.executionTarget.kind` — the words a
 *  person reads next to the command, not the wire's own vocabulary. */
function executionTargetLabel(kind: string): string {
  switch (kind) {
    case 'windows':
      return t('Windows');
    case 'wsl':
      return t('WSL');
    case 'posix':
      return t('Linux/macOS');
    case 'container':
      return t('sandboxed container');
    case 'remote':
      return t('a remote worker');
    default:
      return kind;
  }
}

/** The unified diff of a file write, coloured line by line.
 *
 * A11Y-01/QA-44: `.fs-diff` scrolls its own box (`overflow: auto;
 * max-block-size: 320px` in studio.css) once a diff runs long, so without a
 * `tabIndex` it is a control a keyboard-only reader cannot reach at all —
 * the mouse-only trap this lote's Playwright walkthrough checks for. Same
 * fix as `rich.tsx`'s `.fs-rich__tablewrap` (a fichero ajeno already doing
 * this correctly): `role="region"` + `tabIndex={0}` so Tab lands on it and
 * the arrow/Page keys scroll it, with a live label instead of a mystery box. */
export function DiffLines({ text }: { text: string }) {
  return (
    <pre
      className="fs-diff"
      role="region"
      tabIndex={0}
      aria-label={t('Diff')}
      data-testid="step-diff"
      // A11Y-01/QA-44: the `<details>` this sits in already nudges itself
      // into view on open, but Tab moving focus one step further, onto
      // this box specifically, can re-scroll past that — found live at
      // 200% zoom, ~20px of the box left below the fold either way. This
      // is the tab stop that actually matters, so it gets the final say.
      onFocus={(e) => e.currentTarget.scrollIntoView({ block: 'nearest' })}
    >
      {text.split('\n').map((line, i) => {
        let cls = 'fs-diff-ctx';
        let body = line;
        if (line.startsWith('+++') || line.startsWith('---')) cls = 'fs-diff-meta';
        else if (line.startsWith('@@')) cls = 'fs-diff-hunk';
        else if (line.startsWith('+')) {
          cls = 'fs-diff-add';
          body = line.slice(1);
        } else if (line.startsWith('-')) {
          cls = 'fs-diff-del';
          body = line.slice(1);
        } else if (line.startsWith(' ')) body = line.slice(1);
        return (
          <span key={i} className={cls}>
            {body || ' '}
          </span>
        );
      })}
    </pre>
  );
}

/** A value from a repair's `from`/`to` (or an error `detail`), rendered as
 *  the model sent it — `""` for an empty string reads as nothing happened,
 *  so an explicit empty case is spelled out. */
function argValue(v: unknown): string {
  if (v === undefined) return t('(missing)');
  if (v === '') return t('(empty)');
  if (typeof v === 'string') return v;
  try {
    return JSON.stringify(v);
  } catch {
    return String(v);
  }
}

/**
 * CALL-03: what the argument check found for this call, next to the field
 * it touched — a repair shows original → corrección, and an error the
 * repair could not resolve shows on its own. `field`s covered by a repair
 * are not repeated as bare errors: `_validate_native_tool_call`
 * (src/agent_loop.py) reports the FULL error list even for fields it went
 * on to fix, so without this filter every repaired field would also read
 * as still broken.
 */
function ArgumentRepairs({ step }: { step: Step }) {
  const repairs = step.repairs ?? [];
  const fixedFields = new Set(repairs.map((r) => r.field));
  const openErrors = (step.argumentErrors ?? []).filter((e) => !fixedFields.has(e.field));
  if (!repairs.length && !openErrors.length) return null;
  return (
    <div className="fs-studio__arg-repairs" data-testid="tool-argument-repairs">
      {repairs.map((r, i) => (
        <p key={`r${i}`} className="fs-studio__arg-repair">
          <strong>{r.field}</strong>
          {' '}
          {t('{from} → {to} (auto-corrected)', { from: argValue(r.from), to: argValue(r.to) })}
        </p>
      ))}
      {openErrors.map((e, i) => (
        <p key={`e${i}`} className="fs-studio__arg-error" data-tone="warning">
          <strong>{e.field}</strong> {e.detail || t('Argument error')}
        </p>
      ))}
    </div>
  );
}

/**
 * One collapsible headline for the turn's tools — Cursor/ChatGPT style —
 * instead of printing every command as its own visible row. Pure so the
 * live vs finished copy is checked directly (studio/checks/l65-transcript-helpers.check.mjs).
 */
export function toolRailSummary(count: number, live: boolean): { one: string; other: string; n: number } {
  const n = Math.max(0, count);
  if (live) return { one: 'Running a command', other: 'Running commands', n };
  return { one: 'Ran 1 command', other: 'Ran {n} commands', n };
}

/** Same headline for a tool that is not a shell: an inspection, a lookup,
 *  a memory write is not "a command" and reading it as one misdescribes
 *  what the turn did. */
export function toolUseSummary(count: number, live: boolean): RailPart {
  const n = Math.max(0, count);
  if (live) return { one: 'Using a tool', other: 'Using {n} tools', n };
  return { one: 'Used 1 tool', other: 'Used {n} tools', n };
}

const SEARCH_TOOLS = /^(grep|glob|web_search|web_fetch|fetch_url|search_chats|search_project_chats)$/;
// Read-only tools that look at one file by `path` (src/tool_capabilities.py
// lists them with read_file/ls as read-only): they explore a file.
const EXPLORE_TOOLS = /^(read_file|ls|inspect_deliverable|inspect_media)$/;
const EDIT_TOOLS = /^(write_file|edit_file|apply_patch|create_file|multi_edit|replace_across_files)$/;
const COMMAND_TOOLS = /^(bash|python|powershell|run_shell|run_code)$/;

export function stepPath(step: { command?: string }): string {
  const raw = (step.command || '').trim();
  if (!raw) return '';
  if (raw.startsWith('{')) {
    try {
      const args = JSON.parse(raw) as { path?: unknown };
      if (typeof args.path === 'string' && args.path.trim()) return args.path.trim();
    } catch {
      /* display-only: a broken JSON command is still shown as the first line */
    }
  }
  return raw.split('\n')[0].trim();
}

export function toolRailCounts(steps: { tool: string; command?: string }[]): {
  searches: number; files: number; edits: number; commands: number; tools: number;
} {
  const files = new Set<string>();
  const edits = new Set<string>();
  let searches = 0;
  let commands = 0;
  let tools = 0;
  for (const step of steps) {
    if (SEARCH_TOOLS.test(step.tool)) searches += 1;
    else if (EXPLORE_TOOLS.test(step.tool)) files.add(stepPath(step) || `${step.tool}:${files.size}`);
    else if (EDIT_TOOLS.test(step.tool)) edits.add(stepPath(step) || `${step.tool}:${edits.size}`);
    else if (COMMAND_TOOLS.test(step.tool)) commands += 1;
    else tools += 1;
  }
  return { searches, files: files.size, edits: edits.size, commands, tools };
}

export type RailPart = { one: string; other: string; n: number };

export function toolRailParts(
  counts: { searches: number; files: number; edits: number; commands: number; tools?: number },
  live: boolean,
): RailPart[] {
  const parts: RailPart[] = [];
  if (counts.edits) {
    parts.push(live
      ? { one: 'Editing a file', other: 'Editing {n} files', n: counts.edits }
      : { one: 'Edited 1 file', other: 'Edited {n} files', n: counts.edits });
  }
  if (counts.files) {
    parts.push(live
      ? { one: 'Exploring a file', other: 'Exploring {n} files', n: counts.files }
      : { one: 'Explored 1 file', other: 'Explored {n} files', n: counts.files });
  }
  if (counts.searches) {
    parts.push(live
      ? { one: 'Searching', other: '{n} searches', n: counts.searches }
      : { one: '1 search', other: '{n} searches', n: counts.searches });
  }
  if (counts.commands) parts.push(toolRailSummary(counts.commands, live));
  if (counts.tools) parts.push(toolUseSummary(counts.tools, live));
  return parts;
}

/** What a tool card renders of a tool's output before the reader asks for
 *  more: enough to read, cheap to paint on a long transcript. */
export const OUTPUT_PREVIEW_CHARS = 6000;
/** The most the card ever paints, even unfolded; past it, "Copy full
 *  output" still carries every character. */
export const OUTPUT_EXPANDED_CHARS = 200_000;

/** The slice of a tool's output the card shows, and whether it is the whole
 *  of it. Never splits a surrogate pair (an emoji cut in half paints as a
 *  replacement box). Pure: checked in studio/checks/tool-output-preview. */
export function outputPreview(text: string, expanded: boolean): {
  shown: string; total: number; truncated: boolean; long: boolean;
} {
  const total = text.length;
  const long = total > OUTPUT_PREVIEW_CHARS;
  const limit = expanded ? OUTPUT_EXPANDED_CHARS : OUTPUT_PREVIEW_CHARS;
  if (total <= limit) return { shown: text, total, truncated: false, long };
  let end = limit;
  const last = text.charCodeAt(end - 1);
  if (last >= 0xd800 && last <= 0xdbff) end -= 1;
  return { shown: text.slice(0, end), total, truncated: true, long };
}

/** A tool's output on its card. A long one used to stop at 6,000
 *  characters mid-string with nothing saying so; now the cut is stated,
 *  with the way to the rest right under it. */
function ToolOutput({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false);
  const view = outputPreview(text, expanded);
  // 'always': es-ES leaves four-digit numbers ungrouped, and "6000 de
  // 10.035" side by side reads as two different kinds of number. (The
  // ES2022 lib types `useGrouping` as boolean; browsers take the string.)
  const fmt = new Intl.NumberFormat(locale(), { useGrouping: 'always' } as unknown as Intl.NumberFormatOptions);
  return (
    <>
      <Foldable text={text} plain>
        <pre className="fs-studio__out" data-testid="tool-output">{view.shown}</pre>
      </Foldable>
      {view.long && (
        <p className="fs-studio__out-more" data-testid="tool-output-truncated">
          <span>
            {view.truncated
              ? t('Showing {shown} of {total} characters', { shown: fmt.format(view.shown.length), total: fmt.format(view.total) })
              : t('Showing all {total} characters', { total: fmt.format(view.total) })}
          </span>
          {!expanded ? (
            <button type="button" className="fs-link" data-testid="tool-output-expand" onClick={() => setExpanded(true)}>
              {t('Show full output')}
            </button>
          ) : (
            <button type="button" className="fs-link" data-testid="tool-output-collapse" onClick={() => setExpanded(false)}>
              {t('Show less')}
            </button>
          )}
          <CopyButton text={text} label={t('Copy full output')} />
        </p>
      )}
    </>
  );
}

/** A cheap fingerprint of "what the transcript holds": a new turn, or the
 *  last one growing (streamed text, another tool step), changes it; a
 *  reader unfolding a card or scrolling does not. */
export function transcriptMark(turns: { id: string; text: string; steps: unknown[] }[]): string {
  const last = turns[turns.length - 1];
  return last ? `${turns.length}:${last.id}:${last.text.length}:${last.steps.length}` : '0';
}

/** True when something arrived after the reader left the bottom. */
export function hasArrivedSince(leftAt: string | null, now: string): boolean {
  return leftAt !== null && leftAt !== now;
}

export function thoughtSummary(seconds: number, live: boolean): RailPart {
  const n = Math.max(0, Math.round(seconds));
  if (live && n < 1) return { one: 'Thinking', other: 'Thinking', n: 0 };
  return { one: 'Thought 1s', other: 'Thought {n}s', n: Math.max(1, n) };
}

export type ActivityItem = {
  kind: 'group';
  thoughts: number[];
  from: number;
  to: number;
};

export function buildActivity(stepCount: number, thoughts: { afterStep: number }[]): ActivityItem[] {
  if (!thoughts.length) {
    return stepCount > 0 ? [{ kind: 'group', thoughts: [], from: 0, to: stepCount }] : [];
  }
  const items: ActivityItem[] = [];
  let cursor = 0;
  let pending: number[] = [];
  thoughts.forEach((thought, index) => {
    const boundary = Math.max(0, thought.afterStep + 1);
    if (boundary > cursor) {
      items.push({ kind: 'group', thoughts: pending, from: cursor, to: boundary });
      pending = [];
      cursor = boundary;
    }
    pending.push(index);
  });
  if (cursor < stepCount || pending.length) {
    items.push({ kind: 'group', thoughts: pending, from: cursor, to: Math.max(cursor, stepCount) });
  }
  return items.filter((item) => item.thoughts.length > 0 || item.to > item.from);
}

function railTitle(steps: Step[], live: boolean): string {
  const parts = toolRailParts(toolRailCounts(steps), live);
  if (!parts.length) {
    const fallback = toolUseSummary(steps.length, live);
    return tn(fallback.n, fallback.one, fallback.other);
  }
  return parts.map((part, i) => {
    const phrase = tn(part.n, part.one, part.other);
    return i === 0 ? phrase : phrase.charAt(0).toLowerCase() + phrase.slice(1);
  }).join(', ');
}

function FaviconStrip({ sources, max = 6 }: { sources: WebSource[]; max?: number }) {
  // Dedupe by domain for display purposes only (turn.sources itself is
  // already deduped by URL) — reading three pages off the same site should
  // show one icon, not three.
  const { shown, extra } = faviconStripEntries(sources, max);
  if (!shown.length) return null;
  const names = sources.map((s) => s.domain || s.url).join(', ');
  return (
    <span className="fs-studio__favicon-strip" data-testid="favicon-strip" title={t('Reading {sites}', { sites: names })}>
      {shown.map((s) => (
        s.favicon ? (
          <img
            key={s.url}
            className="fs-studio__favicon"
            src={s.favicon}
            alt={s.domain || ''}
            title={s.title}
            width={16}
            height={16}
            loading="lazy"
          />
        ) : s.family ? (
          // An item of the family memory: the initial of its app instead of a favicon.
          <span key={s.url} className="fs-studio__favicon fs-family-dot" title={`${s.family.appName}: ${s.title}`} aria-hidden="true">
            {(s.family.appName || s.family.app || '?').charAt(0).toUpperCase()}
          </span>
        ) : null
      ))}
      {extra > 0 && <span className="fs-studio__favicon-more">+{extra}</span>}
    </span>
  );
}

/** Up to this many rows stay in sight once the turn ends; a longer run folds into one line. */
const TRAIL_ROWS = 3;
/** While it works, the last ones; the earlier ones wait behind the fold. */
const LIVE_ROWS = 5;
/** Trails the person opened or folded, so a row that leaves the screen and comes back keeps its state. */
const openTrails = new Map<string, boolean>();

type TrailRow = { step: Step; thought?: undefined } | { thought: Thought; step?: undefined };

/** Every row of the turn in the order it happened: what it thought, then what it did with it. */
export function trailRows(steps: Step[], thoughts: Thought[]): TrailRow[] {
  return buildActivity(steps.length, thoughts).flatMap((item): TrailRow[] => [
    ...item.thoughts.filter((index) => thoughts[index]).map((index) => ({ thought: thoughts[index] })),
    ...steps.slice(item.from, item.to).map((step) => ({ step })),
  ]);
}

/** A call that wants the person's eyes: it never hides inside the fold. */
const needsEyes = (row: TrailRow): boolean => Boolean(row.step && (
  row.step.state === 'waiting' || row.step.state === 'partial' || row.step.state === 'outcome_unknown'
  || (row.step.state === 'failed' && row.step.effectCertainty === 'unknown')));

/** Opening a row by keyboard can reveal a tall diff the browser only partly brings into view. */
const showWhole = (event: SyntheticEvent<HTMLDetailsElement>) => {
  if (!event.currentTarget.open) return;
  event.currentTarget.scrollIntoView({ block: 'nearest' });
  event.currentTarget.querySelector('.fs-diff')?.scrollIntoView({ block: 'nearest' });
};

interface RailHandlers {
  sessionId?: string | null;
  onOpenFile?: (path: string) => void;
  onOpenDoc?: (docId: string, title?: string) => void;
  onOpenEvidence?: (ref: EvidenceRef) => void;
}

/** One call: what it did, to what, how much and how long. It opens to the whole of it. */
const StepRow = memo(function StepRow({ step, sources, sessionId, onOpenFile, onOpenDoc, onOpenEvidence }: RailHandlers & { step: Step; sources?: WebSource[] }) {
  const line = describeStep(step);
  const running = step.state === 'running';
  const much = step.state === 'waiting' ? t('waits for your permission')
    : step.state === 'partial' ? t('done in part')
      : step.state === 'outcome_unknown' ? t('not confirmed')
        : line.amount || (step.state === 'succeeded' ? '' : step.meta ?? '');
  const file = onOpenFile && FILE_TOOLS.test(step.tool) && line.opens?.kind === 'file' ? line.opens.ref : '';
  const where = [
    step.executionTarget && <span key="target" data-testid="tool-execution-target" title={[step.executionTarget.cwd, step.executionTarget.shell].filter(Boolean).join(' · ')}>
      {t('runs on {target}', { target: executionTargetLabel(step.executionTarget.kind) })}
    </span>,
    step.network && <span key="network" data-testid="tool-network" data-enforcement={step.network.enforcement} title={networkTitle(step.network)}>
      {networkLabel(step.network)}
    </span>,
  ].filter(Boolean);
  const more = Boolean(step.output || step.command || step.diff || step.screenshot || step.state === 'partial' || step.state === 'outcome_unknown');
  const cells = (
    <>
      <i className="fs-canal" aria-hidden="true" />
      <span className="fs-step__verb">{line.verb}</span>
      <span className="fs-step__what">{line.object}{step.diff?.newFile && <em> {t('new')}</em>}</span>
      <span className="fs-step__much" role={running ? 'status' : undefined}>
        {sources && sources.length > 0 && <FaviconStrip sources={sources} />}
        {step.diff ? (
          <span className="fs-diff-stat">
            {step.diff.added > 0 && <ins>+{step.diff.added}</ins>}
            {step.diff.removed > 0 && <del>−{step.diff.removed}</del>}
          </span>
        ) : much}
      </span>
      {running ? <span className="fs-step__meter" aria-label={t('In progress')} /> : <span className="fs-step__time">{stepTime(step.durationMs)}</span>}
    </>
  );
  const tone = appTone(line.app);
  const style = tone ? { ['--fs-tone' as string]: tone } : undefined;
  const title = [step.label, step.meta].filter(Boolean).join('\n');
  if (!more) {
    return <div className="fs-step" data-state={step.state} style={style} title={title}><div className="fs-step__line">{cells}</div></div>;
  }
  return (
    <details className="fs-step" data-state={step.state} data-testid="trail-step" style={style} onToggle={showWhole}>
      <summary className="fs-step__line" title={title}>{cells}</summary>
      <div className="fs-step__detail">
        {(file || (onOpenDoc && step.docId) || where.length > 0) && (
          <p className="fs-step__links">
            {file && <button type="button" className="fs-link" onClick={() => onOpenFile?.(file)}>{t('View the file')}</button>}
            {onOpenDoc && step.docId && <button type="button" className="fs-link" onClick={() => onOpenDoc(step.docId as string)}>{t('Open the document')}</button>}
            {where}
          </p>
        )}
        {step.diff ? <DiffLines text={step.diff.text} /> : step.command && step.command !== step.label && (
          <pre className="fs-studio__cmd" data-testid="step-command">{maskSecrets(step.command)}</pre>
        )}
        {(step.repairs?.length || step.argumentErrors?.length) ? <ArgumentRepairs step={step} /> : null}
        {(step.state === 'partial' || step.state === 'outcome_unknown') && (
          <p className="fs-studio__uncertain" data-testid="tool-outcome-warning">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>{step.state === 'partial'
              ? t('Some changes may have been applied. Check the result before trying again.')
              : t('The result could not be confirmed. Check the current state before trying again.')}
              {step.uncertainty?.reason && <span className="fs-studio__uncertain-reason">{step.uncertainty.reason}</span>}
            </span>
          </p>
        )}
        {step.state === 'failed' && step.effectCertainty === 'unknown' && (
          <p className="fs-studio__uncertain" data-testid="tool-effect-warning">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>{t('This failed, but it may already have taken effect. Check the destination before trying again.')}</span>
          </p>
        )}
        {step.output && <ToolOutput text={step.output} />}
        {step.screenshot && <img className="fs-studio__shot" src={step.screenshot} alt={t('Tool screenshot')} loading="lazy" />}
        {sources && sources.length > 0 && (
          <div className="fs-studio__reading-row" data-testid="reading-row">
            <ResponseSources sources={sources} sessionId={sessionId} expanded />
          </div>
        )}
        {(step.callId || step.attemptId || (onOpenEvidence && step.evidenceRefs?.length)) && (
          <p className="fs-step__links">
            {onOpenEvidence && step.evidenceRefs?.map((ref) => (
              <button key={ref.evidence_id} type="button" className="fs-link" data-testid="tool-evidence-links" onClick={() => onOpenEvidence(ref)}>{t('View evidence')}</button>
            ))}
            {step.callId && (
              <Link className="fs-link" data-testid="tool-trace-link"
                to={`/activity?trace=${encodeURIComponent(step.callId)}${sessionId ? `&session=${encodeURIComponent(sessionId)}` : ''}`}>
                {t('View trace')}
              </Link>
            )}
            {step.attemptId && <span data-testid="tool-attempt-id">{t('Attempt')} {step.attemptId}{step.effectId ? ` · ${t('Effect')} ${step.effectId}` : ''}</span>}
          </p>
        )}
      </div>
    </details>
  );
});

/** What it thought before acting: its last line while it thinks, the whole of it when opened. */
const ThoughtRow = memo(function ThoughtRow({ thought }: { thought: Thought }) {
  const [, tick] = useState(0);
  useEffect(() => {
    if (!thought.live) return;
    const timer = window.setInterval(() => tick((n) => n + 1), 500);
    return () => window.clearInterval(timer);
  }, [thought.live]);
  const seconds = thought.live && thought.startedAt
    ? Math.max(0, Math.round((Date.now() - thought.startedAt) / 1000))
    : thought.seconds;
  const summary = thoughtSummary(seconds, Boolean(thought.live));
  const lines = thought.text.split('\n').map((line) => line.replace(/^[#>*\-\s]+|\*\*/g, '').trim()).filter(Boolean);
  const cells = (
    <>
      <i className="fs-canal" aria-hidden="true" />
      <span className="fs-step__verb">{t('Think#step')}</span>
      <span className="fs-step__what">{(thought.live ? lines[lines.length - 1] : lines[0]) ?? ''}</span>
      <span className="fs-step__much" />
      {thought.live ? <span className="fs-step__meter" aria-label={tn(summary.n, summary.one, summary.other)} /> : <span className="fs-step__time">{seconds > 0 ? stepTime(seconds * 1000) : ''}</span>}
    </>
  );
  if (!thought.text) return <div className="fs-step" data-kind="thought" data-testid="thought-rail"><div className="fs-step__line">{cells}</div></div>;
  return (
    <details className="fs-step" data-kind="thought" data-testid="thought-rail" data-live={thought.live || undefined}>
      <summary className="fs-step__line" title={tn(summary.n, summary.one, summary.other)}>{cells}</summary>
      <div className="fs-step__detail"><p className="fs-step__thought">{thought.text}</p></div>
    </details>
  );
});

/**
 * What the turn did before answering, one row per call and per thought. When
 * it ends, a long run folds into a single line that says what there is inside;
 * whatever wants the person's eyes stays out.
 */
function ActivityTrail({ steps, thoughts, live, turnId, sources, ...handlers }: RailHandlers & {
  steps: Step[]; thoughts: Thought[]; live: boolean; turnId: string; sources?: WebSource[];
}) {
  const showThoughts = getDisplay().thinking;
  const rows = useMemo(() => trailRows(steps, showThoughts ? thoughts : []), [steps, thoughts, showThoughts]);
  const [chosen, setChosen] = useState(() => openTrails.get(turnId));
  if (!rows.length) return null;
  const keep = live ? LIVE_ROWS : TRAIL_ROWS;
  const folds = rows.length > keep;
  const open = !folds || chosen === true;
  const cut = live ? rows.length - LIVE_ROWS : rows.length;
  const hidden = open ? [] : rows.slice(0, cut).filter((row) => !needsEyes(row));
  const shown = open ? rows : rows.filter((row) => !hidden.includes(row));
  const inside = folds ? (live ? rows.slice(0, cut) : rows) : [];
  const calls = inside.flatMap((row) => row.step ?? []);
  const failed = calls.filter((step) => step.state === 'failed').length;
  const spent = calls.reduce((sum, step) => sum + (step.durationMs ?? 0), 0) + inside.reduce((sum, row) => sum + (row.thought?.seconds ?? 0) * 1000, 0);
  const lastWeb = sources?.length ? steps.filter((step) => step.tool === 'web_search' || step.tool === 'web_fetch').pop() : undefined;
  const toggle = () => { openTrails.set(turnId, !open); setChosen(!open); };
  return (
    <div className="fs-studio__activity" data-testid="studio-activity">
      <div className="fs-steps" data-testid="studio-trace" data-live={live || undefined}>
        {folds && (
          <button type="button" className="fs-steps__fold" aria-expanded={open} onClick={toggle} title={calls.length ? railTitle(calls, false) : undefined} data-testid="tools-summary">
            <ChevronRight size={12} aria-hidden="true" />
            <span>
              {live ? tn(inside.length, '{n} earlier step', '{n} earlier steps') : tn(inside.length, '{n} step', '{n} steps')}
              {calls.length > 0 && <small>{foldedLine(calls)}</small>}
              {failed > 0 && <small data-tone="danger">{tn(failed, '{n} failed#step', '{n} failed#steps')}</small>}
            </span>
            {!open && lastWeb && sources && <FaviconStrip sources={sources} />}
            <span className="fs-step__time">{stepTime(spent || undefined)}</span>
          </button>
        )}
        {shown.map((row) => row.step
          ? <StepRow key={row.step.id} step={row.step} sources={row.step === lastWeb ? sources : undefined} {...handlers} />
          : <ThoughtRow key={row.thought.id} thought={row.thought} />)}
      </div>
    </div>
  );
}

/**
 * A11Y-01/QA-44: scroll a newly-arrived card into view the moment it
 * mounts, instead of counting on the browser's own focus-triggered
 * scrolling. Found live with `scripts/ui_a11y.py` at 200% zoom: a card
 * appearing near the foot of a tall reply can render with its action
 * buttons already below the fold, and Tab-focusing one of them is not
 * guaranteed to bring it fully into view by itself (`scrollIntoView` on
 * focus is a courtesy some engines/zoom modes skip, not a spec guarantee)
 * — every keyboard user's very next Tab stop would then be a button they
 * cannot see. `block: 'nearest'` never fights the reader's own scroll
 * position once the card is already visible; it only acts the first time.
 */
function useScrollIntoViewOnMount<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  useEffect(() => {
    ref.current?.scrollIntoView({ block: 'nearest' });
  }, []);
  return ref;
}

export function AskCard({
  ask,
  busy,
  onApproval,
  onAnswer,
}: {
  ask: AskUser;
  busy: boolean;
  onApproval: (decision: Decision) => void;
  onAnswer: (text: string, optionIds?: string[]) => void;
}) {
  const ref = useScrollIntoViewOnMount<HTMLDivElement>();
  if (ask.kind === 'tool_approval') {
    const { question, description } = commandGuardCardText(ask.question, ask.description);
    return (
      <div className="fs-studio__ask" ref={ref} data-testid="studio-approval">
        <p className="fs-studio__ask-title">{t('Needs your permission')}</p>
        {question && <p className="fs-prose">{question}</p>}
        {description && <p className="fs-studio__ask-reason">{description}</p>}
        <div className="fs-studio__ask-actions">
          {approvalChoices(ask.options).map((choice) => (
            <Button
              key={choice.decision}
              variant={choice.variant}
              icon={choice.decision === 'deny' ? X : choice.variant === 'primary' ? Check : undefined}
              label={choice.label}
              title={choice.description || undefined}
              disabled={busy}
              onClick={() => onApproval(choice.decision)}
            />
          ))}
        </div>
      </div>
    );
  }
  return <QuestionCard ask={ask} busy={busy} onAnswer={onAnswer} rootRef={ref} />;
}

/**
 * The model's question with its options — the shape of AskUserQuestion:
 * one click per option when one answer is wanted, a checklist with "Send"
 * when several may apply (`multi`), and always a line to write your own
 * answer, because the option the person needs is often the one the model
 * did not think of (el usuario, 10-09-2026: "varias opciones para elegir y una
 * para que escribas tú, o una checklist").
 */
function QuestionCard({
  ask,
  busy,
  onAnswer,
  rootRef,
}: {
  ask: AskUser;
  busy: boolean;
  onAnswer: (text: string, optionIds?: string[]) => void;
  /** See `useScrollIntoViewOnMount`'s doc comment — `AskCard` owns the ref
   *  so it can pass the SAME one down whichever branch it renders. */
  rootRef?: RefObject<HTMLDivElement | null>;
}) {
  const [picked, setPicked] = useState<string[]>([]);
  const [own, setOwn] = useState('');
  const toggle = (label: string) => setPicked((cur) => (cur.includes(label) ? cur.filter((l) => l !== label) : [...cur, label]));
  const sendOwn = () => {
    const text = own.trim();
    if (text) onAnswer(text);
  };
  const sendPicked = () => {
    if (!picked.length) return;
    const pickedIds = ask.options
      .filter((o) => picked.includes(o.label))
      .map((o) => o.id)
      .filter((id): id is string => Boolean(id));
    onAnswer(picked.join('; '), pickedIds.length ? pickedIds : undefined);
  };
  // 1 to 9 pick an option while nobody is typing, and Alt with the digit also from the message box.
  const pick = useRef<(n: number) => void>(() => undefined);
  pick.current = (n) => {
    const option = ask.options[n];
    if (!option || busy) return;
    if (ask.multi) toggle(option.label);
    else onAnswer(option.label, option.id ? [option.id] : undefined);
  };
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.ctrlKey || event.metaKey || !/^Digit[1-9]$/.test(event.code)) return;
      const el = event.target as HTMLElement | null;
      if (!event.altKey && el && (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.isContentEditable)) return;
      if (document.querySelector('[role="menu"], [role="dialog"]')) return;
      event.preventDefault();
      pick.current(Number(event.code.slice(5)) - 1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);
  return (
    <div className="fs-studio__ask" ref={rootRef} data-testid="studio-question" data-multi={ask.multi || undefined}>
      <p className="fs-studio__ask-title">{ask.multi ? t('Asks you — pick all that apply') : t('Asks you')}</p>
      <p className="fs-prose">{ask.question}</p>
      {ask.options.length > 0 && !ask.multi && (
        <div className="fs-studio__ask-options" role="group">
          {ask.options.map((option, i) => (
            <button
              key={option.label}
              type="button"
              className="fs-studio__ask-option"
              disabled={busy}
              onClick={() => onAnswer(option.label, option.id ? [option.id] : undefined)}
              data-testid="studio-question-option"
            >
              <span className="fs-studio__ask-option-label">{option.label}</span>
              <span className="fs-studio__ask-option-desc">{option.description}</span>
              {i < 9 && <kbd aria-hidden="true" title={`Alt+${i + 1}`}>{i + 1}</kbd>}
            </button>
          ))}
        </div>
      )}
      {ask.options.length > 0 && ask.multi && (
        <div className="fs-studio__ask-options" role="group">
          {ask.options.map((option) => (
            <label key={option.label} className="fs-studio__ask-option" data-checked={picked.includes(option.label) || undefined}>
              <input type="checkbox" checked={picked.includes(option.label)} disabled={busy} onChange={() => toggle(option.label)} data-testid="studio-question-check" />
              <span>
                <span className="fs-studio__ask-option-label">{option.label}</span>
                {option.description && <span className="fs-studio__ask-option-desc">{option.description}</span>}
              </span>
            </label>
          ))}
          <div className="fs-studio__ask-actions">
            <Button variant="primary" size="sm" icon={Check} label={picked.length ? t('Send {n} picked', { n: picked.length }) : t('Send')} disabled={busy || picked.length === 0} onClick={sendPicked} testId="studio-question-send" />
          </div>
        </div>
      )}
      <form
        className="fs-studio__ask-own"
        onSubmit={(e) => {
          e.preventDefault();
          sendOwn();
        }}
      >
        <input
          className="fs-field"
          value={own}
          disabled={busy}
          placeholder={t('Or write your own answer…')}
          onChange={(e) => setOwn(e.target.value)}
          data-testid="studio-question-own"
        />
        <Button size="sm" label={t('Answer')} disabled={busy || !own.trim()} onClick={sendOwn} testId="studio-question-own-send" />
      </form>
    </div>
  );
}

/**
 * A permission that was already answered.
 *
 * Not a card with dead buttons and not silence either: the gate's question
 * is saved as the message's own text, so without this the conversation came
 * back reading "Allow this task to continue?" with nothing under it — the
 * exact shape of a chat that looks hung when it is not.
 */
export function AnsweredCard({ decision }: { decision: string }) {
  if (decision === 'expired') {
    // The grant died with a server restart or its TTL: the card must not
    // look answerable, and the way forward has to be on it.
    return <p className="fs-studio__answered" data-testid="studio-approval-answered" data-decision="expired">
      {t('This permission request expired before it was answered — nothing was executed. Ask again to get a fresh card.')}
    </p>;
  }
  if (!['approve', 'approve_action', 'approve_task', 'approve_workspace', 'deny'].includes(decision)) {
    return <p className="fs-studio__answered" data-testid="studio-approval-answered">
      {t('This permission request is closed. No approval was granted.')}
    </p>;
  }
  const said =
    decision === 'deny'
      ? t('You denied it.')
      : decision === 'approve_action'
        ? t('You allowed only this action once.')
      : decision === 'approve_task'
        ? t('You allowed it for the whole task.')
        : decision === 'approve_workspace'
          ? t('You allowed it for this folder — later chats here will not ask again.')
          : t('You allowed it.');
  return (
    <p className="fs-studio__answered" data-testid="studio-approval-answered">
      <Check size={13} aria-hidden="true" />
      {t('Permission answered')} · {said}
      {decision !== 'deny' && ` ${t('The work carried on from here.')}`}
    </p>
  );
}

function CopyButton({ text, label = t('Copy') }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <IconButton
      icon={done ? Check : Copy}
      label={done ? t('Copied') : label}
      size="sm"
      onClick={() => {
        void writeClipboardText(text).then((ok) => {
          if (!ok) return;
          setDone(true);
          setTimeout(() => setDone(false), 1400);
        });
      }}
    />
  );
}

function Editor({
  initial,
  onCancel,
  onSave,
}: {
  initial: string;
  onCancel: () => void;
  onSave: (text: string, regenerate: boolean) => void;
}) {
  const [text, setText] = useState(initial);
  if (text.length > LARGE_MESSAGE_THRESHOLD) return <SectionEditor initial={text} onCancel={onCancel} onSave={onSave} />;
  return (
    <div className="fs-studio__edit" data-testid="turn-editor">
      <textarea
        className="fs-studio__input fs-studio__edit-input"
        value={text}
        rows={3}
        aria-label={t('Edit message')}
        onChange={(event) => setText(event.target.value)}
        onPaste={(event) => {
          const pasted = event.clipboardData.getData('text/plain');
          const first = textareaOffset(text, event.currentTarget.selectionStart);
          const last = textareaOffset(text, event.currentTarget.selectionEnd);
          const next = text.slice(0, first) + pasted + text.slice(last);
          if (next.length > LARGE_MESSAGE_THRESHOLD) { event.preventDefault(); setText(next); }
        }}
        onKeyDown={(event) => {
          if (event.key === 'Escape') onCancel();
          if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) onSave(text, true);
        }}
        autoFocus
      />
      <div className="fs-studio__ask-actions">
        <Button variant="primary" icon={RefreshCw} label={t('Save and regenerate')} size="sm" disabled={!text.trim()} onClick={() => onSave(text, true)} />
        <Button label={t('Just save')} size="sm" disabled={!text.trim()} onClick={() => onSave(text, false)} />
        <Button variant="ghost" label={t('Cancel')} size="sm" onClick={onCancel} />
      </div>
    </div>
  );
}

function MessagePager({ index, count, onPage }: { index: number; count: number; onPage: (index: number) => void }) {
  const [number, setNumber] = useState(String(index + 1));
  useEffect(() => setNumber(String(index + 1)), [index]);
  const go = () => {
    const value = Number(number);
    if (Number.isInteger(value) && value >= 1 && value <= count) onPage(value - 1);
    else setNumber(String(index + 1));
  };
  return (
    <form className="fs-large-message__pager" onSubmit={(event) => { event.preventDefault(); go(); }}>
      <IconButton icon={ChevronLeft} label={t('Previous section')} size="sm" disabled={index === 0} onClick={() => onPage(index - 1)} />
      <span aria-live="polite">{t('Section {n} of {total}', { n: index + 1, total: count })}</span>
      <IconButton icon={ChevronRight} label={t('Next section')} size="sm" disabled={index === count - 1} onClick={() => onPage(index + 1)} />
      <input className="fs-studio__input fs-large-message__number" type="number" min={1} max={count}
        aria-label={t('Section number')} value={number} onChange={(event) => setNumber(event.target.value)} />
      <Button type="submit" size="sm" variant="ghost" label={t('Go to section')} />
    </form>
  );
}

/** The editing buffer holds one section; saving always joins the complete original. */
function SectionEditor({ initial, onCancel, onSave }: { initial: string; onCancel: () => void; onSave: (text: string, regenerate: boolean) => void }) {
  const [edit, setEdit] = useState(() => startMessageEdit(initial));
  const input = useRef<HTMLTextAreaElement>(null);
  const caret = useRef<number | null>(null);
  const { start, end } = edit.sections[edit.index];
  const outsideHasText = useMemo(() => Boolean(edit.text.slice(0, start).trim() || edit.text.slice(end).trim()), [edit.text, start, end]);
  const empty = !outsideHasText && !edit.draft.trim();
  useEffect(() => {
    if (caret.current === null || !input.current) return;
    const offset = edit.draft.slice(0, caret.current).replace(/\r\n?/g, '\n').length;
    input.current.setSelectionRange(offset, offset);
    caret.current = null;
  }, [edit]);
  const change = (draft: string, position: number) => {
    const next = updateMessageEdit(edit, draft, position);
    caret.current = next.caret ?? position;
    setEdit(next.edit);
  };
  const save = (regenerate: boolean) => { if (!empty) onSave(completeMessageEdit(edit), regenerate); };
  return (
    <div className="fs-studio__edit fs-large-message" data-testid="turn-editor">
      <MessagePager index={edit.index} count={edit.sections.length}
        onPage={(index) => setEdit(startMessageEdit(completeMessageEdit(edit), index))} />
      <textarea ref={input} className="fs-studio__input fs-studio__edit-input fs-large-message__edit" rows={10}
        aria-label={t('Edit message section')} value={edit.draft} autoFocus
        onChange={(event) => {
          const draft = textareaChange(edit.draft, event.target.value);
          change(draft, textareaOffset(draft, event.target.selectionStart));
        }}
        onPaste={(event) => {
          const text = event.clipboardData.getData('text/plain');
          if (!text) return;
          event.preventDefault();
          const first = textareaOffset(edit.draft, event.currentTarget.selectionStart);
          const last = textareaOffset(edit.draft, event.currentTarget.selectionEnd);
          change(edit.draft.slice(0, first) + text + edit.draft.slice(last), first + text.length);
        }}
        onKeyDown={(event) => {
          if (event.key === 'Escape') onCancel();
          if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) save(true);
        }} />
      <p className="fs-large-message__hint">{t('Changes apply to the complete message.')}</p>
      <div className="fs-studio__ask-actions">
        <Button variant="primary" icon={RefreshCw} label={t('Save and regenerate')} size="sm" disabled={empty} onClick={() => save(true)} />
        <Button label={t('Just save')} size="sm" disabled={empty} onClick={() => save(false)} />
        <Button variant="ghost" label={t('Cancel')} size="sm" onClick={onCancel} />
      </div>
    </div>
  );
}

function LargeMessage(props: Parameters<typeof Said>[0]) {
  const { text } = props;
  const sections = useMemo(() => messageSections(text), [text]);
  const [index, setIndex] = useState(0);
  const [query, setQuery] = useState('');
  const [match, setMatch] = useState<number | null>(null);
  const body = useRef<HTMLDivElement>(null);
  useEffect(() => { setIndex(0); setMatch(null); }, [text]);
  const current = Math.min(index, sections.length - 1);
  const section = sections[current];
  useEffect(() => { if (body.current) body.current.scrollTop = 0; }, [current, match]);
  return (
    <div className="fs-large-message" data-testid="large-message">
      <MessagePager index={current} count={sections.length} onPage={(page) => { setIndex(page); setMatch(null); }} />
      <form className="fs-large-message__search" onSubmit={(event) => {
        event.preventDefault();
        const found = findInMessage(text, query, match === null || match < 0 ? 0 : match + 1);
        setMatch(found);
        if (found >= 0) setIndex(sectionAt(sections, found));
      }}>
        <input className="fs-studio__input" type="search" aria-label={t('Search entire message')}
          placeholder={t('Search entire message')} value={query}
          onChange={(event) => { setQuery(event.target.value); setMatch(null); }} />
        <Button type="submit" size="sm" variant="ghost" label={t('Find next')} disabled={!query} />
      </form>
      {match !== null && <span className="fs-large-message__hint" role="status">{match < 0 ? t('No matches') : t('Match in section {n}', { n: sectionAt(sections, match) + 1 })}</span>}
      <div ref={body} className="fs-large-message__text" tabIndex={0} role="region" aria-label={t('Message section')}>
        <Said {...props} text={match !== null && match >= 0 ? messageContext(text, match) : text.slice(section.start, section.end)} />
      </div>
    </div>
  );
}

/**
 * What the user typed, with the `@path` tokens turned into chips that open
 * the file, and (Lote 93) `FAU-12`-shaped ids turned into chips that open
 * the issue. Gated the same way the file-mention chip always was: with
 * nothing to open them against (no `onOpenFile`, no `boardKey`), the text
 * renders exactly as before.
 */
function Said({
  text,
  onOpenFile,
  boardKey,
  projectId,
  onOpenBoardIssue,
}: {
  text: string;
  onOpenFile?: (path: string) => void;
  boardKey?: string;
  projectId?: string;
  onOpenBoardIssue?: (id: string) => void;
}) {
  const hasMentions = Boolean(onOpenFile) && text.includes('@');
  if (!hasMentions && !boardKey) return <>{text}</>;
  const parts = hasMentions ? splitMentions(text) : [{ text, mention: undefined, token: '' } as ReturnType<typeof splitMentions>[number]];

  const renderIssue = (id: string) =>
    onOpenBoardIssue ? (
      <IssueChip key={id} id={id} onClick={() => onOpenBoardIssue(id)} />
    ) : projectId ? (
      <Link key={id} className="fs-issue-chip" to={`/projects/${encodeURIComponent(projectId)}?tab=board&issue=${encodeURIComponent(id)}`}>
        {id}
      </Link>
    ) : (
      <span key={id} className="fs-issue-chip" data-testid="issue-id-chip">{id}</span>
    );

  return (
    <>
      {parts.map((part, i) =>
        part.mention ? (
          <button
            key={i}
            type="button"
            className="fs-turn__mention"
            title={t('Open {path}').replace('{path}', part.mention)}
            onClick={() => onOpenFile?.(part.mention as string)}
          >
            {part.token}
          </button>
        ) : (
          <Fragment key={i}>{renderIssueSegments(part.text ?? '', boardKey, renderIssue)}</Fragment>
        ),
      )}
    </>
  );
}

/**
 * The server names the sections in English (src/context_ledger.py). They are a
 * closed list, so they can be translated here rather than shipping the locale
 * to the backend; anything new falls through as it came.
 */
function sectionLabel(label: string): string {
  switch (label) {
    case 'System prompt':
      return t('System prompt');
    case 'Tool schemas':
      return t('Tool schemas');
    case 'Project instructions':
      return t('Project instructions');
    case 'Skills':
      return t('Skills');
    case 'Memories':
      return t('Memories');
    case 'Documents & files':
      return t('Documents & files');
    case 'Web & research':
      return t('Web & research');
    case 'Attachments':
      return t('Attachments');
    case 'Other retrieved context':
      return t('Other retrieved context');
    case 'Tool results':
      return t('Tool results');
    case 'Model reasoning kept':
      return t('Model reasoning kept');
    case 'Conversation history':
      return t('Conversation history');
    case 'Your message':
      return t('Your message');
    default:
      return label;
  }
}

/**
 * Where the context went.
 *
 * "The local model ignored my instructions" is usually not a model
 * problem: it is nine thousand tokens of tool schemas, skills and
 * documents spent before the question. The server counts them
 * (`context_ledger`); this puts the number on screen at the round it
 * happens, folded away unless something is actually wrong.
 */
/**
 * CTX-02: what the most recent compaction pass actually did to this
 * session, and a way to protect one more fragment from the next pass — a
 * `<details>` of its own inside the Ledger, closed by default (checking is
 * an extra fetch, not free) so it costs nothing until someone actually
 * wonders "what did it throw away".
 */
function RetentionLine({ label, r }: { label: string; r: CompactionRetention }) {
  return (
    <p className="fs-ctx__note" data-testid="compaction-retention">
      {label}: {t('instructions {a}/{b}', { a: r.instructions.kept, b: r.instructions.before })}
      {' · '}{t('citations {a}/{b}', { a: r.citations.kept, b: r.citations.before })}
      {' · '}{t('tool exchanges {a}/{b}', { a: r.toolPairs.kept, b: r.toolPairs.before })}
      {r.orphansAfter > 0 && ` · ${t('{n} orphaned', { n: r.orphansAfter })}`}
      {r.tokensBefore > 0 && ` · ≈ ${r.tokensBefore.toLocaleString()} → ${r.tokensAfter.toLocaleString()} tokens`}
      {r.ms !== null && ` · ${Math.round(r.ms).toLocaleString()} ms`}
    </p>
  );
}

function CompactionInspector({ sessionId, role, content }: { sessionId: string; role: string; content?: string }) {
  const [opened, setOpened] = useState(false);
  const [loading, setLoading] = useState(false);
  const [event, setEvent] = useState<CompactionEvent | null | 'error'>(null);
  const [pinned, setPinned] = useState<'idle' | 'pinning' | 'pinned' | 'failed'>('idle');
  const [measured, setMeasured] = useState<CompactionRetention | null | 'busy' | 'error'>(null);

  const load = () => {
    if (loading) return;
    setLoading(true);
    fetchCompactionEvent(sessionId)
      .then((e) => setEvent(e))
      .catch(() => setEvent('error'))
      .finally(() => setLoading(false));
  };

  return (
    <details
      className="fs-ctx__compaction"
      data-testid="compaction-inspector"
      onToggle={(e) => {
        const next = e.currentTarget.open;
        setOpened(next);
        if (next && event === null && !loading) load();
      }}
    >
      <summary className="fs-sum">{t('What was compacted')}</summary>
      {opened && (
        <div className="fs-ctx__compaction-body">
          {loading && <p className="fs-ctx__note">{t('Checking…')}</p>}
          {!loading && event === 'error' && <p className="fs-ctx__note" data-level="warn">{t('Could not read the compaction log.')}</p>}
          {!loading && event === null && <p className="fs-ctx__note">{t('Compaction has not run for this conversation yet.')}</p>}
          {!loading && event && event !== 'error' && (
            <p className="fs-ctx__note">
              {event.foldedCount > 0
                ? t('The last pass folded {n} earlier messages into a summary, keeping {refs} evidence reference(s) to the originals.', {
                    n: event.foldedCount,
                    refs: event.evidenceRefs.length,
                  })
                : t('Nothing has been folded away for this conversation yet.')}
              {event.pinnedSkipped > 0 && ` ${t('{n} pinned fragment(s) were kept untouched.', { n: event.pinnedSkipped })}`}
              {!event.retention && event.tokensBefore > 0 && event.tokensAfter > 0 &&
                ` ≈ ${event.tokensBefore.toLocaleString()} → ${event.tokensAfter.toLocaleString()} tokens`}
            </p>
          )}
          {!loading && event && event !== 'error' && event.retention && (
            <RetentionLine label={t('Kept by the last pass')} r={event.retention} />
          )}
          {measured && measured !== 'busy' && measured !== 'error' && (
            <RetentionLine label={t('If it compacted now')} r={measured} />
          )}
          {measured === 'error' && <p className="fs-ctx__note" data-level="warn">{t('Could not measure this conversation.')}</p>}
          <Button
            size="sm"
            label={measured === 'busy' ? t('Measuring…') : t('Measure what a compaction keeps')}
            disabled={measured === 'busy'}
            title={t('Counts instructions, citations and tool exchanges kept by a compaction now, without compacting.')}
            onClick={() => {
              setMeasured('busy');
              measureCompaction(sessionId).then((r) => setMeasured(r)).catch(() => setMeasured('error'));
            }}
            testId="compaction-measure"
          />
          {content && (
            <Button
              size="sm"
              variant={pinned === 'pinned' ? 'primary' : undefined}
              icon={pinned === 'pinned' ? Check : undefined}
              label={pinned === 'pinning' ? t('Pinning…') : pinned === 'pinned' ? t('Pinned') : pinned === 'failed' ? t('Retry pin') : t('Pin this message')}
              disabled={pinned === 'pinning' || pinned === 'pinned'}
              title={t('Keeps this exact message out of future compaction passes.')}
              onClick={() => {
                setPinned('pinning');
                void pinCompactionFragment(sessionId, role, content, content.slice(0, 200)).then((fp) =>
                  setPinned(fp ? 'pinned' : 'failed'),
                );
              }}
              testId="compaction-pin"
            />
          )}
        </div>
      )}
    </details>
  );
}

/**
 * LLM-TRACE-01: the exact request+response of every model call this session
 * made, with a "Fork to…" action that re-sends one recorded call's request
 * to another model and shows the result next to the original — the debugging
 * question "would a different model have handled this turn better?"
 * answered without leaving the transcript. Closed by default, same
 * pay-for-what-you-open contract as `CompactionInspector` next to it.
 */
function ModelCallsInspector({ sessionId }: { sessionId: string }) {
  const [opened, setOpened] = useState(false);
  const [loading, setLoading] = useState(false);
  const [rows, setRows] = useState<LlmTraceRow[] | 'error' | null>(null);
  const [expandedSeq, setExpandedSeq] = useState<number | null>(null);
  const [forkModel, setForkModel] = useState('');
  const [forkBusy, setForkBusy] = useState<number | null>(null);
  const [forkResult, setForkResult] = useState<Record<number, { text: string; model: string; error: string | null }>>({});

  const load = () => {
    if (loading) return;
    setLoading(true);
    fetchLlmTraces(sessionId)
      .then((r) => setRows(r))
      .catch(() => setRows('error'))
      .finally(() => setLoading(false));
  };

  const runFork = (seq: number) => {
    if (!forkModel.trim() || forkBusy != null) return;
    setForkBusy(seq);
    forkLlmTrace(sessionId, seq, forkModel.trim())
      .then((res) =>
        setForkResult((prev) => ({ ...prev, [seq]: { text: res.fork.text, model: res.fork.model, error: res.fork.error } })),
      )
      .catch((err) =>
        setForkResult((prev) => ({
          ...prev,
          [seq]: { text: '', model: forkModel.trim(), error: err instanceof Error ? err.message : String(err) },
        })),
      )
      .finally(() => setForkBusy(null));
  };

  return (
    <details
      className="fs-ctx__compaction"
      data-testid="model-calls-inspector"
      onToggle={(e) => {
        const next = e.currentTarget.open;
        setOpened(next);
        if (next && rows === null && !loading) load();
      }}
    >
      <summary className="fs-sum">{t('Model calls')}</summary>
      {opened && (
        <div className="fs-ctx__compaction-body">
          {loading && <p className="fs-ctx__note">{t('Checking…')}</p>}
          {!loading && rows === 'error' && <p className="fs-ctx__note" data-level="warn">{t('Could not read the model-call log.')}</p>}
          {!loading && Array.isArray(rows) && rows.length === 0 && <p className="fs-ctx__note">{t('No model calls recorded for this session yet.')}</p>}
          {!loading && Array.isArray(rows) && rows.length > 0 && (
            <ul className="fs-trace__list">
              {rows.map((row) => (
                <li key={row.seq} className="fs-trace__row">
                  <button
                    type="button"
                    className="fs-trace__row-head"
                    onClick={() => setExpandedSeq(expandedSeq === row.seq ? null : row.seq)}
                    data-testid={`trace-row-${row.seq}`}
                  >
                    <span className="fs-trace__model">{row.model}</span>
                    <span className="fs-trace__meta">
                      {row.durationMs != null ? `${Math.round(row.durationMs)}ms` : ''}
                      {row.error ? ` · ${t('error')}` : ''}
                    </span>
                  </button>
                  <p className="fs-ctx__note">{row.responsePreview}</p>
                  {expandedSeq === row.seq && (
                    <div className="fs-trace__fork">
                      <label className="fs-trace__fork-input">
                        {t('Fork to…')}
                        <input
                          type="text"
                          value={forkModel}
                          onChange={(e) => setForkModel(e.target.value)}
                          placeholder={t('model name')}
                          data-testid="trace-fork-model-input"
                        />
                      </label>
                      <Button
                        size="sm"
                        icon={GitFork}
                        label={forkBusy === row.seq ? t('Forking…') : t('Fork')}
                        disabled={forkBusy != null || !forkModel.trim()}
                        onClick={() => runFork(row.seq)}
                        testId="trace-fork-run"
                      />
                      {forkResult[row.seq] && (
                        <div className="fs-trace__compare">
                          <div>
                            <strong>{t('Original')} ({row.model})</strong>
                            <p>{row.responsePreview}</p>
                          </div>
                          <div>
                            <strong>{t('Fork')} ({forkResult[row.seq].model})</strong>
                            <p data-level={forkResult[row.seq].error ? 'warn' : undefined}>
                              {forkResult[row.seq].error || forkResult[row.seq].text || t('(empty response)')}
                            </p>
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </details>
  );
}

function Ledger({ ledger, sessionId, role, content }: { ledger: ContextLedger; sessionId?: string | null; role?: string; content?: string }) {
  const tok = (n: number) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(Math.round(n)));
  const warn = ledger.advice.some((a) => a.level === 'warn');
  return (
    <details className="fs-ctx" data-warn={warn || undefined} open={warn} data-testid="turn-ledger">
      <summary>
        <span className="fs-ctx__title">{t('Context')}</span>
        <span className="fs-ctx__head">
          {ledger.window ? t('{used} of {window} · {pct}% of the window', { used: tok(ledger.total), window: tok(ledger.window), pct: Math.round(ledger.percent) }) : t('{used} tokens', { used: tok(ledger.total) })}
        </span>
      </summary>
      <ul className="fs-ctx__rows">
        {ledger.sections.map((section) => (
          <li key={section.label}>
            <span className="fs-ctx__label" title={sectionLabel(section.label)}>{sectionLabel(section.label)}</span>
            <span className="fs-ctx__bar" aria-hidden="true">
              <span style={{ inlineSize: `${Math.min(100, section.percent)}%` }} />
            </span>
            <span className="fs-ctx__tok">{tok(section.tokens)}</span>
            <span className="fs-ctx__pct">{Math.round(section.percent)}%</span>
          </li>
        ))}
      </ul>
      {ledger.slim && (
        <p className="fs-ctx__note">
          {t('Tool prose trimmed to fit the window: {before} → {after} tokens (descriptions capped at {limit} characters, no tool removed).', {
            before: tok(ledger.slim.before),
            after: tok(ledger.slim.after),
            limit: ledger.slim.limit,
          })}
        </p>
      )}
      {ledger.advice.map((a, i) => (
        <p key={i} className="fs-ctx__note" data-level={a.level}>
          {a.text}
        </p>
      ))}
      {sessionId && role && <CompactionInspector sessionId={sessionId} role={role} content={content} />}
      {sessionId && <ModelCallsInspector sessionId={sessionId} />}
    </details>
  );
}

/**
 * The tool-fence regex, once per page.
 *
 * A hook rather than a module-level await: the tag list comes from the
 * server (`GET /api/tools`), and nothing should be stripped until it has
 * actually arrived — a fence shown for a moment is a blemish, a paragraph
 * wrongly deleted is a lie.
 */
function useFenceRegex(): RegExp | null {
  const [re, setRe] = useState<RegExp | null>(null);
  useEffect(() => {
    let alive = true;
    void toolFenceRegex().then((r) => {
      if (alive) setRe(r);
    });
    return () => {
      alive = false;
    };
  }, []);
  return re;
}

function UserTurn({
  turn,
  busy,
  enter,
  onEdit,
  onRegenerate,
  onDelete,
  onOpenFile,
  boardKey,
  projectId,
  onOpenBoardIssue,
}: {
  turn: Turn;
  busy: boolean;
  /** Play the arrival animation: only true the render a turn's id was first
   *  seen, never again when virtualization remounts it on scroll (PERF-01). */
  enter?: boolean;
  onEdit: TranscriptProps['onEdit'];
  onRegenerate: TranscriptProps['onRegenerate'];
  onDelete: TranscriptProps['onDelete'];
  onOpenFile?: TranscriptProps['onOpenFile'];
  boardKey?: TranscriptProps['boardKey'];
  projectId?: TranscriptProps['projectId'];
  onOpenBoardIssue?: TranscriptProps['onOpenBoardIssue'];
}) {
  const [editing, setEditing] = useState(false);
  // #235: another agent's message, not the person's words: its own card, no edit/regenerate/delete.
  if (turn.agentMessage) return <AgentMessageTurn message={turn.agentMessage} id={turn.id} dbId={turn.dbId} enter={enter} />;
  return (
    <article className="fs-turn fs-turn--user" data-enter={enter || undefined} data-nav-id={turn.id} data-db-id={turn.dbId} data-testid="turn-user">
      <div className={`fs-turn__user-wrap${turn.text.length > LARGE_MESSAGE_THRESHOLD ? ' fs-turn__user-wrap--large' : ''}`}>
        {editing ? (
          <Editor
            initial={turn.text}
            onCancel={() => setEditing(false)}
            onSave={(text, regenerate) => {
              setEditing(false);
              onEdit(turn, text, regenerate);
            }}
          />
        ) : (
          <>
            <div className="fs-turn__bubble">
              {turn.attachments.length > 0 && (
                <ul className="fs-studio__attachments fs-studio__attachments--sent" aria-label={t('Attachments')}>
                  {turn.attachments.map((a) => (
                    <li key={a.id} className="fs-studio__attachment">
                      {isImage(a.mime) ? (
                        <a href={attachmentUrl(a.id)} target="_blank" rel="noreferrer">
                          <img src={attachmentUrl(a.id)} alt={a.name} width={72} height={72} loading="lazy" />
                        </a>
                      ) : (
                        <a className="fs-link" href={attachmentUrl(a.id)} target="_blank" rel="noreferrer">
                          <FileText size={14} aria-hidden="true" /> {a.name}
                        </a>
                      )}
                    </li>
                  ))}
                </ul>
              )}
              {turn.text.length > LARGE_MESSAGE_THRESHOLD
                ? <LargeMessage text={turn.text} onOpenFile={onOpenFile} boardKey={boardKey} projectId={projectId} onOpenBoardIssue={onOpenBoardIssue} />
                : <Said text={turn.text} onOpenFile={onOpenFile} boardKey={boardKey} projectId={projectId} onOpenBoardIssue={onOpenBoardIssue} />}
              {turn.edited && <span className="fs-turn__edited">{t('edited')}</span>}
              {turn.note && <p className="fs-notice" role="status">{turn.note}</p>}
            </div>
            <div className="fs-turn__actions" data-testid="turn-actions">
              <CopyButton text={turn.text} />
              {turn.dbId && !busy && (
                <>
                  <IconButton icon={Pencil} label={t('Edit')} size="sm" onClick={() => setEditing(true)} />
                  <IconButton icon={RefreshCw} label={t('Regenerate from here')} size="sm" onClick={() => onRegenerate(turn)} />
                  <IconButton icon={Trash2} label={t('Delete message')} size="sm" onClick={() => onDelete(turn)} />
                </>
              )}
            </div>
          </>
        )}
      </div>
    </article>
  );
}

/**
 * TASK-01: the plan by structured steps, foldable, with a step the MODEL
 * marked done but nobody verified shown as such rather than as a plain
 * checkmark. Only populated on history restore today (see `PlanStepView`'s
 * doc comment in model.ts for why a still-streaming turn doesn't have it) —
 * additive to the existing `<Harness plan={turn.plan} .../>` markdown card
 * above it, which keeps rendering exactly as before either way.
 */
/**
 * PLAN-01: a long plan (dozens of steps, e.g. a many-section research brief)
 * used to dump every step at once inside the expanded card — correct, but
 * unreadable past a screenful. `planStepsPreview` slices to the first `limit`
 * and reports how many are hidden, so the card can show a short list plus a
 * counter and let a click reveal the rest, instead of an ever-growing wall.
 * Pure so it is checked directly (studio/checks/l71-plan-steps-preview.check.mjs)
 * without mounting the component.
 */
export const PLAN_STEPS_PREVIEW_LIMIT = 12;

export function planStepsPreview<T>(steps: T[], limit: number = PLAN_STEPS_PREVIEW_LIMIT): { shown: T[]; hidden: number } {
  if (steps.length <= limit) return { shown: steps, hidden: 0 };
  return { shown: steps.slice(0, limit), hidden: steps.length - limit };
}

function PlanStepsCard({ steps, revision, warnings }: { steps: PlanStepView[]; revision?: number; warnings?: string[] }) {
  const done = steps.filter((step) => step.status === 'done').length;
  const [expanded, setExpanded] = useState(false);
  const preview = planStepsPreview(steps);
  const visible = expanded ? steps : preview.shown;
  return (
    <details className="fs-studio__thinking" data-testid="plan-steps-card">
      <summary className="fs-sum">
        {t('Plan steps')} ({done}/{steps.length}){typeof revision === 'number' ? ` · rev ${revision}` : ''}
      </summary>
      <ul style={{ listStyle: 'none', margin: '6px 0 0', padding: 0, display: 'flex', flexDirection: 'column', gap: 4 }}>
        {visible.map((step) => (
          <li
            key={step.id}
            style={{ display: 'flex', alignItems: 'baseline', gap: 6, paddingLeft: step.dependsOn.length ? 16 : 0 }}
          >
            <span aria-hidden="true">{step.status === 'done' ? '☑' : step.status === 'blocked' ? '⛔' : '☐'}</span>
            {/* The title is the model's own markdown (`**1. Schema**`, backticks);
                render it, don't print the asterisks. Seen live on the 7001. */}
            <span className="fs-studio__plan-step" style={{ textDecoration: step.status === 'done' ? 'line-through' : undefined }}>
              <Rich text={step.title} />
            </span>
            {step.status === 'done' && !step.verified && (
              <span style={{ opacity: 0.7, fontSize: '0.85em' }}>{t('Marked done — not yet verified')}</span>
            )}
            {step.status === 'blocked' && <span style={{ opacity: 0.7, fontSize: '0.85em' }}>{t('Blocked')}</span>}
          </li>
        ))}
      </ul>
      {!expanded && preview.hidden > 0 && (
        <button
          type="button"
          className="fs-link"
          style={{ marginTop: 6, fontSize: '0.85em' }}
          data-testid="plan-steps-expand"
          onClick={() => setExpanded(true)}
        >
          {t('+{n} more · Show all', { n: preview.hidden })}
        </button>
      )}
      {expanded && preview.hidden > 0 && (
        <button
          type="button"
          className="fs-link"
          style={{ marginTop: 6, fontSize: '0.85em' }}
          data-testid="plan-steps-collapse"
          onClick={() => setExpanded(false)}
        >
          {t('Show fewer')}
        </button>
      )}
      {warnings && warnings.length > 0 && (
        <p className="fs-prose" style={{ opacity: 0.7, fontSize: '0.85em', marginTop: 6 }}>
          {t('Some lines could not be parsed as steps.')}
        </p>
      )}
    </details>
  );
}

// CMP-09/CMP-12 (W3-A): fast/balanced/deep_review, same three values
// Composer.tsx's own STRATEGY_PROFILE_CHOICES chip names — a short,
// translated word here rather than that chip's longer one-line consequence,
// since this line is meant to stay discreet and collapsed.
const STRATEGY_PROFILE_WORD: Record<string, string> = {
  fast: t('fast'),
  balanced: t('balanced'),
  deep_review: t('deep review'),
};

/**
 * CMP-09/CMP-12 (W3-A): a single discreet, collapsible line under a finished
 * turn — "Estrategia: {method} · {profile} — {reason}" — showing what
 * `strategy_policy.choose_strategy` decided for this turn (`turn.strategy`,
 * from the live `strategy` SSE event or restored from `metadata.strategy`).
 * Collapsed by default like `ContextReceiptCard` right below; the full
 * reasons/steps/budget sit inside for whoever opens it.
 */
const STRATEGY_METHOD_WORD: Record<string, string> = {
  direct_edit: t('direct edit'),
  plan_then_execute: t('plan, then do'),
  research: t('research'),
  specialised_review: t('specialised review'),
  explore_alternatives: t('compare alternatives'),
};

/** The policy's fallback ("no specific pattern matched") on the default
 * profile with no recipe: nothing was decided for this turn, so a line under
 * every plain question saying so is noise. Seen live under a question about
 * a rental contract, in English inside a Spanish chat. */
export function strategyIsDefault(strategy: TurnStrategy): boolean {
  return !strategy.recipeId
    && strategy.profile === 'balanced'
    && (strategy.reasons[0] ?? '').startsWith('no specific pattern matched');
}

const ADVICE_TRIGGER_WORD: Record<string, string> = {
  plan_or_write: 'first plan or write',
  loop: 'loop breaker',
  final: 'before the final answer',
};

/**
 * The advisor's notes for this turn (src/advisor.py): one collapsed item per
 * use, closed by default and never louder than a thinking block. The body is
 * the advice the working model was handed (advisory, written by a second
 * model), or why there is none. Shown live and after a reload.
 */
function AdviceCard({ advice }: { advice: AdvisorAdvice[] }) {
  if (advice.length === 0) return null;
  return (
    <div className="fs-advice" data-testid="turn-advice">
      {advice.map((a, i) => {
        const trigger = ADVICE_TRIGGER_WORD[a.trigger] ? t(ADVICE_TRIGGER_WORD[a.trigger]) : a.trigger;
        const cost = [
          a.model,
          a.latencyMs !== undefined ? `${(a.latencyMs / 1000).toFixed(1)} s` : '',
          a.tokensIn !== undefined ? t('{n} tokens', { n: (a.tokensIn ?? 0) + (a.tokensOut ?? 0) }) : '',
        ].filter(Boolean).join(' · ');
        return (
          <details key={`${a.trigger}-${i}`} className="fs-studio__thinking" data-testid="turn-advice-item" data-tone={a.ok ? undefined : 'danger'}>
            <summary className="fs-sum">
              {a.ok
                ? a.noAdvice
                  ? t('Advice ({trigger}): nothing to add', { trigger })
                  : t('Advice ({trigger})', { trigger })
                : t('Advice ({trigger}): not available', { trigger })}
            </summary>
            {a.text && <p className="fs-prose fs-advice__text">{a.text}</p>}
            {!a.ok && a.error && <p className="fs-ctx__note">{a.error}</p>}
            {cost && <p className="fs-trace__meta">{cost}</p>}
            {a.text && <p className="fs-trace__meta">{t('Advisory only: a second model wrote this, and the agent may ignore it.')}</p>}
          </details>
        );
      })}
    </div>
  );
}

function StrategyLine({ strategy }: { strategy: TurnStrategy }) {
  if (strategyIsDefault(strategy)) return null;
  const profile = STRATEGY_PROFILE_WORD[strategy.profile] ?? strategy.profile;
  const method = STRATEGY_METHOD_WORD[strategy.method] ?? strategy.method;
  // The reasons are the server's own notes (English); they sit inside the
  // collapsed body, not in the one line everyone sees.
  return (
    <details className="fs-studio__thinking" data-testid="turn-strategy">
      <summary className="fs-sum">
        {t('Strategy: {method} · {profile}{reason}', { method, profile, reason: '' })}
      </summary>
      {strategy.recipeId && <p className="fs-prose">{t('Active recipe: {id}', { id: strategy.recipeId })}</p>}
      {strategy.reasons.length > 0 && (
        <ul className="fs-ctx__compaction-body">
          {strategy.reasons.map((r, i) => (
            <li key={i} className="fs-ctx__note">{r}</li>
          ))}
        </ul>
      )}
      {strategy.steps.length > 0 && (
        <ol className="fs-prose">
          {strategy.steps.map((step, i) => (
            <li key={i}>{step}</li>
          ))}
        </ol>
      )}
    </details>
  );
}

/**
 * CMP-04: "Contexto usado (n) — por qué" — a compact, collapsed-by-default
 * card listing what the turn's delivered context packets actually put in
 * front of the model (`event: context_receipts`, `src/agent_loop.py`),
 * each row with the short reason the server already wrote and, when its
 * `ref` is a URL, a link to open it.
 *
 * Reads `turn.contextReceipts` defensively (`unknown` cast) rather than off
 * a typed `Turn` field: the live-stream reducer that turns
 * `ChatEvent['context_receipts']` into that field lives in
 * `studio/src/screens/studio/model.ts`, outside this lot's file list
 * (CONTRATO_CMP_W2.md, W2-D) — see the final report's "wiring pendiente"
 * note. Until `model.ts` adds the field this renders nothing, exactly as a
 * server that predates the event already does.
 */
/** Memory changes this turn made (#242): one line with what was learned,
 *  edited or forgotten, linking to Memory → Changes for the undo. */
function MemoryChangesLine({ turn, sessionId }: { turn: Turn; sessionId: string | null }) {
  const changes = turn.memoryChanges;
  if (!changes || changes.length === 0) return null;
  const query = new URLSearchParams({
    t: 'changes',
    ...(sessionId ? { session: sessionId } : {}),
    ...(turn.memoryTurnId ? { turn: turn.memoryTurnId } : {}),
  });
  return (
    <p className="fs-ctx__note" data-testid="memory-changes-line">
      {tn(changes.length, '{n} memory change', '{n} memory changes')}
      {': '}
      {changes.slice(0, 3).map((c) => c.label).filter(Boolean).join(' · ')}
      {' — '}
      <Link to={`/memory?${query}`}>{t('Undo')}</Link>
    </p>
  );
}

function ContextReceiptCard({ turn }: { turn: Turn }) {
  const receipts = turn.contextReceipts;
  if (!receipts || receipts.length === 0) return null;
  return (
    <details className="fs-ctx__compaction" data-testid="context-receipts">
      <summary className="fs-sum">{t('Context used ({n}) — why', { n: receipts.length })}</summary>
      <ul className="fs-ctx__compaction-body">
        {receipts.slice(0, 40).map((r, i) => {
          const href = /^https?:\/\//i.test(r.ref) ? r.ref : '';
          return (
            <li key={`${r.kind}:${r.ref}:${i}`} className="fs-ctx__note">
              {r.why || r.source}
              {' — '}
              {href ? (
                <a className="fs-link" href={href} target="_blank" rel="noreferrer">
                  {t('Open source')}
                </a>
              ) : (
                <code>{r.ref}</code>
              )}
              {r.sha256 && (
                <span className="fs-ctx__note" data-testid="context-receipt-version">
                  {' · '}
                  {r.revision ? `${t('version')} ${r.revision} · ` : `${t('unversioned')} · `}
                  <code>{r.sha256.slice(0, 8)}</code>
                </span>
              )}
            </li>
          );
        })}
      </ul>
    </details>
  );
}

/** F3 (CONTRATO_CABLES2): a condensed-range summary row (`role === 'system'`,
 *  `metadata.condensed`) — a compact card, never rendered through
 *  `AssistantTurn`'s full machinery (it has no steps, no metrics, nothing
 *  streaming). "Expand" is the only action: it hands the range back exactly
 *  as it was, byte-for-byte (`POST .../condense/{index}/expand`). */
function CondensedTurn({
  turn,
  onExpand,
  busy,
}: {
  turn: Turn;
  onExpand?: () => void;
  busy: boolean;
}) {
  const info = turn.condensed;
  const body = turn.text.replace(/^\[Condensed:[^\n]*\]\n?/, '');
  const heading = info
    ? tn(info.count, 'Summary of {n} turn ({a}–{b})', 'Summary of {n} turns ({a}–{b})', { n: info.count, a: info.from + 1, b: info.to + 1 })
    : t('Condensed turns');
  return (
    <article className="fs-turn fs-turn--condensed" data-nav-id={turn.id} data-testid="turn-condensed">
      <span className="fs-turn__node" aria-hidden="true" />
      <div className="fs-turn__body">
        <details className="fs-condensed">
          <summary className="fs-condensed__heading">{heading}</summary>
          <div className="fs-condensed__body">
            <Rich text={body} />
          </div>
        </details>
        {onExpand && !busy && (
          <div className="fs-turn__foot">
            <span className="fs-turn__actions" data-testid="turn-actions">
              <Button variant="ghost" size="sm" icon={Expand} label={t('Expand the original turns')} onClick={onExpand} testId="turn-expand" />
            </span>
          </div>
        )}
      </div>
    </article>
  );
}

/** A summary of earlier messages that are still in the chat (`turn.folded`):
 *  the model reads it instead of them, and the person opens it to read them
 *  right below, with everything a message can do. Taking the summary out gives
 *  them back to the model. */
function FoldedTurn({ turn, open, onToggle, onRemove }: { turn: Turn; open: boolean; onToggle?: () => void; onRemove?: () => void }) {
  const count = turn.folded?.count ?? 0;
  const body = turn.text.replace(/^\[(Conversation summary|Condensed:)[^\]]*\]\s*/, '');
  return (
    <article className="fs-turn fs-turn--condensed" data-nav-id={turn.id} data-testid="turn-folded">
      <span className="fs-turn__node" aria-hidden="true" />
      <div className="fs-turn__body">
        <div className="fs-folded__row">
          <button type="button" className="fs-folded__heading" aria-expanded={open} onClick={onToggle} disabled={!onToggle} data-testid="turn-folded-toggle">
            <ChevronRight size={14} aria-hidden="true" />
            {foldedTitle(count)}
          </button>
          {onRemove && <Button variant="ghost" size="sm" label={t('Take the summary out')} title={t('The model reads the messages again')} onClick={onRemove} testId="turn-folded-remove" />}
        </div>
        <details className="fs-condensed">
          <summary className="fs-condensed__heading">{t('What the model reads instead')}</summary>
          <div className="fs-condensed__body">
            <Rich text={body} />
          </div>
        </details>
      </div>
    </article>
  );
}

/** Checks that stay in sight under the reply; the rest are in the turn's details. */
const LOUD_CHECKS = new Set(['unverified', 'rejected', 'syntax_error', 'tests_failed', 'review_issues', 'target_substituted', 'unknown_tool',
  'ui_smoke_failed', 'completion_gated', 'rewrite_policy', 'canvas_not_met', 'canvas_partial', 'contract_criteria', 'plan_continue_stop']);

function AssistantTurn({
  turn: liveTurn,
  last = false,
  busy,
  enter,
  sessionId,
  onApproval,
  onAnswer,
  onRegenerate,
  onResume,
  onDelete,
  onNotice,
  alternatives,
  onUseVersion,
  onOpenFile: openIn,
  onOpenDoc,
  onOpenEvidence,
  onRerun,
  onFork,
  onExplore,
  onCondense,
  onOpenSourceControl,
  boardKey,
  projectId,
  modeName,
  prompt = '',
}: {
  turn: Turn;
  /** The person's message this turn answers; the agent loop judges language and format against it. */
  prompt?: string;
  /** Last row of the transcript: the one place a session-wide panel shows. */
  last?: boolean;
  busy: boolean;
  /** See `UserTurn`'s doc comment for the same prop. */
  enter?: boolean;
  /** CTX-02: threaded to `Ledger`'s "Qué se compactó". */
  sessionId: string | null;
  onApproval: (decision: Decision) => void;
  onAnswer: (text: string, optionIds?: string[]) => void;
  onRegenerate: () => void;
  onResume?: () => void;
  onDelete: () => void;
  onNotice: TranscriptProps['onNotice'];
  /** Earlier answers to this turn's question, oldest first. */
  alternatives?: AnswerVersion[];
  onUseVersion?: (versionId: string) => void;
  onOpenFile?: TranscriptProps['onOpenFile'];
  onOpenDoc?: TranscriptProps['onOpenDoc'];
  onOpenEvidence?: TranscriptProps['onOpenEvidence'];
  onRerun?: TranscriptProps['onRerun'];
  onFork?: () => void;
  /** B2: "Explorar desde aquí" — bound with this turn's own `historyIndex`
   *  and no `passage`, unlike the floating selection button's call. */
  onExplore?: () => void;
  /** F3: "Condense up to here" — bound with this turn's own `historyIndex`. */
  onCondense?: () => void;
  onOpenSourceControl?: TranscriptProps['onOpenSourceControl'];
  boardKey?: TranscriptProps['boardKey'];
  projectId?: TranscriptProps['projectId'];
  /** CONTRATO_MODOS Lote B: this turn's own `behaviorMode` id, already
   *  resolved to a display name by `Transcript` (the catalog fetch lives up
   *  there, once, not per turn). Undefined for the vast majority of turns —
   *  `metadata.behavior_mode` is only ever stamped for a non-`"default"`
   *  mode. */
  modeName?: string;
}) {
  // PERF-01/UX-05: while streaming, repaint this card at most once per
  // frame — see `useFrameBatched`'s doc comment. A settled turn (most of a
  // long transcript, at any moment) renders straight off the prop, no
  // batching in the way.
  const turn = useFrameBatched(liveTurn, liveTurn.streaming);
  // A talk can change of folder: what a turn read or wrote is in the one it worked in.
  const folder = turn.summary?.workspace;
  const onOpenFile = useMemo(() => openIn && ((path: string) => openIn(path, folder)), [openIn, folder]);
  // CMP-12 (W3-A): "Guardar como receta" on a finished turn's TURN SUMMARY —
  // `POST /api/recipes/from-run/{run_id}` (`adapters/strategy.ts`'s
  // `createRecipeFromRun`). `run_id` here IS the session id: the run log
  // `src/recipes.py::from_run` reads is `DATA_DIR/runs/<session>.jsonl`
  // (`src/agent_runs.py`'s own documented shape, `docs/api/strategy.md`'s
  // "Límites"), so no separate per-turn run id needs threading through —
  // this session's own `sessionId` prop already names the right log.
  const [savingRecipe, setSavingRecipe] = useState(false);
  const saveAsRecipe = async () => {
    if (!sessionId || savingRecipe) return;
    setSavingRecipe(true);
    try {
      const recipe = await createRecipeFromRun(sessionId);
      onNotice(t('Saved as a draft recipe: {id}', { id: recipe.id }));
    } catch (e) {
      onNotice((e as Error).message, 'danger');
    } finally {
      setSavingRecipe(false);
    }
  };
  // The tool call has already run and is in the rail; its fence is leftovers.
  const fences = useFenceRegex();
  const said = citeToolResults(linkifyBoardIds(stripExecutedFences(turn.text, fences), boardKey, projectId), turn.steps);
  // A question is asked once: its card holds it, so the same words and the call that made it are not drawn again.
  const asks = turn.ask && turn.ask.kind !== 'tool_approval' ? turn.ask.question.trim() : '';
  const body = asks && said.trimEnd().endsWith(asks) ? said.trimEnd().slice(0, -asks.length).trimEnd() : said;
  const steps = useMemo(() => (asks && turn.steps[turn.steps.length - 1]?.tool === 'ask_user' ? turn.steps.slice(0, -1) : turn.steps), [asks, turn.steps]);
  // How a step was asked to reason is for the turn's details, not for the answer being written.
  const liveChecks = turn.streaming ? turn.checks.filter((c) => c.status !== 'round_thinking').slice(-3) : [];
  // A11Y-02: grouped, not per-token — see useGroupedStreamAnnouncement above.
  const streamAnnouncement = useGroupedStreamAnnouncement(body, turn.streaming);
  // ‹ 2/3 ›: flip between this answer and the ones a regenerate or an edit
  // replaced. `null` is the current answer (always the last position).
  const [altView, setAltView] = useState<number | null>(null);
  const [details, setDetails] = useState(false);
  const alts = turn.streaming ? [] : (alternatives ?? []);
  const altIndex = altView !== null && altView < alts.length ? altView : null;
  const altTotal = alts.length + 1;
  const altPos = altIndex === null ? altTotal : altIndex + 1;
  const pager = alts.length > 0 && (
    <span className="fs-turn__versions" data-testid="turn-versions">
      <IconButton icon={ChevronLeft} label={t('Previous version')} size="sm" disabled={altPos <= 1}
        onClick={() => setAltView(altPos - 2)} testId="turn-version-prev" />
      <span className="fs-turn__versions-pos" aria-live="polite">{altPos}/{altTotal}</span>
      <IconButton icon={ChevronRight} label={t('Next version')} size="sm" disabled={altPos >= altTotal}
        onClick={() => setAltView(altPos >= altTotal - 1 ? null : altPos)} testId="turn-version-next" />
    </span>
  );
  if (altIndex !== null) {
    const alt = alts[altIndex];
    return (
      <article className="fs-turn fs-turn--assistant" data-nav-id={turn.id} data-testid="turn-assistant" data-version={altPos}>
        <span className="fs-turn__node" aria-hidden="true" />
        <div className="fs-turn__body">
          <p className="fs-turn__version-note" data-testid="turn-version-note">
            {t('Earlier answer {pos} of {total}', { pos: altPos, total: altTotal })}
            {alt.createdAt ? ` · ${new Date(alt.createdAt * 1000).toLocaleString()}` : ''}
            {alt.model ? ` · ${alt.model}` : ''}
          </p>
          {!alt.sameQuestion && alt.question && (
            <p className="fs-turn__version-q">{t('Asked as: {q}', { q: alt.question.slice(0, 280) })}</p>
          )}
          <Rich text={alt.answer} onOpenFile={onOpenFile} onOpenDoc={onOpenDoc} />
          {alt.truncated && <p className="fs-turn__version-q">{t('Shortened here; using this version brings back all of it.')}</p>}
          <div className="fs-turn__foot">
            <span className="fs-turn__foot-left">{pager}</span>
            <span className="fs-turn__actions fs-turn__actions--shown" data-testid="turn-actions">
              <CopyButton text={alt.answer} label={t('Copy reply')} />
              {onUseVersion && !busy && (
                <Button size="sm" label={t('Use this version')} onClick={() => { setAltView(null); onUseVersion(alt.id); }}
                  testId="turn-version-use" />
              )}
            </span>
          </div>
        </div>
      </article>
    );
  }
  /* What a turn leaves behind besides its answer. What asks something of the
     reader (changed files, a check that failed, a context warning) stays under
     the reply; the numbers and the inner workings open from the foot. */
  const warns = Boolean(turn.ledger && turn.ledger.advice.some((item) => item.level === 'warn'));
  const loud = !turn.streaming && Boolean(turn.summary?.mutations.length || turn.summary?.uiVerify === 'missing' || turn.summary?.verification?.outcome === 'unverified'
    || turn.summary?.stopReason === 'complete_unverified' || (turn.summary?.canvasCheck && turn.summary.canvasCheck.overall !== 'met')
    || turn.checks.some((c) => LOUD_CHECKS.has(c.status)));
  const harness = (turn.summary || turn.checks.length > 0) ? (
    <Suspense fallback={null}>
      <Harness mode="final" summary={turn.summary} checks={turn.checks} answer={turn.text} onNotice={onNotice} onOpenFile={onOpenFile} permissionAnswered={Boolean(turn.approval) && !turn.ask} />
    </Suspense>
  ) : null;
  const detailsKey = (
    <button type="button" className="fs-turn__more" aria-expanded={details} data-testid="turn-details-toggle" title={t('Turn details')}
      onClick={() => setDetails(!details)}>
      <ChevronRight size={11} aria-hidden="true" />
      <span className="fs-turn__metrics">
        {(!turn.streaming && turn.metrics && [formatMetrics(turn.metrics), turn.rounds > 1 ? tn(turn.rounds, '{n} round', '{n} rounds') : ''].filter(Boolean).join(' · ')) || t('Turn details')}
      </span>
    </button>
  );
  return (
    <article className="fs-turn fs-turn--assistant" data-enter={enter || undefined} data-last={last || undefined} data-nav-id={turn.id} data-db-id={turn.dbId} data-streaming={turn.streaming || undefined} data-testid="turn-assistant">
      <span className="fs-turn__node" aria-hidden="true" />
      <div className="fs-turn__body">
        {turn.speaker && (
          // A group chat names who speaks: avatar and colour per member.
          <p className="fs-turn__speaker" data-hue={hueIndex(turn.speaker)} data-testid="turn-speaker">
            <span className="fs-avatar" data-hue={hueIndex(turn.speaker)} data-size="sm" aria-hidden="true">{initials(turn.speaker)}</span>
            <span>{turn.speaker}</span>
          </p>
        )}
        {((turn.thoughts && turn.thoughts.length > 0) || steps.length > 0 || turn.thinking) && (
          <ActivityTrail
            steps={steps}
            thoughts={
              turn.thoughts && turn.thoughts.length > 0
                ? turn.thoughts
                : turn.thinking
                  ? [{ id: `${turn.id}-thinking`, text: turn.thinking, seconds: 0, afterStep: -1, live: turn.streaming && !turn.text }]
                  : []
            }
            live={turn.streaming}
            turnId={turn.id}
            sessionId={sessionId}
            sources={turn.sources}
            onOpenFile={onOpenFile}
            onOpenDoc={onOpenDoc}
            onOpenEvidence={onOpenEvidence}
          />
        )}
        {(turn.plan || (turn.streaming && liveChecks.length > 0)) && (
          <Suspense fallback={null}>
            <Harness
              mode="live"
              plan={turn.plan}
              checks={turn.streaming ? liveChecks : []}
              answer={turn.text}
              onNotice={onNotice}
            />
          </Suspense>
        )}
        {turn.planSteps && turn.planSteps.length > 0 && (
          <PlanStepsCard steps={turn.planSteps} revision={turn.planRevision} warnings={turn.planWarnings} />
        )}
        {turn.workers.length > 0 && (
          <Suspense fallback={null}>
            <SubagentBoard workers={turn.workers} live={turn.streaming} onRerun={onRerun ?? (() => undefined)} onNotice={onNotice} />
          </Suspense>
        )}
        {turn.research && !turn.research.done && turn.streaming && <ResearchLine research={turn.research} />}
        {body && <Foldable text={body} active={!turn.streaming}><Rich text={body} onOpenFile={onOpenFile} onOpenDoc={onOpenDoc} sources={turn.sources} /></Foldable>}
        {turn.streaming && body && <span className="fs-studio__cursor" aria-hidden="true" />}
        {turn.streaming && <span className="fs-sr-only" aria-live="polite" data-testid="stream-announcement">{streamAnnouncement}</span>}
        {turn.images.map((url) => (
          <img key={url} className="fs-studio__image" src={url} alt={t('Generated image')} loading="lazy" />
        ))}
        <MiniAppCards steps={turn.steps} />
        <ResponseSources sources={turn.sources} sessionId={sessionId} />
        {!turn.streaming && <MemoryChangesLine turn={turn} sessionId={sessionId} />}
        {asks && !last && <p className="fs-studio__asked" data-testid="studio-question-answered">{asks}</p>}
        {turn.ask && (!asks || last) && <AskCard ask={turn.ask} busy={busy} onApproval={onApproval} onAnswer={onAnswer} />}
        {!turn.ask && turn.approval && <AnsweredCard decision={turn.approval.decision} />}
        {loud && harness}
        {turn.note && (
          <p className="fs-notice" data-tone="warning">
            {turn.note}
          </p>
        )}
        {turn.halted && !turn.streaming && (
          <p className="fs-turn__halted" data-testid="turn-halted" data-state={turn.halted}>
            {turn.halted === 'paused' ? <Pause size={12} aria-hidden="true" /> : <Square size={11} aria-hidden="true" />}
            <span>{turn.halted === 'stopped' ? t('Stopped here') : turn.text ? t('Paused here') : t('Paused before answering')}</span>
            {last && !busy && onResume && <Button size="sm" label={t('Go on')} onClick={onResume} testId="turn-resume" />}
          </p>
        )}
        {last && !busy && blankReply(turn) && (
          <p className="fs-turn__halted" data-testid="turn-blank">
            <span>{t('The model answered nothing')}</span>
            <Button size="sm" label={t('Retry')} onClick={onRegenerate} testId="turn-blank-retry" />
          </p>
        )}
        {/* F1 (CONTRATO_CABLES2): this reply was saved against an earlier
            version of a wire (reference/document/note) it used — a discreet
            line, not an alarm, since nothing is actually wrong: the source
            simply moved on after this was written. Regenerating resends the
            CURRENT block, so the banner clears on its own once the fresh
            reply is saved (`note_wires_used` re-stamps the snapshot). */}
        {!turn.streaming && turn.staleWires && turn.staleWires.length > 0 && (
          <p className="fs-notice" data-tone="warning" data-testid="turn-stale-wire">
            {t('Written against an earlier version of "{names}"', {
              names: turn.staleWires.map((w) => w.label).join(', '),
            })}
            {' '}
            <Button size="sm" label={t('Regenerate with the current version')} onClick={onRegenerate} />
          </p>
        )}
        {turn.uncertain && (
          <p className="fs-notice" data-tone="warning" data-testid="turn-uncertain">
            {t('Uncertain outcome, checking…')}
          </p>
        )}
        {turn.capabilitiesChanged && (
          <p className="fs-notice" data-tone="warning" data-testid="turn-capabilities-changed">
            {t('Switched from {from} to {to}: lost {lost}.', {
              from: turn.capabilitiesChanged.fromModel || t('the previous model'),
              to: turn.capabilitiesChanged.toModel || t('another model'),
              lost: turn.capabilitiesChanged.lost.join(', '),
            })}
          </p>
        )}
        {turn.gitPolicy.length > 0 && (
          <div className="fs-studio__git-policy" data-testid="turn-git-policy">
            {turn.gitPolicy.map((ev, i) => {
              const Icon = ev.action === 'branch' ? GitBranch : ev.action === 'commit' ? GitCommit : UploadCloud;
              const short = (ev.sha ?? '').slice(0, 7);
              const label = !ev.ok
                ? ev.action === 'branch'
                  ? t('Could not switch to a working branch{detail}', { detail: ev.detail ? `: ${ev.detail}` : '' })
                  : ev.action === 'commit'
                    ? t('Could not commit{detail}', { detail: ev.detail ? `: ${ev.detail}` : '' })
                    : t('Could not push{detail}', { detail: ev.detail ? `: ${ev.detail}` : '' })
                : ev.action === 'branch'
                  ? t('Switched to {branch}', { branch: ev.branch ?? '' })
                  : ev.action === 'commit'
                    ? t('Committed {sha} on {branch}', { sha: short, branch: ev.branch ?? '' })
                    : t('Pushed {branch}', { branch: ev.branch ?? '' });
              return onOpenSourceControl ? (
                <button
                  key={i}
                  type="button"
                  className="fs-studio__git-chip"
                  data-ok={ev.ok}
                  data-testid="git-policy-chip"
                  onClick={onOpenSourceControl}
                  title={t('Open Source control')}
                >
                  <Icon size={12} aria-hidden="true" /> {label}
                </button>
              ) : (
                <span key={i} className="fs-studio__git-chip" data-ok={ev.ok} data-testid="git-policy-chip">
                  <Icon size={12} aria-hidden="true" /> {label}
                </span>
              );
            })}
          </div>
        )}
        {turn.error && (() => {
          // UX-08: the taxonomy (`src/contracts/errors.py`, mirrored client-side
          // in errorTaxonomy.ts) instead of raw provider prose — same pattern as
          // Activity.tsx's task-failure card. `turn.errorClass` is authoritative
          // when a decoded event carried it (OBS-03); `friendlyError` also sniffs
          // a JSON-blob `turn.error` for the same field, so a turn from before
          // that plumbing still gets a useful title + action instead of nothing.
          const friendly = turn.errorClass
            ? { ...describeError(turn.errorClass), message: turn.error }
            : friendlyError(turn.error);
          const said = t(friendly.message);
          const words = errorInWords(friendly.message);
          return (
            <div className="fs-turn__error" role="alert" data-testid="turn-error">
              <AlertTriangle size={14} aria-hidden="true" />
              {words
                ? <p>{words}<small>{said}</small></p>
                : <p>{friendly.category && friendly.title !== said && <strong>{friendly.title}. </strong>}{said}</p>}
              {!busy && !turn.streaming && <Button size="sm" icon={RefreshCw} label={friendly.category === 'cancelled' ? t('Resume') : t('Retry')} onClick={onRegenerate} testId="turn-retry" />}
            </div>
          );
        })()}
        {warns && <Ledger ledger={turn.ledger as ContextLedger} sessionId={sessionId} role="assistant" content={turn.text} />}
        {/* The heartbeat, last of all: it sits exactly where the turn's own
            numbers will appear when it finishes. */}
        {turn.streaming && turn.live && (turn.halting || (!(turn.research && !turn.research.done) && !(turn.live.phase === 'tool' && turn.steps.length > 0))) && (
          <LiveLine live={turn.live} contextTokens={turn.ledger?.total} halting={turn.halting}>{detailsKey}</LiveLine>
        )}
        {!turn.streaming && (
          <div className="fs-turn__foot">
            <span className="fs-turn__foot-left">
              {pager}
              {detailsKey}
              {/* CONTRATO_MODOS Lote B: only for a turn that used anything
                  other than "default" (`metadata.behavior_mode`) — the vast
                  majority of turns show neither this chip nor the badge
                  below it. Text, not just an icon/colour (accessibility). */}
              {modeName && (
                <span className="fs-turn__mode" data-testid="turn-mode" title={t('Behaviour mode: {name}', { name: modeName })}>
                  <Theater size={11} aria-hidden="true" /> {modeName}
                </span>
              )}
              {turn.modeCheck && turn.modeCheck.violations.length > 0 && (
                <span
                  className="fs-turn__mode-warning"
                  data-testid="turn-mode-warning"
                  title={violationsLabel(turn.modeCheck)}
                >
                  <AlertTriangle size={11} aria-hidden="true" /> {t('Mode not fully honoured')}
                </span>
              )}
            </span>
            <span className="fs-turn__actions" data-testid="turn-actions">
              {turn.text && <CopyButton text={turn.text} label={t('Copy reply')} />}
              {turn.text && <SpeakButton text={turn.text} sessionId={sessionId} />}
              {turn.dbId && !busy && (
                <>
                  <IconButton icon={RefreshCw} label={t('Regenerate')} size="sm" onClick={onRegenerate} />
                  {onFork && <IconButton icon={GitFork} label={t('Fork from here')} size="sm" onClick={onFork} testId="turn-fork" />}
                  {onExplore && <IconButton icon={GitBranchPlus} label={t('Explore from here')} size="sm" onClick={onExplore} testId="turn-explore" />}
                  {onCondense && <IconButton icon={FoldVertical} label={t('Condense up to here')} size="sm" onClick={onCondense} testId="turn-condense" />}
                  {sessionId && (
                    <IconButton
                      icon={BookmarkPlus}
                      label={t('Save as recipe')}
                      size="sm"
                      disabled={savingRecipe}
                      onClick={() => void saveAsRecipe()}
                      testId="turn-save-recipe"
                    />
                  )}
                  <IconButton icon={Trash2} label={t('Delete message')} size="sm" onClick={onDelete} />
                </>
              )}
            </span>
          </div>
        )}
        {details && (
          <div className="fs-turn__details" data-testid="turn-details">
            <TurnLoop turn={turn} prompt={prompt} />
            <TurnActivity turn={turn} />
            {!loud && !turn.streaming && harness}
            {turn.advice && turn.advice.length > 0 && <AdviceCard advice={turn.advice} />}
            {!turn.streaming && turn.strategy && <StrategyLine strategy={turn.strategy} />}
            {!turn.streaming && <ContextReceiptCard turn={turn} />}
            {turn.ledger && !warns && <Ledger ledger={turn.ledger} sessionId={sessionId} role="assistant" content={turn.text} />}
            {!turn.streaming && !turn.ledger && sessionId && last && <ModelCallsInspector sessionId={sessionId} />}
            {turn.metrics?.execution && <ExecutionTimeline execution={turn.metrics.execution} promptCache={turn.metrics.prompt_cache} prefixCache={turn.metrics.prefix_cache} />}
            {turn.metrics?.toolsOffered && <ToolsOfferedLine offered={turn.metrics.toolsOffered} />}
            {!turn.streaming && sessionId && turn.metrics?.runId && <TurnCostBreakdown sessionId={sessionId} runId={turn.metrics.runId} />}
            {/* WALKTHROUGH.md: after a delivery, record a captioned journey through the finished app with Prospero. */}
            {!turn.streaming && last && turn.text && <WalkthroughButton answer={turn.text} />}
          </div>
        )}
      </div>
    </article>
  );
}

/** A turn that ended with nothing to show for it, not even a reason. */
const blankReply = (turn: Turn) => !turn.streaming && !turn.text.trim() && !turn.thinking && !turn.thoughts.length && !turn.steps.length
  && !turn.workers.length && !turn.images.length && !turn.checks.length && !turn.sources.length
  && !turn.note && !turn.error && !turn.halted && !turn.ask && !turn.approval && !turn.vram && !turn.research && !turn.plan && !turn.uncertain && !turn.debate;

/**
 * What the turn is doing right now, and how fast.
 *
 * A turn between two tool calls emits nothing the transcript drew: the rail
 * showed three finished reads and then silence, which is exactly what a dead
 * turn looks like. This line is the heartbeat — it names the phase, keeps a
 * clock on it, and while the model is decoding it says the speed.
 *
 * The speed is measured here, from the gaps between the chunks that arrive,
 * so it carries a `~`. The server's own figure lands in the footer when the
 * turn ends, and that one is the number of record.
 */
function LiveLine({ live, contextTokens, halting, children }: { live: LiveRate; contextTokens?: number; halting?: boolean; children?: ReactNode }) {
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => tick((n) => n + 1), 500);
    return () => window.clearInterval(timer);
  }, []);
  const decoding = live.phase === 'thinking' || live.phase === 'writing';
  const tps = decoding ? liveTps(live) : null;
  const secs = Math.max(0, Math.floor((Date.now() - live.phaseAt) / 1000));
  const silentFor = Math.max(0, Math.floor((Date.now() - live.lastAt) / 1000));
  const clock = `${String(Math.floor(secs / 60)).padStart(2, '0')}:${String(secs % 60).padStart(2, '0')}`;
  const what =
    halting
      ? live.phase === 'tool' ? t('It stops when this step ends. Esc again cuts it now.') : t('Stopping…')
    : live.phase === 'tool'
      ? live.label || t('Running a tool')
      : live.phase === 'thinking'
        ? t('Thinking')
        : live.phase === 'writing'
          ? t('Writing')
          // A heartbeat proves the run is alive, and residency describes
          // memory. Neither proves this request is currently in prefill.
          : live.label
            ? contextTokens && live.label === t('Model in memory; waiting for output')
              ? t('Model in memory; waiting for output · context: {n} estimated tokens', { n: contextTokens.toLocaleString() })
              : live.label
            : secs >= 8 && contextTokens
              ? t('Waiting for the model · context: {n} estimated tokens', { n: contextTokens.toLocaleString() })
              : t('Waiting for the model');
  return (
    <p className="fs-studio__waiting fs-studio__live" data-phase={live.phase} data-testid="turn-live">
      {live.phase === 'waiting' ? (
        <span className="fs-studio__pulse" aria-hidden="true" />
      ) : (
        // One shape per phase, so the state reads at a glance: dots circling
        // while it thinks, bars while it writes, a ring while a tool runs.
        <span className="fs-orb" data-phase={live.phase} aria-hidden="true" data-testid="turn-orb">
          <i />
          <i />
          <i />
        </span>
      )}
      <span className="fs-studio__live-what" role="status">
        {what}
      </span>
      {tps !== null && (
        <span
          className="fs-studio__clock"
          title={t('Measured here, from the stream. The server gives its own figure when the turn ends.')}
        >
          · ~{tps.toFixed(1)} tok/s
        </span>
      )}
      <span className="fs-studio__clock"> · {clock}</span>
      {silentFor >= 20 && (
        <span className="fs-studio__clock" data-stale="true">
          {' '}· {t('No server signal for {n}s', { n: silentFor })}
        </span>
      )}
      {children}
    </p>
  );
}

/**
 * RES-01: the schema's coverage as of the latest `analyzing` event — one
 * line per subquestion, marked pending/thin/covered, so the reader can see
 * which parts of the brief still have nothing behind them without waiting
 * for the final report to find out. Same collapsible-list shape as
 * `PlanStepsCard` above, deliberately: both are "here is the checklist, and
 * where it stands".
 */
function CoverageMap({ coverage }: { coverage: CoverageItem[] }) {
  const covered = coverage.filter((c) => c.status === 'covered').length;
  const insufficient = coverage.filter((c) => c.status === 'insufficient').length;
  const pending = coverage.length - covered - insufficient;
  return (
    <details className="fs-studio__thinking" data-testid="research-coverage">
      <summary className="fs-sum">
        {t('Coverage map')} · {t('{covered} covered, {thin} thin, {pending} pending', { covered, thin: insufficient, pending })}
      </summary>
      <ul style={{ listStyle: 'none', margin: '6px 0 0', padding: 0, display: 'flex', flexDirection: 'column', gap: 4 }}>
        {coverage.map((item, i) => (
          <li key={i} style={{ display: 'flex', alignItems: 'baseline', gap: 6 }}>
            <span aria-hidden="true">{item.status === 'covered' ? '☑' : item.status === 'insufficient' ? '◐' : '☐'}</span>
            <span className="fs-prose">{item.question}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}

/** RES-04: `_final_report_in_parts` (src/deep_research.py) names the part it
 *  is on in its own progress message ("Writing sections 5-8 of 12 (part 2
 *  of 3)") — no separate structured field exists for it, so this reads the
 *  same message `ResearchLine` already shows and turns "part N of M" into a
 *  written/pending count: N-1 parts are already on disk (a part fails only
 *  into a placeholder, never a gap — RES-04's backend half), part N is the
 *  one being written now. `null` on any other phase, or a message shape
 *  this does not recognise — nothing to show, not a guess. */
export function reportPartsProgress(message: string): { written: number; total: number } | null {
  const m = /part (\d+) of (\d+)/i.exec(message);
  if (!m) return null;
  const idx = Number(m[1]);
  const total = Number(m[2]);
  if (!Number.isFinite(idx) || !Number.isFinite(total) || total <= 0) return null;
  return { written: Math.max(0, Math.min(total, idx - 1)), total };
}

/** Deep Research before the answer: the phase, the round and a clock. */
function ResearchLine({ research }: { research: NonNullable<Turn['research']> }) {
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => tick((n) => n + 1), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const secs = Math.max(0, Math.floor((Date.now() - research.startedAt) / 1000));
  const clock = `${String(Math.floor(secs / 60)).padStart(2, '0')}:${String(secs % 60).padStart(2, '0')}`;
  const avg = research.avgDuration ? ` / ~${String(Math.floor(research.avgDuration / 60)).padStart(2, '0')}:${String(Math.round(research.avgDuration % 60)).padStart(2, '0')}` : '';
  const phase: Record<string, string> = {
    probing: t('probing the model'),
    loading_model: t('loading the model into memory'),
    vram_blocked: t('no room in VRAM — waiting for you to choose what to unload'),
    unloading_model: t('unloading models to make room'),
    yielding: t('the default model is stepping aside'),
    planning: t('planning'),
    searching: t('searching'),
    reading: t('reading {n} sources', { n: research.totalSources }),
    analyzing: t('analysing'),
    writing: t('writing the report'),
  };
  // RES-04: "informe vivo" — the only structured signal for it is the part
  // count folded into the writing-phase message itself (see
  // `reportPartsProgress`'s doc comment); nothing to show on any other phase.
  const parts = research.phase === 'writing' ? reportPartsProgress(research.message) : null;
  return (
    <>
      <p className="fs-studio__waiting fs-studio__research" aria-live="polite">
        <Telescope size={13} aria-hidden="true" />
        {t('Deep Research')}
        {research.round ? ` · ${t('round {n}', { n: research.round })}` : ''} · {research.message || phase[research.phase] || research.phase} · <span className="fs-studio__clock">{clock}{avg}</span>
        {parts && (
          <span className="fs-studio__clock" data-testid="research-report-parts">
            {' '}· {t('report: {written}/{total} sections written', { written: parts.written, total: parts.total })}
          </span>
        )}
      </p>
      {research.coverage && research.coverage.length > 0 && <CoverageMap coverage={research.coverage} />}
    </>
  );
}

/** No turn has been measured yet at this height — corrected the moment
 *  each row mounts and reports its real size (`measureElement`); only
 *  changes how many off-screen rows the very first paint guesses at. */
const ESTIMATED_TURN_HEIGHT = 180;

/** A first guess at a turn's rendered height from what it holds. */
function estimateTurnHeight(turn: Turn | undefined): number {
  if (!turn) return ESTIMATED_TURN_HEIGHT;
  const text = turn.text || '';
  const lines = text.split('\n').reduce((sum, line) => sum + Math.max(1, Math.ceil(line.length / 95)), 0);
  const steps = Array.isArray(turn.steps) ? turn.steps.length : 0;
  const attachments = Array.isArray(turn.attachments) ? turn.attachments.length : 0;
  const base = turn.role === 'user' ? 70 : 110;
  return Math.min(6000, base + lines * 22 + Math.min(steps, 12) * 30 + attachments * 90);
}
/** Same "close enough to the bottom" reading as Studio.tsx's own
 *  pinned-scroll effect (`pinnedRef`, a fichero ajeno to this lote), so the
 *  back-to-bottom button and the auto-scroll agree on what "at the bottom"
 *  means without the two files sharing state. */
const BOTTOM_THRESHOLD = 80;

/** The earlier answers of the assistant turn at `index`: those of the user
 *  question just before it, by that question's history index. */
function versionsFor(turns: Turn[], index: number, map: Record<string, AnswerVersion[]>): AnswerVersion[] | undefined {
  for (let i = index - 1; i >= 0; i--) {
    if (turns[i].role === 'user') {
      const h = turns[i].historyIndex;
      return h === undefined ? undefined : map[String(h)];
    }
    if (turns[i].role === 'assistant') return undefined;
  }
  return undefined;
}

type RowActs = Omit<TranscriptHandlers, 'onQuote'> & { redoFrom: (index: number) => void };

function promptBefore(turns: Turn[], at: number): string {
  for (let i = at - 1; i >= 0; i--) if (turns[i]?.role === 'user') return turns[i].text;
  return '';
}

/**
 * One row. It draws again only when its own turn changes: while a reply is
 * being written, every delta makes a new `turns` array, and the fifteen other
 * rows on screen have nothing to do with it.
 */
const TurnRow = memo(function TurnRow({ turn, index, last, prompt, busy, enter, sessionId, alternatives, modeNames, boardKey, projectId, acts, foldOpen, onToggleFold }: {
  turn: Turn; index: number; last: boolean; prompt: string; busy: boolean; enter: boolean; sessionId: string | null;
  alternatives?: AnswerVersion[]; modeNames: Map<string, string>; boardKey?: string; projectId?: string; acts: RowActs;
  foldOpen: boolean; onToggleFold?: (id: string) => void;
}) {
  const drawAssistant = (reply: Turn, lastReply: boolean) => (
    <AssistantTurn
      turn={reply}
      prompt={prompt}
      last={lastReply}
      busy={busy}
      enter={enter}
      sessionId={sessionId}
      onApproval={(decision) => acts.onApproval(reply, decision)}
      onAnswer={(text, optionIds) => acts.onAnswer(reply, text, optionIds)}
      onRegenerate={() => acts.redoFrom(index)}
      onResume={acts.onResume}
      onDelete={() => acts.onDelete(reply)}
      onNotice={acts.onNotice}
      alternatives={alternatives}
      onUseVersion={acts.onUseVersion}
      onOpenFile={acts.onOpenFile}
      onOpenDoc={acts.onOpenDoc}
      onOpenEvidence={acts.onOpenEvidence}
      onRerun={acts.onRerun}
      onFork={acts.onFork ? () => acts.onFork?.(reply) : undefined}
      onExplore={acts.onExplore ? () => acts.onExplore?.({ historyIndex: reply.historyIndex ?? index }) : undefined}
      onCondense={acts.onCondense ? () => acts.onCondense?.({ historyIndex: reply.historyIndex ?? index }) : undefined}
      onOpenSourceControl={acts.onOpenSourceControl}
      boardKey={boardKey}
      projectId={projectId}
      modeName={reply.behaviorMode ? (modeNames.get(reply.behaviorMode) ?? reply.behaviorMode) : undefined}
    />
  );
  if (turn.role === 'user') {
    return <UserTurn turn={turn} busy={busy} enter={enter} onEdit={acts.onEdit} onRegenerate={acts.onRegenerate} onDelete={acts.onDelete} onOpenFile={acts.onOpenFile}
      boardKey={boardKey} projectId={projectId} onOpenBoardIssue={acts.onOpenBoardIssue} />;
  }
  if (turn.folded) {
    const { id } = turn.folded;
    return <FoldedTurn turn={turn} open={foldOpen} onToggle={onToggleFold ? () => onToggleFold(id) : undefined}
      onRemove={acts.onExpandCondensed && !busy ? () => acts.onExpandCondensed?.(turn.historyIndex ?? index) : undefined} />;
  }
  if (turn.role === 'system') {
    return <CondensedTurn turn={turn} busy={busy} onExpand={acts.onExpandCondensed ? () => acts.onExpandCondensed?.(turn.historyIndex ?? index) : undefined} />;
  }
  if (turn.debate) return <DebatePanel debate={turn.debate} index={index} sessionId={sessionId} renderReply={drawAssistant} />;
  return drawAssistant(turn, last);
});

export const Transcript = memo(function Transcript({ turns, busy, sessionId, onApproval, onAnswer, onEdit, onRegenerate, onDelete, onNotice, answerVersions, onUseVersion, onOpenFile, onOpenDoc, onOpenEvidence, onRerun, onFork, onQuote, onExplore, onCondense, onExpandCondensed, onOpenSourceControl, boardKey, projectId, onOpenBoardIssue, onResume, openFolds, onToggleFold }: TranscriptProps) {
  const quote = useQuoteSelection(onQuote, Boolean(onExplore));

  // CONTRATO_MODOS Lote B: fetched once, read-only — the mode CATALOG is
  // needed only to turn a turn's own `behaviorMode` id (already on the
  // restored turn — model.ts's `restoreFromMetadata`) into a display name.
  const modeLang = useLang();
  const [modeCatalog, setModeCatalog] = useState<BehaviorMode[]>([]);
  useEffect(() => {
    listModes().then((r) => setModeCatalog(r.modes)).catch(() => undefined);
  }, []);
  const modeNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const m of modeCatalog) map.set(m.id, modeLabel(m, modeLang));
    return map;
  }, [modeCatalog, modeLang]);

  // PERF-01/QA-37: Studio.tsx owns the actual scrolling element
  // (`.fs-studio__scroll`) and is off-limits to this lote, so it is found
  // from here instead of threaded down as a prop — this root node is
  // always its direct content, whether loading/hero/empty siblings are
  // present or not (see Studio.tsx's `fs-studio__transcript-stage`).
  const scrollElRef = useRef<HTMLElement | null>(null);
  const [jumpHost, setJumpHost] = useState<HTMLElement | null>(null);
  const setRootRef = useCallback(
    (el: HTMLDivElement | null) => {
      quote.holder.current = el;
      const scroll = el ? el.closest<HTMLElement>('.fs-studio__scroll') : null;
      scrollElRef.current = scroll;
      // Overlay host: the stage around the scrollport. Sticky-inside-turns
      // never worked — the button lived after the virtualized sizer, so it
      // was off-screen whenever the reader had scrolled up.
      setJumpHost(scroll?.parentElement ?? null);
    },
    [quote.holder],
  );

  const rowVirtualizer = useVirtualizer({
    count: turns.length,
    getScrollElement: () => scrollElRef.current,
    // A guess from the turn's own size: a flat 180 px made a long chat's
    // total height wrong by thousands of pixels until every row had been
    // measured, so the scrollbar jumped and «latest» landed mid-chat.
    estimateSize: useCallback((index: number) => estimateTurnHeight(turns[index]), [turns]),
    overscan: 8,
    getItemKey: useCallback((index: number) => turns[index]?.id ?? index, [turns]),
  });

  // Scrolls until the target turn stays put: rows measured on the way change
  // the total height, so a single scrollTo lands short in a long chat.
  const settling = useRef(0);
  const settleOn = useCallback((index: number) => {
    // The last place asked for wins over one still being settled.
    const mine = ++settling.current;
    const el = scrollElRef.current;
    if (!el || turns.length === 0) return;
    const target = Math.max(0, Math.min(turns.length - 1, index));
    const last = target === turns.length - 1;
    // Keep correcting until the position has held for a dozen frames (rows
    // mount and get measured a frame or two after each move), at most ~2 s.
    const started = performance.now();
    let steady = 0;
    let previous = '';
    // The reader takes over the moment they scroll themselves.
    let cancelled = false;
    const stop = () => { cancelled = true; };
    el.addEventListener('wheel', stop, { once: true, passive: true });
    el.addEventListener('touchstart', stop, { once: true, passive: true });
    const step = () => {
      if (cancelled || mine !== settling.current) return;
      if (last) {
        rowVirtualizer.scrollToIndex(target, { align: 'end' });
        el.scrollTop = el.scrollHeight;
      } else {
        rowVirtualizer.scrollToIndex(target, { align: 'start' });
      }
      const now = `${Math.round(el.scrollTop)}:${el.scrollHeight}`;
      steady = now === previous ? steady + 1 : 0;
      previous = now;
      if (steady < 12 && performance.now() - started < 3000) requestAnimationFrame(step);
    };
    step();
  }, [rowVirtualizer, turns.length]);

  // Opening a conversation lands on its last message, however long it is.
  const settledSession = useRef<string | null>(null);
  useEffect(() => {
    const key = sessionId ?? '';
    if (!turns.length || settledSession.current === key || !scrollElRef.current) return;
    settledSession.current = key;
    settleOn(turns.length - 1);
  }, [sessionId, turns.length, settleOn, jumpHost]);

  // MessageNavigator (and anything else) asks for a turn that may not be
  // mounted at all; the virtualizer is the only one that knows where it is.
  useEffect(() => {
    const el = scrollElRef.current;
    if (!el) return;
    const onJump = (event: Event) => {
      const index = (event as CustomEvent<{ index?: number }>).detail?.index;
      if (typeof index === 'number') settleOn(index);
    };
    el.addEventListener(SCROLL_TO_TURN_EVENT, onJump);
    return () => el.removeEventListener(SCROLL_TO_TURN_EVENT, onJump);
  }, [jumpHost, settleOn]);

  // A turn's id enters this set the first render it is seen at all; a LATER
  // render — virtualization mounting it again after a scroll, or a delta
  // updating some other turn — never replays its arrival animation (see
  // `.fs-turn[data-enter]` in studio.css). Updated in an effect, which runs
  // after the render that reads it, so a genuinely new id still reads as new.
  const seenIds = useRef<Set<string>>(new Set());
  useEffect(() => {
    for (const turn of turns) seenIds.current.add(turn.id);
  }, [turns]);

  // The "new messages" button: independent of Studio.tsx's own `pinnedRef`
  // (which drives the actual auto-scroll and is a fichero ajeno), reading
  // the same element and the same threshold so the two never disagree about
  // what "at the bottom" means.
  const [pastBottom, setPastBottom] = useState(false);
  useEffect(() => {
    const el = scrollElRef.current;
    if (!el) return;
    const check = () => setPastBottom(el.scrollHeight - el.scrollTop - el.clientHeight >= BOTTOM_THRESHOLD);
    check();
    el.addEventListener('scroll', check, { passive: true });
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(check) : null;
    ro?.observe(el);
    if (el.firstElementChild) ro?.observe(el.firstElementChild);
    return () => {
      el.removeEventListener('scroll', check);
      ro?.disconnect();
    };
  }, [jumpHost, turns.length]);

  // What the transcript held when the reader left the bottom. The pill only
  // says "New messages" once something actually arrived after that;
  // unfolding a long tool card or scrolling up to reread also leaves the
  // bottom, and calling that "new messages" announced messages nobody sent.
  // Opening a summary brings old messages, not new ones.
  const mark = transcriptMark(turns.some((turn) => turn.foldedInto) ? turns.filter((turn) => !turn.foldedInto) : turns);
  const markRef = useRef(mark);
  useEffect(() => {
    markRef.current = mark;
  }, [mark]);
  const [leftAtMark, setLeftAtMark] = useState<string | null>(null);
  useEffect(() => {
    setLeftAtMark(pastBottom ? markRef.current : null);
  }, [pastBottom]);
  const arrived = hasArrivedSince(leftAtMark, mark);

  const items = rowVirtualizer.getVirtualItems();

  const turnsNow = useRef(turns);
  turnsNow.current = turns;
  const acts = useMemo<RowActs>(() => ({
    onApproval, onAnswer, onEdit, onDelete, onNotice, onUseVersion, onOpenFile, onOpenDoc, onOpenEvidence, onRerun, onFork, onExplore, onCondense, onExpandCondensed, onOpenSourceControl, onOpenBoardIssue, onRegenerate, onResume,
    // Regenerating a reply means redoing it from the user turn before it.
    redoFrom: (index) => {
      for (let i = index - 1; i >= 0; i--) if (turnsNow.current[i]?.role === 'user') { onRegenerate(turnsNow.current[i]); return; }
    },
  }), [onApproval, onAnswer, onEdit, onDelete, onNotice, onUseVersion, onOpenFile, onOpenDoc, onOpenEvidence, onRerun, onFork, onExplore, onCondense, onExpandCondensed, onOpenSourceControl, onOpenBoardIssue, onRegenerate, onResume]);

  const jumpButton = pastBottom && jumpHost
    ? createPortal(
        <button
          type="button"
          className="fs-studio__back-to-bottom"
          onClick={() => {
            settleOn(turns.length - 1);
            setPastBottom(false);
          }}
          data-testid="turn-back-to-bottom"
          data-arrived={arrived || undefined}
          aria-label={arrived ? t('New messages: jump to the latest') : t('Jump to the latest messages')}
        >
          <ArrowDown size={14} aria-hidden="true" /> {arrived ? t('New messages') : t('Latest messages')}
        </button>,
        jumpHost,
      )
    : null;

  return (
    <div className="fs-studio__turns" ref={setRootRef} style={{ blockSize: rowVirtualizer.getTotalSize() }}>
      {quote.pos && (onQuote || onExplore) && (
        <div
          className="fs-studio__quote"
          role="group"
          aria-label={t('Selection actions')}
          style={{ insetInlineStart: quote.pos.x, insetBlockStart: quote.pos.y }}
        >
          {onQuote && (
            <button
              type="button"
              className="fs-studio__quote-btn"
              onClick={() => {
                onQuote(quote.pos?.text ?? '');
                quote.clear();
                window.getSelection()?.removeAllRanges();
              }}
              data-testid="turn-quote"
            >
              <Quote size={13} aria-hidden="true" /> {t('Quote#text')}
            </button>
          )}
          {onExplore && quote.pos.turnId && (
            <button
              type="button"
              className="fs-studio__quote-btn"
              onClick={() => {
                const turnId = quote.pos?.turnId;
                const passage = quote.pos?.text ?? '';
                const allTurns = turns.flatMap(turn => turn.debate?.replies ?? [turn]);
                const index = allTurns.findIndex((tu) => tu.id === turnId);
                const turn = index === -1 ? undefined : allTurns[index];
                quote.clear();
                window.getSelection()?.removeAllRanges();
                if (turn) onExplore({ historyIndex: turn.historyIndex ?? index, passage });
              }}
              data-testid="explore-selection"
            >
              <GitBranchPlus size={13} aria-hidden="true" /> {t('Explore separately')}
            </button>
          )}
        </div>
      )}
      {items.map((virtualItem) => {
        const { index } = virtualItem;
        const turn = turns[index];
        if (!turn) return null;
        return (
          <div
            key={virtualItem.key}
            ref={rowVirtualizer.measureElement}
            data-index={index}
            className="fs-studio__turn-row"
            data-folded={(turn.foldedInto && openFolds?.has(turn.foldedInto)) || undefined}
            style={{ transform: `translateY(${virtualItem.start}px)` }}
          >
            <TurnRow
              turn={turn}
              index={index}
              last={index === turns.length - 1}
              prompt={turn.role === 'assistant' ? promptBefore(turns, index) : ''}
              busy={busy}
              enter={!seenIds.current.has(turn.id)}
              sessionId={sessionId}
              alternatives={answerVersions ? versionsFor(turns, index, answerVersions) : undefined}
              modeNames={modeNameById}
              boardKey={boardKey}
              projectId={projectId}
              acts={acts}
              foldOpen={Boolean(turn.folded && openFolds?.has(turn.folded.id))}
              onToggleFold={onToggleFold}
            />
          </div>
        );
      })}
      {jumpButton}
    </div>
  );
});
