import { chooseStudioRoute, configuredDefaultRoute } from '../adapters/model-selection';
import { Info, CheckSquare, FileText, FolderKanban, GitBranch, MessageSquare, PanelLeft, PanelRight, Sparkles, Waypoints, X, Table2 } from 'lucide-react';
import {withImageReferences} from '../lib/image-references';
import {MessageNavigator} from './studio/MessageNavigator';
import { Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useReducer, useRef, useState, type ReactNode } from 'react';
import { lazyChunk } from '../shell/lazyChunk';
import { Link, useNavigate, useSearchParams } from 'react-router';
import { Button, Dialog, EmptyState, IconButton, Popover, Skeleton } from '../components';
import { AgentInbox } from './studio/AgentInbox';
import { ConversationObjective } from './studio/ConversationObjective';
import { agentMessageFromMetadata } from '../adapters/agentMailbox';
import {
  createSession,
  listModels,
  listSessions,
  loadHistory,
  loadTurnStatus,
  loadAgentProgress,
  metricsFrom,
  pauseChat,
  pendingOutboxFor,
  settleLandedOutbox,
  newClientId,
  resumeTurn,
  steerChat,
  streamFailureMessage,
  sendTurn,
  stopChat,
  STOP_CHAT_ABORT,
  type ChatActivity,
  type ChatSession,
  type Delegation,
  type DelegationTask,
  type ModelRoute,
  routeForSession,
} from '../adapters/chat';
import { ApiError } from '../adapters/api';
import { acknowledgeQueuedSend, claimQueuedSends } from '../adapters/runReport';
import { getSessionExecutionDefaults, resolveExecutionAutonomy, listProjects, type Project, type ExecutionDefaults, type SessionExecutionDefaults } from '../adapters/projects';
import { createDoc } from '../adapters/documents';
import type { EvidenceRef } from '../adapters/evidence';
import {
  attachmentsFromMetadata,
  getRagActive,
  getWorkspace,
  pickNative,
  rememberRule,
  setRagActive,
  setWorkspace as persistWorkspace,
  uploadFiles,
  vetWorkspace,
  parseThinkMode,
  readThinkMode,
  getReasoningLevels,
  getSessionReasoningPreference,
  readThinkEffort,
  setSessionReasoningPreference,
  writeThinkEffort,
  readThinkingOn,
  writeThinkingOn,
  thinkModeLabel,
  writeThinkMode,
  type Attachment,
  type GenOverrides,
  type ReasoningLevels,
  type ThinkMode,
} from '../adapters/composer';
import {
  archiveSession,
  autoSortSessions,
  compactSession,
  deleteMessages,
  deleteSession,
  editMessage,
  downloadExport,
  downloadExportZip,
  forkSession,
  listVersions,
  renameSession,
  restoreVersion,
  listAlternatives,
  type AnswerVersion,
  setSessionImportant,
  truncateSession,
  type ExportFormat,
  EXPORT_FORMATS,
} from '../adapters/sessions';
import { loadSessionDraft, saveSessionDraft } from '../adapters/session-draft';
import { relativeTime } from '../adapters/home';
import { getKeybinds, getSettings, KEYBIND_LABELS, matchesCombo } from '../adapters/settings';
import { listCheckpoints } from '../adapters/workspace';
import { addMemory, deleteMemory, listMemories } from '../adapters/memory';
import { createNote, deleteNote } from '../adapters/notes';
import { getSummary } from '../adapters/board';
import { startTour } from '../shell/store';
import { refreshActivity, sessionActivity, useChatActivity } from '../shell/activity';
import {
  createExternalFollowGate,
  mayApplyExternalFollow,
  planExternalFollowTransition,
  type ExternalFollowMark,
} from './studio/externalFollow';
import { TOURS, resetTours, seenTours } from '../lib/tours';
import { getTheme as getMode, setTheme as setMode, type ThemeChoice } from '../shell/theme';
import { applyThemeEvent, clearHighlights, emailReplyRoute, highlight, PANEL_ROUTES } from '../shell/uiEvents';
import type { UiEvent } from '../adapters/uiEvent';
import { StudioStart } from './Home';
import { ModelPicker } from './ModelPicker';
import { PresetPicker } from './PresetPicker';
import { ChatToolsMenu, ChatToolWorkspace, chatWorkspace, type ChatWorkspace } from './studio/ChatTools';
import { toolHref } from '../shell/toolPlacement';
import { navHidden, setNavHidden } from '../shell/navSize';
import { flipNav } from '../shell/navToggle';
import { delegationLabel, genFromArgs, helpMarkdown, parseCommand, parseDelegation, resolveCommand } from './studio/commands';
import * as cmd from '../adapters/commands';
import { pendingShellCommand, shellApproval, shellCommand, type ShellResult } from '../adapters/shell-command';
import { egg as makeEgg, type Egg as EggData, type EggKind } from '../lib/fun';
import { Egg } from './studio/Egg';
import { Rich, RichReply } from './rich';
import { knownGroupParents, listGroups, speakerName, stripGroupPrefix, type GroupState } from '../adapters/group';
import { useGroupConversation } from './group/useGroupConversation';
import { shortHandle } from './group/room-model';
import { StudioGroupControls } from './group/StudioGroupControls';
import { acknowledgeCoordinationAttempt, coordinationAttempt } from '../components/coordinationNavigation';
import { Composition, nextText, type TextUpdate } from '../lib/composition';
import { Composer, type Knobs } from './studio/Composer';
import { QUEUE_CHANGED, Queued } from './studio/Queued';
import { CoordinationStatus } from './studio/CoordinationStatus';
  import { apply, beginApproval, blankTurn, cleanUserText, closeApproval, restoreFromMetadata, restoreTerminalStatus, appendSteer, SCROLL_TO_TURN_EVENT, shownTurns, summariesOver, type Turn } from './studio/model';
import { useChatPanel } from './studio/useChatPanel';
import { besideAction } from './studio/output-files';
import { autoOpenEnabled, isWideTab } from './studio/panel';
import { LINE_BACK, lineIsOff } from '../shell/useLine';
import { createBoard, createSheet, listBoards, listSheets, onSurfaceEvent, useSurfaceEvents } from '../adapters/surfaces';
import { openReview as openAnnotationReview, openTarget as openAnnotationTarget, planTitle, type AnnotateTarget } from '../adapters/annotations';
import { listApps as listDockApps, openApp as openDockApp, setSel as setDockSel, useAppDockEvents } from '../adapters/appDock';
import { needWhileHidden } from '../adapters/liveEvents';
import { AppWindow, Cpu, PenTool, Bot } from 'lucide-react';
import { ThreadAgentPanel, useThreadAgent } from './studio/ThreadAgent';
import ChatTeam from './studio/ChatTeam';
import { SessionsPane } from './studio/SessionsPane';
import { AskCard, Transcript, type Decision, type TranscriptHandlers } from './studio/Transcript';
import { ModelAway } from './studio/ModelAway';
import { WhereYouWere, useChatPlace } from './studio/WhereYouWere';
import { useSteady } from '../lib/steady';
import SideThreadsPanel from './studio/SideThreadsPanel';
import ExploreDialog, { type ExploreAnchor } from './studio/ExploreDialog';
import CondenseDialog from './studio/CondenseDialog';
import { getStaleTurns } from '../adapters/sideThreads';
import { expandCondensed } from '../adapters/condense';
import { VramAdmissionDialog } from './VramAdmissionDialog';
import { Vitals } from './studio/Vitals';
import { SparkVitals } from './studio/SparkVitals';
import './projects.css';
import './home.css';
import './studio.css';
import { locale, t, tn, useLang } from '../i18n';
import { useDisplay } from '../shell/display';
import { usePlatform } from '../shell/platform';
import { useProposals } from './beside/ProposalPane';
import { getSessionMode, listModes, modeLabel, resolveModeCommand, setSessionMode, type BehaviorMode } from '../adapters/behaviorModes';
import { getChatMode, parseChatModeWord, setChatMode, type ChatMode } from '../adapters/chatMode';
import ChatModeChip from './studio/ChatModeChip';
import { QuickQuestion } from './studio/QuickQuestion';

/* Rare, and the eager bundle has a budget: the folder picker and the side
   panel (browser frames, document editor, file viewer) arrive when opened. */
const WorkspaceDialog = lazyChunk(() => import('./studio/WorkspaceDialog'));
const SidePanel = lazyChunk(() => import('./studio/SidePanel'));
/* CMP-01-layout (W2-A2): the "review" layout's fourth column. W2-A1 owns
   this component (docs/adaptations/decisions/CMP-01.md); it is a named
   export, not default, so it is wrapped here rather than imported directly. */
const ReviewPane = lazyChunk(() => import('./documents/ReviewPane').then((m) => ({ default: m.ReviewPane })));
// Lote 50 (BENCH-03 wiring): only fetched once a tool card's "ver evidencia"
// button is actually clicked — same rare-on-demand posture as the two above.
const EvidenceInspector = lazyChunk(() => import('./Evidence'));
import {selectionImage,selectionPrompt} from './studio/FrameSelection';
import ProjectVisualReferences from './studio/ProjectVisualReferences';
import StyleLab from './studio/StyleLab';
import LocalVideo from './studio/LocalVideo';
const VoicePanel = lazyChunk(() => import('../voice/VoicePanel'));

/* The speech adapter (TTS/STT with browser fallbacks) loads on first use. */
const speak = (text: string, options: import('../adapters/speech').ReadSpeechOptions) =>
  import('../adapters/speech').then((m) => m.speak(text, options));
const stopSpeaking = () => void import('../adapters/speech').then((m) => m.stopSpeaking());

const ROUTE_KEY = 'faustus_studio_route';
/** The remembered model, but only when a person picked it: entries written
 *  before `picked` existed came from whatever conversation was open last and
 *  are ignored, so every device falls back to the server default. */
function pickedRouteId(): string | null {
  const stored = readJson<{ id?: string | null; picked?: boolean }>(ROUTE_KEY, {});
  return stored.picked && stored.id ? stored.id : null;
}
const KNOBS_KEY = 'faustus_studio_knobs';
const EXECUTION_KEY = 'faustus_studio_execution:';
const GEN_KEY = 'faustus_studio_gen';
const PRESET_KEY = 'faustus_studio_preset';
const PANE_KEY = 'faustus_studio_pane';
/* CMP-01-layout (W2-A2): one of three pure presentations of the same
   conversation/panel state — never a second copy of the session, the
   document or a draft (see readLayoutFor/writeLayoutFor below and
   `setLayout`: neither touches sessionId, doc.id or any adapter save). */
type StudioLayout = 'conversation' | 'document' | 'review';
/** The conversations opened in this window, as they were when left: coming back is instant. */
const openedBefore = new Map<string, { turns: Turn[]; title: string }>();

const LAYOUT_KEY_PREFIX = 'faustus_studio_layout:';
/* Sessions opened in Nobody mode, deleted when the mode ends or the page
   comes back. NOT the previous interface's key (`ody-incognito-sessions`):
   its sessions.js still runs underneath the pilot and deletes whatever is
   in that list except the session IT has on screen — which is never the
   Studio one. Sharing the key cost a test conversation. */
const INCOGNITO_KEY = 'faustus_studio_incognito';

function incognitoIds(): string[] {
  try {
    const raw = JSON.parse(sessionStorage.getItem(INCOGNITO_KEY) || '[]') as unknown;
    return Array.isArray(raw) ? raw.map(String) : [];
  } catch {
    return [];
  }
}

function rememberIncognito(id: string): void {
  try {
    const ids = incognitoIds();
    if (!ids.includes(id)) sessionStorage.setItem(INCOGNITO_KEY, JSON.stringify([...ids, id]));
  } catch {
    /* private mode */
  }
}

/** Deletes every Nobody-mode session except `keep` (which stays listed
 *  only if it already was one — this never turns a normal session into a
 *  Nobody one). */
function cleanupIncognito(keep: string | null): void {
  const all = incognitoIds();
  const doomed = all.filter((id) => id !== keep);
  try {
    sessionStorage.setItem(INCOGNITO_KEY, JSON.stringify(all.filter((id) => id === keep)));
  } catch {
    /* private mode */
  }
  for (const id of doomed) void deleteSession(id).catch(() => undefined);
}

function readJson<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw ? { ...fallback, ...(JSON.parse(raw) as T) } : fallback;
  } catch {
    return fallback;
  }
}

function writeJson(key: string, value: unknown) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* private mode: the choice simply does not persist */
  }
}

/* CMP-01-layout: one slot per conversation, same "one per id, `new` for a
   fresh chat" shape as the draft/attachment slots below — a layout choice
   made while looking at one conversation must not leak onto another. */
function layoutKeyFor(sessionId: string | null): string {
  return `${LAYOUT_KEY_PREFIX}${sessionId ?? 'new'}`;
}

function readLayoutFor(sessionId: string | null): StudioLayout {
  try {
    const raw = localStorage.getItem(layoutKeyFor(sessionId));
    return raw === 'document' || raw === 'review' ? raw : 'conversation';
  } catch {
    return 'conversation';
  }
}

function writeLayoutFor(sessionId: string | null, layout: StudioLayout): void {
  try {
    // 'conversation' is the default: no slot for it keeps the store from
    // growing with the common case, same convention as the draft slot.
    if (layout === 'conversation') localStorage.removeItem(layoutKeyFor(sessionId));
    else localStorage.setItem(layoutKeyFor(sessionId), layout);
  } catch {
    /* private mode: the choice simply does not persist */
  }
}

/* The unsent text of each conversation, so it survives a visit elsewhere.
   One slot per session id; a chat that has no id yet uses `new`. Empty text
   removes the slot: the store never grows with blank drafts. */
const DRAFT_PREFIX = 'faustus_studio_draft:';

function draftKeyFor(sessionId: string | null): string {
  return `${DRAFT_PREFIX}${sessionId ?? 'new'}`;
}

function readDraftFor(sessionId: string | null): string {
  try {
    return localStorage.getItem(draftKeyFor(sessionId)) ?? '';
  } catch {
    return '';
  }
}

/* UX-01: a companion timestamp per slot, so a server draft arriving from
   another device/browser (src/session_draft.py, below) can be compared
   against what's on screen and only win when it is actually newer —
   "most recent wins" needs something to compare against, and the plain-text
   slot above never had one. */
function draftAtKeyFor(sessionId: string | null): string {
  return `${DRAFT_PREFIX}at:${sessionId ?? 'new'}`;
}

function readDraftUpdatedAtFor(sessionId: string | null): number {
  try {
    const raw = Number(localStorage.getItem(draftAtKeyFor(sessionId)));
    return Number.isFinite(raw) ? raw : 0;
  } catch {
    return 0;
  }
}

/* Which composition the saved text is (lib/composition.ts): a draft read back
   untouched is still the one that was sent without an answer, so its retry
   reuses the same message id. */
function draftIdKeyFor(sessionId: string | null): string {
  return `${DRAFT_PREFIX}id:${sessionId ?? 'new'}`;
}

function readDraftIdFor(sessionId: string | null): string | undefined {
  try {
    return localStorage.getItem(draftIdKeyFor(sessionId)) ?? undefined;
  } catch {
    return undefined;
  }
}

function writeDraftFor(sessionId: string | null, text: string, compositionId?: string) {
  try {
    if (text.trim()) {
      localStorage.setItem(draftKeyFor(sessionId), text);
      localStorage.setItem(draftAtKeyFor(sessionId), String(Date.now()));
    } else {
      localStorage.removeItem(draftKeyFor(sessionId));
      localStorage.removeItem(draftAtKeyFor(sessionId));
    }
    if (text.trim() && compositionId) localStorage.setItem(draftIdKeyFor(sessionId), compositionId);
    else localStorage.removeItem(draftIdKeyFor(sessionId));
  } catch {
    /* private mode: the draft lives only as long as the screen */
  }
}

/* B3 (CONTRATO_EXCURSOS.md): "Explorar aparte" asks its one question BEFORE
   the new excurso session exists, so there is nothing to key a normal
   draft slot on yet. `ExploreDialog` seeds this tab-scoped (never synced to
   the server, unlike the draft above) slot right after `createSideThread`
   resolves and right before navigating to the new session; the effect that
   restores the draft on a session switch consumes and clears it in the same
   breath, so a later visit to that same conversation never sees it again. */
const EXCURSO_DRAFT_PREFIX = 'faustus:excurso-draft:';

function consumeExcursoDraftSeed(sessionId: string | null): string | null {
  if (!sessionId) return null;
  try {
    const key = `${EXCURSO_DRAFT_PREFIX}${sessionId}`;
    const seed = sessionStorage.getItem(key);
    if (seed) sessionStorage.removeItem(key);
    return seed;
  } catch {
    return null; /* private mode: the seed simply does not arrive */
  }
}

/* QA-35 (UX-01/MEDIA-03): the composer's already-uploaded-but-unsent
   attachments, same "one slot per session, empty removes the slot" shape as
   the draft text above — a reload used to bring the text back but drop the
   pictures/files you had already attached to it, which read as data loss
   (docs/spec/v2/MAPA_REUTILIZACION.md's UX-01 gap). Only the small
   {id, name, mime, size, ...} record is kept: the bytes already live on the
   server under `id` (uploadFiles already POSTed them), so this is exactly as
   cheap as the text draft, not a second copy of the file. */
const ATTACHMENTS_PREFIX = 'faustus_studio_draft_attachments:';

function attachmentsKeyFor(sessionId: string | null): string {
  return `${ATTACHMENTS_PREFIX}${sessionId ?? 'new'}`;
}

function readAttachmentsFor(sessionId: string | null): Attachment[] {
  try {
    const raw = localStorage.getItem(attachmentsKeyFor(sessionId));
    const parsed = raw ? (JSON.parse(raw) as unknown) : [];
    return Array.isArray(parsed) ? parsed.filter((a): a is Attachment => Boolean(a && typeof a === 'object' && typeof (a as Attachment).id === 'string')) : [];
  } catch {
    return [];
  }
}

/** `incognito` must be passed explicitly (not read from anywhere) so a
 *  caller can never forget it — Nobody mode's whole point is that nothing
 *  about the conversation, attachments included, outlives the tab. */
function writeAttachmentsFor(sessionId: string | null, attachments: Attachment[], incognito: boolean) {
  try {
    if (incognito) return;
    if (attachments.length) localStorage.setItem(attachmentsKeyFor(sessionId), JSON.stringify(attachments));
    else localStorage.removeItem(attachmentsKeyFor(sessionId));
  } catch {
    /* private mode: attachments live only as long as the screen */
  }
}

/** When this screen was opened: `/uptime` counts from here. */
const OPENED_AT = Date.now();

/** The names `/toggle` and `/toggle` on its own put in the table. */
const SWITCH_LABEL: Record<string, string> = {
  web: 'Web search',
  bash: 'Terminal',
  plan: 'Proposal mode',
  rag: 'Your documents',
  research: 'Deep Research',
  incognito: 'Nobody mode',
};

interface Notice {
  text: string;
  tone: 'info' | 'warning' | 'danger';
  /** A command's answer: Markdown, drawn by the transcript's reader. */
  rich?: boolean;
  /** A hidden command's answer, drawn by `studio/Egg.tsx`. */
  egg?: EggData;
  /** UX-09: the confirmation's own "deshacer" — /note, /reminder, /event. */
  action?: { label: string; onClick: () => void };
  secondaryAction?: { label: string; onClick: () => void };
}

/**
 * Studio (UI-030/031/032).
 *
 * Where the work happens. One transcript, one composer, and the execution
 * rail threaded through every agent turn so the tools the model ran are
 * visible in the reply instead of buried behind a "show details" toggle.
 * This file wires the pieces; the pieces live in ./studio/.
 */
type InterruptedRejoin = {
  sid: string;
  epoch: number;
  visit: number;
  pendingId: string | undefined;
  runId: string | null;
  cursor?: number;
  joined: boolean;
  adoptOnly: boolean;
  activity: ChatActivity;
};

type RejoinOptions = {
  adoptOnly?: boolean;
  runId?: string;
  continuation?: InterruptedRejoin;
};

export function StudioScreen({ groupContext }: { groupContext?: {
  selected: string; onSelect: (id: string) => void; spaceId: string | null; project?: Project;
  ensureSpace?: () => Promise<string>;
  navigation?: ReactNode;
} } = {}) {
  const [params, setParams] = useSearchParams();
  const quickQuestion = params.get('quick') === '1' || Boolean(window.faustusQuick?.isQuick);
  const navigate = useNavigate();
  const groupId = groupContext?.selected || params.get('agora')
    || (params.get('s') && knownGroupParents().has(params.get('s')!) ? params.get('s') : null);
  const groupMode = Boolean(groupContext || groupId);
  const sessionId = groupId || params.get('s');
  const groupConversation = useGroupConversation(groupId);
  const [groups, setGroups] = useState<GroupState[] | null>(null);
  const [groupReload, setGroupReload] = useState(0);
  const [newGroupSignal, setNewGroupSignal] = useState(0);
  const [newGroupSpace, setNewGroupSpace] = useState<string | null>(null);
  const homeSpace = groupContext?.spaceId || newGroupSpace || groupConversation.group?.space_id || 'ecosystem';
  useEffect(() => {
    const controller = new AbortController();
    const read = () => listGroups(controller.signal, groupContext?.spaceId || undefined).then((all) => {
      if (!controller.signal.aborted) setGroups(all.filter((group) => !groupContext?.project || group.projectId === groupContext.project.id
        || Boolean(groupContext.spaceId && group.space_id === groupContext.spaceId)));
    }).catch(() => undefined);
    void read();
    const timer = window.setInterval(read, 5000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [groupContext?.spaceId, groupContext?.project?.id, groupReload]);
  const landedGroup = useRef(false);
  useEffect(() => {
    if (!groupContext || landedGroup.current || groupId || !groups?.length) return;
    landedGroup.current = true;
    groupContext.onSelect(groups[0].parentId);
  }, [groupContext, groupId, groups]);

  const [sessions, setSessions] = useState<ChatSession[] | null>(null);
  const [routes, setRoutes] = useState<ModelRoute[]>([]);
  /** Which models there are is still being asked: a message sent now waits for the answer instead of opening the picker. */
  const [routesPending, setRoutesPending] = useState(true);
  const [routeId, setRouteId] = useState<string | null>(() => pickedRouteId());
  /* Phone-vs-desktop divergence (bug report): with nothing in localStorage
     the fallback used to be "whichever model sorts first" (`routes[0]`),
     which can differ per device/browser and rarely matches the server's
     configured default. Read the same `default_endpoint_id`/`default_model`
     the Settings screen's "Default AI" section writes, and prefer the route
     that matches them before falling back to `routes[0]`. */
  const [serverDefault, setServerDefault] = useState<ModelRoute | null>(null);
  const [defaultLoaded, setDefaultLoaded] = useState(false);
  useEffect(() => {
    let cancelled = false;
    configuredDefaultRoute()
      .then((selected) => {
        if (cancelled) return;
        setServerDefault(selected);
        setDefaultLoaded(true);
      })
      .catch(() => undefined); // A failed read is not permission to select a different model.
    return () => {
      cancelled = true;
    };
  }, []);
  /* The last pick as it was, so a model that has since been removed from its
     endpoint can still be NAMED ("qwen3.5:9b · not installed") instead of
     the composer quietly answering with whatever route comes first. */
  const rememberedRoute = useRef<Partial<ModelRoute>>(readJson<Partial<ModelRoute>>(ROUTE_KEY, {}));
  /* Only a model the person PICKED (the picker, `/model`) is remembered
     across visits. Opening an old conversation moves the composer to that
     conversation's model — it must not silently become the model of the
     next new chat (seen live: one voice session on a small model and every
     new chat on every device came up on it instead of the default). */
  const explicitPick = useRef(false);
  /** A just-opened conversation's model, waiting for the model list to load. */
  const pendingSessionRoute = useRef<{ sessionId: string; model: string; endpointUrl: string } | null>(null);
  const [knobs, setKnobsState] = useState<Knobs>(() => ({
    ...readJson<Knobs>(KNOBS_KEY, { mode: 'agent', web: false, bash: true, plan: false, rag: false, incognito: false, research: false }),
    rag: getRagActive(),
    // Research is one turn's worth of work, never a standing mode.
    research: false,
    // Nobody mode never survives a reload: a fresh page is a normal page.
    incognito: false,
  }));
  const [executionPicks, setExecutionPicks] = useState<ExecutionDefaults>(() => readJson(`${EXECUTION_KEY}${sessionId ?? 'new'}`, {}));
  const [executionProject, setExecutionProject] = useState<(SessionExecutionDefaults & { sid: string }) | null>(null);
  const [executionError, setExecutionError] = useState<{ sid: string; message: string } | null>(null);
  const [executionReload, setExecutionReload] = useState(0);
  const previousExecutionSession = useRef(sessionId);
  useEffect(() => {
    const born = !previousExecutionSession.current && Boolean(sessionId);
    previousExecutionSession.current = sessionId;
    const stored = readJson<ExecutionDefaults>(`${EXECUTION_KEY}${sessionId ?? 'new'}`, {});
    if (born && !Object.keys(stored).length) {
      writeJson(`${EXECUTION_KEY}${sessionId}`, executionPicks);
    } else setExecutionPicks(stored);
    setExecutionProject(null);
    setExecutionError(null);
    if (!sessionId) return;
    const controller = new AbortController();
    getSessionExecutionDefaults(sessionId, controller.signal).then((value) => {
      if (!controller.signal.aborted) setExecutionProject({ ...value, sid: sessionId });
    }).catch(error => {
      if (!controller.signal.aborted) setExecutionError({ sid: sessionId, message: String(error) });
    });
    return () => controller.abort();
  }, [sessionId, executionReload]);
  const executionDefaults = executionProject?.sid === sessionId ? executionProject.defaults : {};
  const effectiveAutonomy = resolveExecutionAutonomy(executionPicks, executionDefaults, knobs.autonomyPreset).effective;
  const executionBlocked = Boolean(sessionId && executionProject?.sid !== sessionId);
  const executionFailed = executionError?.sid === sessionId;
  const executionForSend = useCallback(async (sid: string): Promise<SessionExecutionDefaults> => {
    if (executionProject?.sid === sid) return executionProject;
    try {
      const value = await getSessionExecutionDefaults(sid);
      if (visibleSession.current === sid || freshRef.current === sid) {
        setExecutionProject({ ...value, sid });
        setExecutionError(null);
      }
      return value;
    } catch (error) {
      if (visibleSession.current === sid || freshRef.current === sid) setExecutionError({ sid, message: String(error) });
      throw error;
    }
  }, [executionProject]);
  const pickExecution = useCallback((key: 'autonomy_preset' | 'initial_response_timeout_s', value: string | number | null) => {
    setExecutionPicks(previous => {
      const next = { ...previous };
      if (value === null) delete next[key];
      else Object.assign(next, { [key]: value });
      writeJson(`${EXECUTION_KEY}${sessionId ?? 'new'}`, next);
      return next;
    });
  }, [sessionId]);
  const [preset, setPreset] = useState<{ id: string; name: string } | null>(() => {
    const p = readJson<{ id?: string; name?: string }>(PRESET_KEY, {});
    return p.id && p.name ? { id: p.id, name: p.name } : null;
  });
  const [refreshingModels, setRefreshingModels] = useState(false);
  const [presetSignal, setPresetSignal] = useState(0);
  /* CONTRATO_MODOS Lote B: behaviour modes — see the block right after
   *  `say`/`report` below (it needs both). `modeCatalog` is fetched once;
   *  `sessionModeId` is this session's own EFFECTIVE mode (re-fetched, read
   *  only, whenever `sessionId` changes); `pendingModeId` is a pick made
   *  before any session exists yet, applied by `send()` to the very first
   *  turn and then persisted the moment the new session id is known. */
  const [modeCatalog, setModeCatalog] = useState<{ modes: BehaviorMode[]; default: string }>({ modes: [], default: 'default' });
  const [sessionModeId, setSessionModeIdState] = useState<string | null>(null);
  const [pendingModeId, setPendingModeId] = useState<string | null>(null);
  /* Lean mode pinned per chat (src/chat_mode.py): `chatMode` is this
   *  session's effective mode (read-only fetch whenever `sessionId`
   *  changes); `pendingChatMode` is a pick made before a session exists,
   *  persisted by `send()` before the first turn; `chatModeTouched` marks a
   *  session whose mode was set explicitly so a slower GET never overwrites it. */
  const [chatMode, setChatModeState] = useState<ChatMode | null>(null);
  const [defaultChatMode, setDefaultChatMode] = useState<ChatMode>('normal');
  const [pendingChatMode, setPendingChatMode] = useState<ChatMode | null>(null);
  const chatModeTouched = useRef<string | null>(null);
  /* Commands that need handlers declared further down (fork, tts): the
     handlers are stored here after they exist, and read at call time. */
  const extrasRef = useRef<{ fork: () => void; tts: () => void }>({ fork: () => undefined, tts: () => undefined });
  const [ordinaryTurns, setTurns] = useState<Turn[] | null>(sessionId ? null : []);
  const turns = groupId ? groupConversation.snapshot ? groupConversation.turns : null : ordinaryTurns;
  const [title, setTitle] = useState('');
  // The draft outlives the screen. Leaving to check something in another chat
  // or a project and coming back used to hand you an empty box: the route
  // body remounts per path, and one `useState('')` was all there was. Now the
  // text is kept per conversation (a fresh chat has its own slot) and comes
  // back with it; a sent message clears its slot.
  // `composition` is that text's identity, shared with the Composer: every
  // edit changes its id, so a confirmation clears only what was sent.
  const [composition] = useState(() => new Composition(readDraftFor(sessionId), readDraftIdFor(sessionId)));
  const [draft, setDraftText] = useState(composition.text);
  const setDraft = useCallback((update: TextUpdate) => {
    composition.edit(nextText(update, composition.text));
    setDraftText(composition.text);
  }, [composition]);
  /** The server has the message: empty the box, unless it holds another one. */
  const clearSent = useCallback((sent?: string) => {
    if (sent !== undefined && composition.id === sent) setDraft('');
  }, [composition, setDraft]);
  const draftSession = useRef<string | null>(sessionId);
  const [draftSync, setDraftSync] = useState<{ sessionId: string | null; ready: boolean } | null>(null);
  useEffect(() => {
    draftSession.current = sessionId;
    if (sessionId && freshRef.current === sessionId) {
      // This conversation was just created from this very box. What is in it
      // goes on (the send clears what it sent): reading the new, empty slot
      // here dropped whatever was typed while the conversation was created.
      setDraftText(composition.text);
      setDraftSync({ sessionId, ready: true });
      return;
    }
    let local = readDraftFor(sessionId);
    // B3 (CONTRATO_EXCURSOS.md): a freshly-created excurso's question,
    // seeded by ExploreDialog right before this navigation — takes over the
    // (necessarily empty) local draft for this brand-new session id.
    const excursoSeed = consumeExcursoDraftSeed(sessionId);
    if (excursoSeed) local = excursoSeed;
    composition.load(local, excursoSeed ? undefined : readDraftIdFor(sessionId));
    setDraftText(local);
    const loaded = composition.id;
    setDraftSync({ sessionId, ready: !sessionId || knobs.incognito });
    // UX-01: merge with the server's copy of this draft (src/session_draft.py)
    // — only meaningful for a saved conversation, and never for Nobody mode,
    // whose whole point is that nothing about the chat outlives the tab.
    // "Most recent wins": the server record only overwrites what's on screen
    // when it is actually newer than the last local write.
    if (!sessionId || knobs.incognito) return;
    const localAt = readDraftUpdatedAtFor(sessionId);
    const localAttachmentIds = readAttachmentsFor(sessionId).map((a) => a.id);
    const mySession = sessionId;
    let cancelled = false;
    void loadSessionDraft(mySession).then((remote) => {
      // Stale by the time this resolved (switched sessions again, or Nobody
      // mode turned on meanwhile) — never clobber what's on screen now.
      if (cancelled || draftSession.current !== mySession) return;
      if (remote.updatedAt * 1000 > Math.max(localAt, readDraftUpdatedAtFor(mySession))
          && composition.id === loaded) {
        setDraft(remote.text);
        setAttachments((current) => {
          if (current.length !== localAttachmentIds.length
              || current.some((a, index) => a.id !== localAttachmentIds[index])) return current;
          return remote.attachmentIds.map((id) => current.find((a) => a.id === id)
            ?? attachmentsFromMetadata({ attachments: [id] })[0]);
        });
      }
    }).catch(() => undefined).finally(() => {
      if (!cancelled) setDraftSync({ sessionId: mySession, ready: true });
    }); // no server draft yet, or this session isn't ours — the local copy stands
    return () => { cancelled = true; };
  }, [sessionId, knobs.incognito, composition, setDraft]);
  useEffect(() => {
    // Only once the draft on screen belongs to this session — the swap above
    // runs in this same commit, and writing the previous chat's text under
    // the new chat's key would be exactly the mix-up this avoids.
    if (draftSync?.sessionId !== sessionId) return;
    if (draft !== readDraftFor(sessionId)) writeDraftFor(sessionId, draft, composition.id);
  }, [draft, sessionId, draftSync, composition]);
  const [attachments, setAttachments] = useState<Attachment[]>(() => readAttachmentsFor(sessionId));
  useEffect(() => {
    // Same session-boundary guard as the draft-text effect above: only write
    // once the attachments on screen actually belong to this session (the
    // restore in the history-load effect runs in the same commit as the
    // sessionId change), so a fast switch never writes chat A's pending
    // files under chat B's key.
    if (draftSync?.sessionId !== sessionId) return;
    writeAttachmentsFor(sessionId, attachments, knobs.incognito);
  }, [attachments, sessionId, knobs.incognito, draftSync]);
  useEffect(() => {
    // UX-01: debounced 1s round trip to the server's copy of this draft
    // (src/session_draft.py) — only for a saved conversation, and never for
    // Nobody mode. Same session-boundary guard as the two effects above.
    if (draftSync?.sessionId !== sessionId || !draftSync.ready) return;
    if (!sessionId || knobs.incognito) return;
    const mySession = sessionId;
    const timer = setTimeout(() => {
      void saveSessionDraft(mySession, draft, attachments.map((a) => a.id)).catch(() => undefined);
    }, 1000);
    return () => clearTimeout(timer);
  }, [draft, sessionId, knobs.incognito, attachments, draftSync]);
  const sendingMessage = useRef(false);
  const [preparingMessage, setPreparingMessage] = useState(false);
  const [ordinaryBusy, setBusy] = useState(false);
  const busy = groupId ? groupConversation.busy : ordinaryBusy;
  /* Shared poller for live runs (sidebar dots). Studio itself must watch it
     so an external MCP turn on the already-open conversation rejoins without
     a reload — sessionId does not change, so the history effect alone misses it. */
  const chatActivity = useChatActivity();
  const activitySampleRef = useRef(chatActivity);
  activitySampleRef.current = chatActivity;
  const openSessionLive = sessionActivity(chatActivity, groupId ? null : sessionId);
  const openSessionRow = !groupId && sessionId ? sessions?.find((s) => s.id === sessionId) : undefined;
  const openFollowMark = useMemo<ExternalFollowMark | null>(() => {
    if (groupId || !sessionId) return null;
    return {
      live: openSessionLive != null,
      runId: chatActivity.runs[sessionId] ?? chatActivity.details[sessionId]?.runId ?? '',
      messageCount: openSessionRow?.messageCount ?? 0,
      lastMessageAt: openSessionRow?.lastMessageAt ?? '',
    };
  }, [groupId, sessionId, openSessionLive, chatActivity, openSessionRow]);
  const display = useDisplay();
  const lang = useLang();
  const [loadError, setLoadError] = useState<'gone' | 'failed' | null>(null);
  const [reopen, setReopen] = useState(0);
  const [notice, setNotice] = useState<Notice | null>(null);
  // The VRAM ticket already answered in this screen: its dialog must not
  // come back while the server is still unloading and the turn's event
  // keeps saying `vram_blocked`.
  const [vramAnswered, setVramAnswered] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  // Wide layouts hide the conversations column instead of sliding a drawer
  // (the previous shell's Ctrl+Alt+B); remembered across visits.
  const [paneHidden, setPaneHidden] = useState(() => readJson<{ hidden?: boolean }>(PANE_KEY, {}).hidden === true);
  const [filter, setFilter] = useState('');
  const [workspace, setWorkspaceState] = useState(() => getWorkspace());
  const [wsOpen, setWsOpen] = useState(false);
  const [gen, setGen] = useState<GenOverrides>({});
  // Lot T: this chat's reasoning mode (null = no pick of its own, the
  // `think_mode_default` setting applies) and that global default.
  const [thinkPick, setThinkPick] = useState<ThinkMode | null>(null);
  const [thinkDefault, setThinkDefault] = useState<ThinkMode>('auto');
  const thinkMode: ThinkMode = thinkPick ?? thinkDefault;
  // The model's own reasoning level for this chat (null = follow the mode),
  // and the levels the current model accepts.
  const [effortPick, setEffortPick] = useState<string | null>(null);
  const [reasoningCaps, setReasoningCaps] = useState<ReasoningLevels>({ levels: [] });
  const reasoningLevels = reasoningCaps.levels;
  /** Explicit Thinking on/off when the engine exposes a native toggle; null = Auto (do not send thinking_enabled). */
  const [thinkingOnPick, setThinkingOnPick] = useState<boolean | null>(null);
  const thinkingOn = thinkingOnPick ?? executionDefaults.thinking_enabled ?? null;
  const [modelSignal, setModelSignal] = useState(0);
  const [panel, panelDispatch] = useChatPanel(sessionId,knobs.incognito);
  // App Dock: the agent's app_open opens the App tab; its calls and `changed` reach the framed page.
  useAppDockEvents(sessionId, () => panelDispatch({ type: 'open', tab: 'app' }));
  // While it answers, what the agent opens has to find this window, also with nobody looking at it.
  const answering = useRef(false); answering.current = busy;
  useEffect(() => needWhileHidden(() => answering.current), []);
  // Whiteboard and spreadsheet: a surface the agent opens or creates shows up in its tab.
  useSurfaceEvents(sessionId, (kind, id, title, focus) => panelDispatch({ type: 'surface', kind, id, title, focus }));
  // Annotate: what the agent opens with annotate_open / review_open shows up in the Annotate tab.
  useEffect(() => onSurfaceEvent(e => {
    if (e.event === 'open' && (e.data as { kind?: string })?.kind === 'anotar') panelDispatch({ type: 'open', tab: 'anotar' });
  }), [panelDispatch]);
  // `?dock=<app>`: the Hoards screen (or a link) asks for an app beside this chat.
  const [paneKeep, setPaneKeep] = useState(false);
  useEffect(() => { if (!(panel.open && isWideTab(panel.tab))) setPaneKeep(false); }, [panel.open, panel.tab]);
  const dockWanted = params.get('dock');
  // Where the model is loaded: beside the chat, with what was written left as it is; in its own window before there is a chat.
  const openPrometheus = async () => {
    try {
      if (sessionId) {
        const snap = await openDockApp(sessionId, 'prometheus');
        setDockSel(sessionId, { appId: snap.app_id || 'prometheus', name: snap.name || 'Prometheus', url: snap.url || '' });
        panelDispatch({ type: 'open', tab: 'app' });
        return;
      }
      const app = (await listDockApps()).apps.find((a) => a.id === 'prometheus');
      if (!app) throw new Error(t('it is not in the Hub'));
      window.open(app.url, '_blank', 'noopener,noreferrer');
    } catch (e) {
      say(t('Could not open {name}: {reason}', { name: 'Prometheus', reason: (e as Error).message }), 'danger');
    }
  };
  useEffect(() => {
    if (!dockWanted) return;
    if (!sessionId) { say(t(dockWanted === 'pick' ? 'Send a first message and the app picker will open beside it.' : 'Send a first message and {name} will open beside it.', { name: dockWanted })); return; }
    if (dockWanted === 'pick') {
      // Just the picker: the App tab opens and the person chooses.
      panelDispatch({ type: 'open', tab: 'app' });
      const next = new URLSearchParams(params); next.delete('dock'); setParams(next, { replace: true });
      return;
    }
    let live = true;
    openDockApp(sessionId, dockWanted)
      .then(snap => {
        if (!live) return;
        setDockSel(sessionId, { appId: snap.app_id || dockWanted, name: snap.name || dockWanted, url: snap.url || '' });
        panelDispatch({ type: 'open', tab: 'app' });
      })
      .catch(e => { if (live) say(t('Could not open {name}: {reason}', { name: dockWanted, reason: (e as Error).message })); })
      .finally(() => { if (live) { const next = new URLSearchParams(params); next.delete('dock'); setParams(next, { replace: true }); } });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dockWanted, sessionId]);
  // A maximised app also puts the app's own sidebar away, and brings it back as it was.
  const navWas = useRef<boolean | null>(null);
  useEffect(() => {
    if (panel.maximized) {
      navWas.current = navHidden();
      if (!navWas.current) setNavHidden(true);
    } else if (navWas.current === false) {
      setNavHidden(false);
      navWas.current = null;
    } else {
      navWas.current = null;
    }
  }, [panel.maximized]);
  // A maximised app leaves the chat as a strip: show its last line.
  useEffect(() => {
    if (!panel.maximized) return;
    requestAnimationFrame(() => { const el = scrollRef.current; if (el) el.scrollTop = el.scrollHeight; });
  }, [panel.maximized]);
  const chatTool = chatWorkspace(params.get('tool'));
  const openChatWorkspace = useCallback((tool: ChatWorkspace | null, projectId?: string) => {
    const next = new URLSearchParams(params);
    if (tool) next.set('tool', tool); else next.delete('tool');
    if (tool === 'context' && projectId) next.set('project', projectId);
    setParams(next);
  }, [params, setParams]);
  // CMP-01-layout (W2-A2): conversation / document / review, per session
  // (see readLayoutFor/writeLayoutFor above), presentation only — the
  // document and the conversation the three arrangements share both stay in
  // `panel`/`turns`; nothing here duplicates them.
  const [layout, setLayoutState] = useState<StudioLayout>(() => readLayoutFor(sessionId));
  useEffect(() => {
    setLayoutState(readLayoutFor(sessionId));
  }, [sessionId]);
  useEffect(() => {
    writeLayoutFor(sessionId, layout);
  }, [sessionId, layout]);
  const setLayout = useCallback(
    (next: StudioLayout) => {
      setLayoutState(next);
      // Same mechanism the header's existing "Source control" chip already
      // uses (panelDispatch({type:'open', tab:'git'})): opens the panel to
      // the doc tab so there is something in the wide column, but touches
      // no session/document/draft and calls no save.
      if (next !== 'conversation') panelDispatch({ type: 'open', tab: 'doc' });
    },
    [panelDispatch],
  );
  const [teamEnabled,setTeamEnabled] = useState(false);
  // Lote 50 (BENCH-03 wiring): the evidence inspector opens as its own
  // lightweight dialog, independent of `panel`'s file/doc tab state machine
  // — a tool card's "ver evidencia" is a quick, read-only lookup, not
  // another side-panel surface competing for the same tab.
  const [evidenceRef, setEvidenceRef] = useState<EvidenceRef | null>(null);

  const controllerRef = useRef<AbortController | null>(null);
  const runEpoch = useRef(0);
  /** Bumped each time a conversation is opened: identifies the visit a draft belongs to. */
  const visitRef = useRef(0);
  /* The run's opaque id, from the header the server answers with. Stop is
     fail-closed: without it, `POST /api/chat/stop` refuses to cancel. */
  const runIdRef = useRef<string | null>(null);
  /* Rejoining a live run is declared further down (it needs patchLast and
     the history loader); the effect that opens a session calls it through
     this ref so the dependency never has to travel up the file. */
  const rejoinRef = useRef<(sid: string, opts?: RejoinOptions) => void>(() => undefined);
  const interruptedRejoinRef = useRef<InterruptedRejoin | null>(null);
  /* Last follow mark for the open session. `undefined` means "first
     observation after a session switch" — history-load owns that rejoin.
     Idle→live / run-id change / session watermark growth is the MCP-external
     case (issue 941). */
  const externalFollowPrevRef = useRef<ExternalFollowMark | undefined>(undefined);
  const externalFollowGateRef = useRef(createExternalFollowGate());
  /* Bumped when a stream controller releases so a deferred external RID
     transition (held while the prior observer drained) can join once. */
  const [externalFollowKick, setExternalFollowKick] = useState(0);
  const bumpExternalFollow = useCallback(() => {
    setExternalFollowKick((n) => n + 1);
  }, []);
  const scrollRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const pinnedRef = useRef(true);
  /* Two handlers a slash command needs that are declared further down: the
     ref keeps the dependency out of runCommand's closure. */
  const laterRef = useRef<{ openSession: (id: string | null) => void; toggleSidebar: () => void }>({
    openSession: () => undefined,
    toggleSidebar: () => undefined,
  });
  const freshRef = useRef<string | null>(null);

  const route = useMemo<ModelRoute | null>(() =>
    chooseStudioRoute(routes, routeId, rememberedRoute.current, serverDefault, defaultLoaded),
    [routes, routeId, serverDefault, defaultLoaded]);
  useEffect(() => {
    const pending = pendingSessionRoute.current;
    if (!pending || routes.length === 0) return;
    pendingSessionRoute.current = null;
    // Only for the conversation still on screen, and never over a pick the
    // user made in the meantime.
    if (pending.sessionId !== sessionId || explicitPick.current) return;
    const hit = routeForSession(routes, pending.model, pending.endpointUrl);
    if (hit) setRouteId(hit.id);
  }, [routes, sessionId]);
  const current = useMemo(() => sessions?.find((s) => s.id === sessionId) ?? null, [sessions, sessionId]);
  const isMobile = usePlatform() === 'mobile';
  /** The head's own place for the keys that belong to the transcript below (search, objective). */
  /** Whose turns are on screen, and whether they are still the ones from the last visit. */
  const turnsOf = useRef<string | null>(null);
  const [catchingUp, setCatchingUp] = useState(false);
  const [headSlot, setHeadSlot] = useState<HTMLElement | null>(null);
  /** On a phone the open panel puts its own key, with all its tabs, in the row of views. */
  const [viewSlot, setViewSlot] = useState<HTMLElement | null>(null);
  const [headSheet, setHeadSheet] = useState<'wires' | 'agent' | 'machines' | null>(null);
  /* Changes the family's apps propose. One born in this conversation opens beside it, once. */
  const proposals = useProposals(false);
  const visibleSession = useRef(sessionId);
  visibleSession.current = sessionId;
  const [voiceSession, setVoiceSession] = useState<string | null>(null);
  useEffect(() => { setVoiceSession(id => id === sessionId ? id : null); }, [sessionId]);

  // A short confirmation goes away by itself; what asks for something, or went wrong, waits.
  useEffect(() => {
    if (!notice || notice.tone !== 'info' || notice.rich || notice.egg || notice.action || notice.secondaryAction || notice.text.length > 90 || notice.text.endsWith('…')) return;
    const timer = window.setTimeout(() => setNotice((now) => (now === notice ? null : now)), 4500);
    return () => window.clearTimeout(timer);
  }, [notice]);
  const say = useCallback((text: string, tone: Notice['tone'] = 'info', action?: Notice['action']) => {
    setNotice({ text, tone, action });
  }, []);
  const startNewGroup = useCallback(() => {
    void (async () => {
      if (groupContext?.ensureSpace && !groupContext.spaceId) setNewGroupSpace(await groupContext.ensureSpace());
      setNewGroupSignal((value) => value + 1);
    })().catch((error: Error) => say(error.message, 'danger'));
  }, [groupContext, say]);
  const restoredGroup = useRef<string | null>(null);
  useEffect(() => {
    const state = groupConversation.group;
    if (!state || restoredGroup.current === state.parentId) return;
    restoredGroup.current = state.parentId;
    const options = state.executionOptions ?? {};
    setKnobsState((previous) => ({...previous, mode: state.executionMode ?? 'agent', incognito: false,
      ...(typeof options.allow_bash === 'boolean' ? {bash: options.allow_bash} : {}),
      ...(typeof options.allow_web_search === 'boolean' ? {web: options.allow_web_search} : {}),
      ...(typeof options.use_rag === 'boolean' ? {rag: options.use_rag} : {}),
      ...(typeof options.plan_mode === 'boolean' ? {plan: options.plan_mode} : {}),
      ...(typeof options.no_memory === 'boolean' ? {noMemory: options.no_memory} : {}),
      ...(typeof options.no_skills === 'boolean' ? {noSkills: options.no_skills} : {}),
      ...(typeof options.input_token_budget === 'number' ? {inputTokenBudget: options.input_token_budget} : {}),
    }));
    if (state.workspace) setWorkspaceState(state.workspace);
    const saved = state.executionOptions?.gen_overrides;
    if (typeof saved === 'string') { try { setGen(JSON.parse(saved)); } catch { /* legacy options */ } }
  }, [groupConversation.group]);

  /** A command's answer, as Markdown. */
  const report = useCallback((markdown: string, tone: Notice['tone'] = 'info', action?: Notice['action']) => {
    setNotice({ text: markdown, tone, rich: true, action });
  }, []);

  /** Runs an adapter call and reports whichever of the two it produces. */
  const reportFrom = useCallback(
    async (work: () => Promise<string>) => {
      try {
        report(await work());
      } catch (error) {
        say((error as Error).message, 'danger');
      }
    },
    [report, say],
  );

  /** `/github labels sync`: the plan waiting for the human's yes (src/github_ops.py). */
  const [ghApproval, setGhApproval] = useState<{ id: string; markdown: string } | null>(null);

  /* CONTRATO_MODOS Lote B: the catalog (every mode this owner can pick,
     "Default" first — src/behavior_modes.py::list_modes's own order) is
     read once; nothing here ever writes it back. */
  useEffect(() => {
    listModes().then(setModeCatalog).catch(() => undefined);
  }, []);
  /* This session's own EFFECTIVE mode — a plain read (GET), never a write:
     the guard this lote's check greps for is about setSessionMode, and this
     effect never calls it. Switching to "New conversation" (sessionId ->
     null) clears both the fetched value and any earlier pending pick, so a
     fresh composer never inherits a stranger's mode. */
  useEffect(() => {
    if (!sessionId) {
      setSessionModeIdState(null);
      setPendingModeId(null);
      return;
    }
    let alive = true;
    getSessionMode(sessionId)
      .then((r) => { if (alive) setSessionModeIdState(r.effective); })
      .catch(() => { if (alive) setSessionModeIdState(null); });
    return () => { alive = false; };
  }, [sessionId]);
  /* Display id: this session's own resolved mode once it has one, else
     whatever was picked before the session existed, else the catalog's own
     global default (so the chip never just says nothing while it waits). */
  const activeModeId = sessionId ? (sessionModeId ?? modeCatalog.default) : (pendingModeId ?? modeCatalog.default);
  /** The ONLY place that ever calls `setSessionMode` from this screen — an
   *  explicit pick (the chip's popover, or `/mode`), never a `useEffect`.
   *  With no session yet this only updates the pending pick; `send()` below
   *  is what turns that into a persisted session mode, the moment there
   *  is a session to persist it to. */
  const pickBehaviorMode = useCallback(
    async (id: string) => {
      if (!sessionId) {
        setPendingModeId(id);
        return;
      }
      setSessionModeIdState(id);
      try {
        await setSessionMode(sessionId, id);
      } catch (error) {
        say(`${t('Could not set the behaviour mode.')} ${(error as Error).message}`, 'danger');
      }
    },
    [sessionId, say],
  );

  useEffect(() => {
    if (!sessionId) {
      setChatModeState(null);
      setPendingChatMode(null);
      return;
    }
    let alive = true;
    getChatMode(sessionId)
      .then((r) => {
        if (!alive) return;
        setDefaultChatMode(r.default);
        if (chatModeTouched.current !== sessionId) setChatModeState(r.mode);
      })
      .catch(() => { if (alive && chatModeTouched.current !== sessionId) setChatModeState(null); });
    return () => { alive = false; };
  }, [sessionId]);
  const activeChatMode: ChatMode = sessionId ? (chatMode ?? defaultChatMode) : (pendingChatMode ?? defaultChatMode);
  /** The ONLY place that writes the chat mode from this screen: an explicit
   *  pick (the chip, or `/mode lean|normal`). With no session yet it only
   *  records the pick; `send()` persists it before the first turn. */
  const pickChatMode = useCallback(
    async (next: ChatMode): Promise<boolean> => {
      if (!sessionId) {
        setPendingChatMode(next);
        return true;
      }
      chatModeTouched.current = sessionId;
      setChatModeState(next);
      try {
        const view = await setChatMode(sessionId, next);
        setChatModeState(view.mode);
        return true;
      } catch (error) {
        say(`${t('Could not set the chat mode.')} ${(error as Error).message}`, 'danger');
        return false;
      }
    },
    [sessionId, say],
  );

  const setKnobs = useCallback(
    (update: (k: Knobs) => Knobs) => {
      const next = update(knobs);
      if (groupMode && next.incognito) {
        say(t('Group conversations keep their shared history. Open a private conversation for Nobody mode.'), 'warning');
        return;
      }
      if (next.rag !== knobs.rag) setRagActive(next.rag);
      if (knobs.incognito && !next.incognito && sessionId && incognitoIds().includes(sessionId)) {
        // Leaving Nobody mode on a Nobody session: that session goes away
        // with the mode, so the screen moves to a fresh conversation.
        navigate('/studio');
      }
      setKnobsState(next);
    },
    [knobs, sessionId, navigate, groupMode, say],
  );

  /* ui_control (adapters/uiEvent.ts): what the agent asked the screen to do
     — a theme, a panel, a toggle, the mode, the model, a reply draft, a
     highlight. The stream loops hold one render's closures for the whole
     turn, so they call the latest handler through this ref. Navigation
     waits for the turn to end, so the reply is not taken off the screen.
     `replay` (a turn picked up after a reload) skips the navigation. */
  const [pendingRoute, setPendingRoute] = useState<string | null>(null);
  useEffect(() => {
    if (busy || !pendingRoute) return;
    setPendingRoute(null);
    navigate(pendingRoute);
  }, [busy, pendingRoute, navigate]);
  const uiEventRef = useRef<(ev: UiEvent, replay: boolean) => void>(() => undefined);
  uiEventRef.current = (ev, replay) => {
    switch (ev.kind) {
      case 'set_theme':
      case 'create_theme': {
        const done = applyThemeEvent(ev);
        if (done) {
          say(done.saved ? t('Theme: {name}', { name: done.name }) : t('Theme: {name} — not kept, your eight saved themes are full', { name: done.name }));
        }
        return;
      }
      case 'toggle': {
        const name = ev.toggleName ?? '';
        const on = ev.state;
        // The app's own sidebar: put away or brought back, once (not again when the turn is replayed).
        if (name === 'sidebar' && typeof on === 'boolean') {
          if (!replay) setNavHidden(!on);
          return;
        }
        if (typeof on !== 'boolean' || !['web', 'bash', 'rag', 'research', 'incognito'].includes(name)) return;
        if (name === 'rag') setRagActive(on);
        if (name === 'incognito' && !on && sessionId && incognitoIds().includes(sessionId)) setPendingRoute('/studio');
        setKnobsState((k) => ({ ...k, [name]: on }));
        return;
      }
      case 'set_mode':
        if (ev.mode === 'agent' || ev.mode === 'chat') {
          const mode = ev.mode;
          setKnobsState((k) => ({ ...k, mode }));
        }
        return;
      case 'switch_model': {
        const want = (ev.model ?? '').toLowerCase();
        if (!want) return;
        const url = (ev.endpointUrl ?? '').replace(/\/+$/, '');
        const sameModel = routes.filter((r) => r.model.toLowerCase() === want);
        const hit = sameModel.find((r) => url && r.endpointUrl.replace(/\/+$/, '') === url) ?? sameModel[0];
        if (!hit) return;
        explicitPick.current = true;
        pendingSessionRoute.current = null;
        setRouteId(hit.id);
        say(t('Model: {name}', { name: hit.model }));
        return;
      }
      case 'open_panel': {
        const to = PANEL_ROUTES[ev.panel ?? ''];
        if (to && !replay) setPendingRoute(to);
        return;
      }
      case 'open_email_reply':
        if (!replay) void emailReplyRoute(ev).then(setPendingRoute);
        return;
      case 'highlight':
        if (ev.selector) highlight(ev.selector, ev.label);
        return;
      case 'clear_highlight':
        clearHighlights();
        return;
      default:
    }
  };

  const setWorkspace = useCallback((path: string) => {
    persistWorkspace(path);
    setWorkspaceState(path);
  }, []);

  /* The project this conversation belongs to (by folder), as projects.js
     resolved it on every session switch: its working folder becomes the
     workspace, and a chip in the header says where you are. A folder chosen
     by hand survives; only the one a project applied gets cleared. */
  const [projects, setProjects] = useState<Project[]>([]);
  useEffect(() => {
    listProjects().then(setProjects).catch(() => setProjects([]));
  }, [sessionId]);
  const project = useMemo(() => groupContext?.project ?? projects.find((item) => item.id === groupConversation.group?.projectId)
    ?? (current?.folder ? projects.find((p) => p.folder === current.folder) ?? null : null), [projects, current, groupContext?.project, groupConversation.group?.projectId]);
  useEffect(() => {
    const AUTO = 'odysseus-project-workspace';
    let applied = '';
    try {
      applied = localStorage.getItem(AUTO) ?? '';
    } catch {
      /* private mode */
    }
    if (project?.workspace) {
      if (getWorkspace() !== project.workspace) setWorkspace(project.workspace);
      try {
        localStorage.setItem(AUTO, project.workspace);
      } catch {
        /* private mode */
      }
      return;
    }
    if (applied && getWorkspace() === applied) setWorkspace('');
    try {
      localStorage.removeItem(AUTO);
    } catch {
      /* private mode */
    }
  }, [project, setWorkspace]);

  /* Lote 94: the project's board key (`FAU`), loaded once per project so
   * `Transcript`'s `FAU-12` chips and `linkIssueIds` can recognize ids
   * without a network round trip on every render. `getSummary` (the same
   * call the compact board panel already makes) is the cheapest endpoint
   * that carries the key -- a dedicated key-only route isn't worth adding.
   * Stale-response guard mirrors the `listProjects`/workspace-sync effects
   * just above: a project switch mid-flight must never let an older
   * project's key land after a newer one. */
  const [boardKey, setBoardKey] = useState<string | undefined>(undefined);
  useEffect(() => {
    if (!project?.id) {
      setBoardKey(undefined);
      return;
    }
    let live = true;
    getSummary(project.id).then((s) => {
      if (live) setBoardKey(s.key);
    }).catch(() => {
      if (live) setBoardKey(undefined);
    });
    return () => {
      live = false;
    };
  }, [project?.id]);

  /* The folder chip opens the OS's own dialog (Explorer on Windows) when the
   * browser runs on the server's machine; the in-page browser is only the
   * fallback for remote browsers or hosts without a display. */
  const [picking, setPicking] = useState(false);
  const pickWorkspace = useCallback(async () => {
    if (picking) return;
    setPicking(true);
    // QA-44 hueco 1: `pickNative` below is async, and `setWsOpen(true)` (the
    // fallback dialog) only runs once it resolves `unavailable` — so the
    // lazy `WorkspaceDialog` chunk (Studio.tsx's own `lazyChunk(() => import(...))`)
    // was never even requested until AFTER that wait, and its `<Suspense
    // fallback={null}>` rendered nothing at all while it loaded. A keyboard
    // user's focus, mid-click on the chip, had nowhere to land for that
    // window and read as "entered the dialog, then bounced back to the
    // chip" once the chunk finally resolved and Radix's own focus trap
    // caught up a beat late. Warming the SAME module cache `lazy` reads from
    // — in parallel with the native attempt, not after it — means that by
    // the time (if) the fallback dialog actually opens, its chunk is
    // already resolved and Suspense never renders the empty fallback at all.
    void import('./studio/WorkspaceDialog');
    try {
      const res = await pickNative('folder', workspace);
      if (res.status === 'ok' && res.path) {
        setWorkspace(res.path);
        say(t('Folder: {path}', { path: res.path }));
      } else if (res.status === 'unavailable') {
        setWsOpen(true);
      } else if (res.detail) {
        say(res.detail, 'warning');
      }
    } catch (err) {
      say(err instanceof Error ? err.message : String(err), 'danger');
    } finally {
      setPicking(false);
    }
  }, [picking, workspace, setWorkspace, say]);

  /* The person's own conversations; what apps opened by themselves is asked for apart, folded in the list
     (SessionsPane). One of those open on screen comes along, or it would have no name, model or folder here. */
  const loadSessions = useCallback(async (signal?: AbortSignal) => {
    const mine = await listSessions(signal, { origin: 'mine' });
    const open = visibleSession.current;
    if (!open || mine.some((s) => s.id === open)) return mine;
    const machine = await listSessions(signal, { origin: 'apps' }).catch(() => []);
    return [...mine, ...machine.filter((s) => s.id === open && s.origin)];
  }, []);
  const refreshSessions = useCallback(() => {
    loadSessions().then(setSessions).catch(() => undefined);
  }, [loadSessions]);

  /* Sessions and models: once. */
  useEffect(() => {
    const controller = new AbortController();
    loadSessions(controller.signal).then(setSessions).catch((e: unknown) => {
      // NOT `setSessions([])`. An empty list is a claim -- "you have no
      // conversations" -- and turning every failure into it told a signed-out
      // user their work was gone. A session that expires while the tab is
      // open (restarting the server is enough) showed "No conversations yet.
      // You start the first one below." and an empty model picker, with
      // nothing anywhere saying the requests were coming back 401.
      if (controller.signal.aborted) return;
      if (e instanceof ApiError && (e.status === 401 || e.status === 403)) {
        say(t('Your session has expired. Sign in again to get your conversations back — nothing has been lost.'),
            'warning', { label: t('Reload'), onClick: () => window.location.reload() });
        return;
      }
      say(t('Could not read your conversations.'), 'danger',
          { label: t('Retry'), onClick: () => window.location.reload() });
    });
    listModels(controller.signal).then(setRoutes).catch(() => { if (!controller.signal.aborted) setRoutes([]); })
      .finally(() => { if (!controller.signal.aborted) setRoutesPending(false); });
    return () => controller.abort();
  }, [loadSessions]);
  // The line is back: what failed without it is asked again, and a message waiting to go out goes.
  useEffect(() => {
    const back = () => {
      setExecutionReload((n) => n + 1);
      void listModels().then(setRoutes).catch(() => undefined);
      void loadSessions().then(setSessions).catch(() => undefined);
    };
    window.addEventListener(LINE_BACK, back);
    return () => window.removeEventListener(LINE_BACK, back);
  }, [loadSessions]);
  useEffect(() => {
    if (sessionId && sessions && !sessions.some((s) => s.id === sessionId)) refreshSessions();
    // Only when another conversation is opened: a brand-new one is not in the list yet and does not need to be.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  /* Per-session generation knobs. A brand-new chat gets its id on the first
   * send: whatever was set before that (`/think on` typed into the empty
   * chat) carries over to the new id instead of being reset to nothing,
   * which used to drop it from every turn after the first. */
  const prevGenSessionRef = useRef<string | null>(sessionId);
  const prevEffortSessionRef = useRef<string | null>(sessionId);
  // A preference read may finish after the user has already changed the
  // selection in this session. Do not let that stale snapshot win locally.
  const effortChoiceRevisionRef = useRef(0);
  const genRef = useRef<GenOverrides>(gen);
  genRef.current = gen;
  const effortPickRef = useRef<string | null>(effortPick);
  effortPickRef.current = effortPick;
  const thinkPickRef = useRef<ThinkMode | null>(thinkPick);
  thinkPickRef.current = thinkPick;
  useEffect(() => {
    const born = !prevGenSessionRef.current && Boolean(sessionId);
    prevGenSessionRef.current = sessionId;
    if (born && sessionId) {
      const stored = readJson<GenOverrides>(`${GEN_KEY}_${sessionId}`, {});
      if (!Object.keys(stored).length && Object.keys(genRef.current).length) {
        writeJson(`${GEN_KEY}_${sessionId}`, genRef.current);
      } else {
        setGen(stored);
      }
      const storedThink = readThinkMode(sessionId);
      if (!storedThink && thinkPickRef.current) writeThinkMode(sessionId, thinkPickRef.current);
      else setThinkPick(storedThink);
      setEffortPick(readThinkEffort(sessionId));
      setThinkingOnPick(readThinkingOn(sessionId));
      return;
    }
    setGen(sessionId ? readJson<GenOverrides>(`${GEN_KEY}_${sessionId}`, {}) : {});
    setThinkPick(readThinkMode(sessionId));
    setEffortPick(readThinkEffort(sessionId));
    setThinkingOnPick(readThinkingOn(sessionId));
  }, [sessionId]);
  // The server is authoritative for a saved session effort. Local storage is
  // only a cache for the composer and for a pick carried into a brand-new
  // session; without this read, reopening a chat silently displayed the
  // project/global level even though the next request inherited the session.
  useEffect(() => {
    const born = !prevEffortSessionRef.current && Boolean(sessionId);
    prevEffortSessionRef.current = sessionId;
    if (!sessionId) {
      setEffortPick(null);
      return;
    }
    const controller = new AbortController();
    if (born) {
      const carried = readThinkEffort(sessionId) ?? effortPickRef.current;
      if (carried) {
        setEffortPick(carried);
        writeThinkEffort(sessionId, carried);
        void setSessionReasoningPreference(sessionId, carried).catch((error) => {
          console.warn('Could not persist the new session reasoning preference', error);
          say(`${t('Could not save the session reasoning preference.')}: ${(error as Error).message}`, 'danger');
        });
        return () => controller.abort();
      }
    }
    const choiceRevision = effortChoiceRevisionRef.current;
    void getSessionReasoningPreference(sessionId, controller.signal).then((preference) => {
      if (controller.signal.aborted || effortChoiceRevisionRef.current !== choiceRevision) return;
      setEffortPick(preference.reasoning_effort);
      writeThinkEffort(sessionId, preference.reasoning_effort);
    }).catch((error) => {
      if (!controller.signal.aborted) {
        console.warn('Could not load the session reasoning preference', error);
      }
    });
    return () => controller.abort();
  }, [sessionId, say, t]);
  useEffect(() => {
    if (sessionId) writeJson(`${GEN_KEY}_${sessionId}`, gen);
  }, [gen, sessionId]);
  // Written where it is picked, not in an effect: an effect would run once
  // with the previous chat's pick against the next chat's id.
  const pickThinkMode = useCallback((mode: ThinkMode) => {
    effortChoiceRevisionRef.current += 1;
    setThinkPick(mode);
    writeThinkMode(sessionId, mode);
    // A mode picked after a level: the mode decides again.
    setEffortPick(null);
    writeThinkEffort(sessionId, null);
    if (sessionId) {
      void setSessionReasoningPreference(sessionId, null).catch((error) => {
        console.warn('Could not clear the session reasoning preference', error);
        say(`${t('Could not save the session reasoning preference.')}: ${(error as Error).message}`, 'danger');
      });
    }
    if (!reasoningCaps.thinking_toggle) return;
    // Keep the Thinking switch coherent with the mode without inventing a third state in the UI:
    // Auto clears the override; Fast forces off; Think/Deep force on.
    if (mode === 'auto') {
      setThinkingOnPick(null);
      writeThinkingOn(sessionId, null);
    } else if (mode === 'fast') {
      setThinkingOnPick(false);
      writeThinkingOn(sessionId, false);
    } else {
      setThinkingOnPick(true);
      writeThinkingOn(sessionId, true);
    }
  }, [sessionId, reasoningCaps.thinking_toggle, say, t]);
  const pickThinkEffort = useCallback((effort: string | null) => {
    effortChoiceRevisionRef.current += 1;
    // Effort never silently re-enables Thinking; it only stores the level.
    setEffortPick(effort);
    writeThinkEffort(sessionId, effort);
    if (sessionId) {
      void setSessionReasoningPreference(sessionId, effort).catch((error) => {
        console.warn('Could not save the session reasoning preference', error);
        say(`${t('Could not save the session reasoning preference.')}: ${(error as Error).message}`, 'danger');
      });
    }
  }, [sessionId, say, t]);
  const pickThinkingOn = useCallback((on: boolean) => {
    setThinkingOnPick(on);
    writeThinkingOn(sessionId, on);
  }, [sessionId]);
  // Levels + thinking caps for the current endpoint/model (reload when either changes).
  useEffect(() => {
    const endpointId = route?.endpointId ?? '';
    const controller = new AbortController();
    setReasoningCaps({ levels: [] });
    if (endpointId) {
      void getReasoningLevels(endpointId, route?.model ?? null, controller.signal).then((r) => {
        if (!controller.signal.aborted) setReasoningCaps(r);
      });
    }
    return () => controller.abort();
  }, [route?.endpointId, route?.model]);
  // A level the current model does not list is not sent. When Thinking is off
  // via the independent switch, effort is kept in storage but not posted.
  const thinkEffort = (() => {
    if (thinkingOn === false) return null;
    const wanted = effortPick ?? executionDefaults.reasoning_effort;
    if (wanted && (wanted === 'none' || reasoningLevels.includes(wanted))) return wanted;
    return null;
  })();
  useEffect(() => {
    let live = true;
    void getSettings()
      .then((s) => { if (live) setThinkDefault(parseThinkMode(s.think_mode_default) ?? 'auto'); })
      .catch(() => { /* Auto stays the default */ });
    return () => { live = false; };
  }, []);
  // What the server ran the latest answered turn with ("Auto · Think").
  const thinkChosen: ThinkMode | null = useMemo(() => {
    for (let i = (turns?.length ?? 0) - 1; i >= 0; i -= 1) {
      const tm = turns?.[i]?.thinkMode;
      if (tm) return tm.mode;
    }
    return null;
  }, [turns]);

  const turnsFromHistory = useCallback(
    async (sid: string, signal?: AbortSignal, opening = false) => {
      // Only opening a conversation may show the copy kept on this device. A
      // re-read replaces what is on screen: with the server gone in the middle
      // of a turn, the older copy took away the question and the answer so far.
      const result = await loadHistory(sid, signal, !opening);
      // A tool approval is stored as its own short assistant message ("Allow
      // this task to continue?") right before the real answer. Reading it
      // back as a bubble of its own is noise; the answer that follows is the
      // turn.
      //
      // F3 (CONTRATO_CABLES2): `historyIndex` here is `m.index` — the SERVER's
      // own history position `loadHistory` already assigned before its own
      // filter ran — never this array's own position. A condensed `system`
      // row (or any future non-contiguous filtering) would otherwise shift
      // every later turn's `historyIndex` off by one, and truncate/fork/
      // explore/condense would all act on the wrong row.
      const kept = result.history
        .map((m) => ({ m, historyIndex: m.index }))
        .filter(({ m }, i, all) => {
          if (m.role !== 'assistant') return true;
          const next = all[i + 1]?.m;
          const text = m.content.trim();
          // …but a message that carries the tool rail is not noise: dropping
          // it threw away every step of the turn that led to the gate, and
          // left the answer looking as if it had come from nowhere. What is
          // noise is the bare question, and that one the turn now renders as
          // an answered permission rather than as prose.
          const hasSteps = Array.isArray((m.metadata as { tool_events?: unknown }).tool_events)
            && ((m.metadata as { tool_events?: unknown[] }).tool_events?.length ?? 0) > 0;
          return !(next && next.role === 'assistant' && text.length < 160 && text.endsWith('?') && !hasSteps);
        });
      const mapped = kept.map(({ m, historyIndex }) => {
        const atts = m.role === 'user' ? attachmentsFromMetadata(m.metadata) : [];
        // #235: a saved user-role row that is really another agent's message (mailbox).
        const agentMsg = m.role === 'user' ? agentMessageFromMetadata(m.metadata) : null;
        const turn = blankTurn(m.role, agentMsg ? agentMsg.body : m.role === 'user' ? cleanUserText(m.content, atts.length > 0) : m.content);
        if (agentMsg) turn.agentMessage = agentMsg;
        turn.historyIndex = historyIndex;
        turn.streaming = false;
        turn.attachments = atts;
        turn.dbId = typeof m.metadata._db_id === 'string' ? m.metadata._db_id : undefined;
        if (typeof m.metadata.folded_into === 'string') turn.foldedInto = m.metadata.folded_into;
        if (m.role === 'user') {
          // A saved steer is a steer, never the reply to a pending send: the
          // two kinds of ids are kept apart by this flag.
          if (m.metadata.steer === true) turn.steer = true;
          const clientId = turn.steer ? m.metadata.client_steer_id : m.metadata.client_message_id;
          if (typeof clientId === 'string' && clientId) turn.clientId = clientId;
        }
        turn.edited = Boolean(m.metadata.edited);
        if (m.role === 'assistant') {
          turn.metrics = metricsFrom(m.metadata);
          return restoreFromMetadata(turn, m.metadata);
        }
        if (m.role === 'system' && typeof m.metadata.fold_id === 'string') {
          turn.folded = { id: m.metadata.fold_id, count: Number(m.metadata.summarized_count) || 1 };
        } else if (m.role === 'system') {
          // F3: `src/condense.py::condense`'s own metadata shape —
          // `range: [start, end]`, both 0-based and inclusive.
          const range = Array.isArray(m.metadata.range) ? (m.metadata.range as unknown[]) : null;
          const from = typeof range?.[0] === 'number' ? (range[0] as number) : historyIndex;
          const to = typeof range?.[1] === 'number' ? (range[1] as number) : historyIndex;
          turn.condensed = { from, to, count: Math.max(1, to - from + 1) };
        }
        return turn;
      });
      const terminal = await loadTurnStatus(sid, signal).catch(() => null);
      return { ...result, turns: restoreTerminalStatus(mapped, sid, terminal) };
    },
    [],
  );

  /** F1 (CONTRATO_CABLES2): fetches `GET .../stale-turns` and patches the
   *  matching turns' `staleWires` in place, by `historyIndex` — best-effort,
   *  silent on failure (the banner simply does not show; nothing else about
   *  the transcript depends on it). Called after the history first loads and
   *  after every turn finishes, so the banner appears/clears without a
   *  manual reload. */
  const refreshStaleWires = useCallback((sid: string) => {
    getStaleTurns(sid)
      .then((map) => {
        setTurns((list) =>
          list?.map((turn) => {
            const hits = turn.historyIndex !== undefined ? map.turns[String(turn.historyIndex)] : undefined;
            const staleWires = hits?.map((h) => ({ wireId: h.wire_id, label: h.label }));
            return staleWires?.length || turn.staleWires?.length
              ? { ...turn, staleWires: staleWires?.length ? staleWires : undefined }
              : turn;
          }) ?? list,
        );
      })
      .catch(() => undefined);
  }, []);

  /* What was on screen when a conversation was last open here shows at once;
     the saved history follows and replaces it. */
  useEffect(() => {
    if (busy || !sessionId || !turns?.length || turnsOf.current !== sessionId) return;
    openedBefore.delete(sessionId);
    openedBefore.set(sessionId, { turns, title });
    if (openedBefore.size > 12) openedBefore.delete(openedBefore.keys().next().value as string);
  }, [turns, title, busy, sessionId]);

  /* History: whenever the session in the URL changes — except the session
     this screen just created for a first message, whose stream is live. */
  useEffect(() => {
    visitRef.current += 1;
    if (groupId) {
      controllerRef.current?.abort(); controllerRef.current = null;
      setAttachments(readAttachmentsFor(sessionId)); setLoadError(null); setNotice(null);
      return;
    }
    if (sessionId && freshRef.current === sessionId) {
      freshRef.current = null;
      turnsOf.current = sessionId;
      return;
    }
    controllerRef.current?.abort();
    controllerRef.current = null;
    setBusy(false);
    setLoadError(null);
    setNotice(null);
    // QA-35: restore this session's pending attachments (mirrors the draft
    // text restore below) instead of unconditionally blanking them — a
    // switch away and back must not silently drop what was already attached.
    setAttachments(readAttachmentsFor(sessionId));
    if (!sessionId) {
      setTurns([]);
      setTitle('');
      // A new conversation starts on the remembered pick, or — when nothing
      // was ever picked here — on the server default; never on whatever the
      // last opened conversation happened to use.
      setRouteId(pickedRouteId());
      return;
    }
    const before = openedBefore.get(sessionId);
    turnsOf.current = sessionId;
    setTurns(before?.turns ?? null);
    if (before) { setTitle(before.title); pinnedRef.current = true; }
    setCatchingUp(Boolean(before));
    const epoch = runEpoch.current;
    const controller = new AbortController();
    turnsFromHistory(sessionId, controller.signal, true)
      .finally(() => { if (!controller.signal.aborted) setCatchingUp(false); })
      .then((result) => {
        if (controller.signal.aborted || visibleSession.current !== sessionId || runEpoch.current !== epoch || controllerRef.current) return;
        setTitle(result.name);
        setTurns(result.turns);
        // A send whose view closed before its response is settled here when
        // the saved history holds its client id.
        settleLandedOutbox(sessionId, result.turns);
        if (!before) pinnedRef.current = true;
        if (result.model) {
          // The model list may still be loading (both requests leave at page
          // load): seen live, a conversation held on the 8081 llama-server
          // opened on "No models", then on the Ollama default — and the next
          // message would have gone to that other model. What cannot be
          // matched now is matched once the list arrives (effect below).
          const hit = routeForSession(routes, result.model, result.endpointUrl);
          if (hit) setRouteId(hit.id);
          else pendingSessionRoute.current = { sessionId, model: result.model, endpointUrl: result.endpointUrl };
        }
        // History is what was SAVED. If the turn is still going, the server
        // still has it: rejoin so the conversation carries on in front of
        // you instead of looking frozen at its last saved line.
        if (!controller.signal.aborted) rejoinRef.current(sessionId);
        // F1: the stale-wire banner needs its own read; best-effort and
        // never blocks the history render above.
        refreshStaleWires(sessionId);
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        const gone = error instanceof ApiError && error.status === 404;
        if (gone) { openedBefore.delete(sessionId); setTurns(null); setTitle(''); }
        if (gone || !before) setLoadError(gone ? 'gone' : 'failed');
      });
    void loadAgentProgress(sessionId, controller.signal).then((todos) => {
      if (controller.signal.aborted || !todos.length) return;
      panelDispatch({ type: 'progress', todos });
    });
    return () => {
      controller.abort();
      // Leaving a conversation drops OUR view of the turn, never the turn:
      // the run is detached and lives on (the lists keep saying so).
      controllerRef.current?.abort();
      controllerRef.current = null;
    };
    // routes is read once at load on purpose: the picker must not jump later.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, groupId, reopen]);

  /* The gallery sends a picture to a conversation: ?image=<url>&name=. */
  useEffect(() => {
    const imageParam = params.get('image');
    if (!imageParam) return;
    const name = params.get('name') || 'image.png';
    const next = new URLSearchParams(params);
    next.delete('image');
    next.delete('name');
    setParams(next, { replace: true });
    void (async () => {
      try {
        const {galleryAttachment} = await import('../lib/gallery-attachment');
        const file = await galleryAttachment(imageParam, name, window.location.origin);
        if (visibleSession.current !== sessionId) return;
        const uploaded = await uploadFiles([file], sessionId);
        if (visibleSession.current !== sessionId) return;
        setAttachments((list) => [...list, ...uploaded]);
        say(t('Image attached'));
      } catch (err) {
        if (visibleSession.current !== sessionId) return;
        say(err instanceof Error ? err.message : String(err), 'danger');
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params]);

  /* Summaries of earlier messages: which ones are open, and what is drawn. */
  const [openFolds, setOpenFolds] = useState<ReadonlySet<string>>(() => new Set());
  const shown = useMemo(() => (turns ? shownTurns(turns, openFolds) : turns), [turns, openFolds]);
  const shownNow = useRef(shown);
  shownNow.current = shown;
  const toggleFold = useCallback((id: string) => {
    pinnedRef.current = false;
    setOpenFolds((open) => {
      const next = new Set(open);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  }, []);
  const revealTurn = useCallback((turn: Turn) => {
    const over = summariesOver(turns ?? [], turn);
    if (over.length) setOpenFolds((open) => new Set([...open, ...over]));
  }, [turns]);

  /* A project's agent activity links to the exact answer: ?m=<message id>. */
  useEffect(() => {
    const m = params.get('m');
    if (!m || !turns || turns.length === 0) return;
    const next = new URLSearchParams(params);
    next.delete('m');
    setParams(next, { replace: true });
    const wanted = turns.find((turn) => turn.dbId === m);
    if (!wanted) return;
    revealTurn(wanted);
    pinnedRef.current = false;
    // It may be under a summary or far from what is mounted: the transcript
    // knows where every row is, and mounts it a frame or two later.
    let tries = 0;
    const look = () => {
      if (tries === 1) {
        const index = shownNow.current?.findIndex((turn) => turn.id === wanted.id) ?? -1;
        if (index >= 0) scrollRef.current?.dispatchEvent(new CustomEvent(SCROLL_TO_TURN_EVENT, { detail: { index } }));
      }
      const el = tries > 1 ? document.querySelector<HTMLElement>(`.fs-turn[data-db-id="${CSS.escape(m)}"]`) : null;
      if (el) {
        el.setAttribute('data-flash', '');
        window.setTimeout(() => el.removeAttribute('data-flash'), 2400);
      } else if (tries++ < 60) requestAnimationFrame(look);
    };
    requestAnimationFrame(look);
  }, [params, setParams, turns, revealTurn]);

  /* The palette's "Buscar conversaciones" lands on the filter. */
  useEffect(() => {
    if (!params.has('buscar')) return;
    const next = new URLSearchParams(params);
    next.delete('buscar');
    setParams(next, { replace: true });
    setDrawerOpen(true);
    requestAnimationFrame(() => searchRef.current?.focus());
  }, [params, setParams]);

  /* The Library opens a document in the side panel: ?doc=<id>. */
  useEffect(() => {
    const docParam = params.get('doc');
    if (!docParam) return;
    panelDispatch({ type: 'doc', doc: { streaming: false, id: docParam, title: '', language: '', content: '', version: 0, suggestions: [] } });
    const next = new URLSearchParams(params);
    next.delete('doc');
    setParams(next, { replace: true });
  }, [params, setParams]);

  /* The Library opens a whiteboard in the side panel: ?pizarra=<id>. */
  useEffect(() => {
    const boardParam = params.get('pizarra');
    const sheetParam = params.get('hoja');
    if (!boardParam && !sheetParam) return;
    if (!sessionId) return;
    if (boardParam) panelDispatch({ type: 'surface', kind: 'pizarra', id: boardParam, title: '', focus: true });
    if (sheetParam) panelDispatch({ type: 'surface', kind: 'hoja', id: sheetParam, title: '', focus: true });
    const next = new URLSearchParams(params);
    next.delete('pizarra');
    next.delete('hoja');
    setParams(next, { replace: true });
  }, [params, setParams, sessionId]);

  /* The project floorplan opens a file in the side panel:
     ?workspace=<folder>&file=<path relative to it>. */
  useEffect(() => {
    const fileParam = params.get('file');
    const wsParam = params.get('workspace');
    if (!fileParam || !wsParam) return;
    panelDispatch({ type: 'file', workspace: wsParam, path: fileParam });
    const next = new URLSearchParams(params);
    next.delete('file');
    next.delete('workspace');
    setParams(next, { replace: true });
  }, [params, setParams, panelDispatch]);

  /* Lote 86: the command palette's "Source control" lands here the same
     way — ?panel=git opens the git tab of the side panel. */
  useEffect(() => {
    if (!params.has('panel')) return;
    const value = params.get('panel');
    const next = new URLSearchParams(params);
    next.delete('panel');
    setParams(next, { replace: true });
    if (value === 'git') panelDispatch({ type: 'open', tab: 'git' });
  }, [params, setParams, panelDispatch]);

  /* Inicio's quick starts arrive with the sentence begun: ?draft=…
     Notas adds &mode=agent&send=1&note=<id>: run it now, in agent mode, and
     link the conversation back to the note ("Resolver con el agente"). */
  const autoSendRef = useRef<{ text: string; noteId: string | null; mode: 'agent' | 'chat' | null } | null>(null);
  useEffect(() => {
    const draftParam = params.get('draft');
    if (draftParam === null) return;
    setDraft(draftParam);
    const mode = params.get('mode');
    if (mode === 'agent' || mode === 'chat') setKnobsState((k) => ({ ...k, mode }));
    if (params.get('send') === '1') autoSendRef.current = { text: draftParam, noteId: params.get('note'), mode: mode === 'agent' || mode === 'chat' ? mode : null };
    const next = new URLSearchParams(params);
    next.delete('draft');
    next.delete('mode');
    next.delete('send');
    next.delete('note');
    setParams(next, { replace: true });
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
    });
  }, [params, setParams]);

  useEffect(() => writeJson(KNOBS_KEY, { ...knobs, incognito: false }), [knobs]);
  useEffect(() => {
    if (!routeId) return;
    if (!explicitPick.current) return;
    explicitPick.current = false;
    const live = routes.find((r) => r.id === routeId);
    if (live) {
      const snapshot = { id: live.id, model: live.model, endpointId: live.endpointId, endpointName: live.endpointName, endpointUrl: live.endpointUrl, kind: live.kind };
      rememberedRoute.current = snapshot;
      writeJson(ROUTE_KEY, { ...snapshot, picked: true });
    } else if (rememberedRoute.current.id !== routeId) {
      writeJson(ROUTE_KEY, { id: routeId, picked: true });
    }
  }, [routeId, routes]);
  useEffect(() => writeJson(PRESET_KEY, preset ?? {}), [preset]);

  /* Nobody mode: its sessions live only while the mode is on. Leaving the
     mode, changing session, or coming back to the page deletes them — the
     current one survives while it is on screen in the mode. */
  useEffect(() => {
    cleanupIncognito(knobs.incognito ? sessionId : null);
  }, [knobs.incognito, sessionId]);

  /* Follow the stream unless the reader scrolled up to look at something. */
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el || !pinnedRef.current || el.querySelector(':scope > .fs-studio-start')) return;
    el.scrollTop = el.scrollHeight;
  }, [turns]);
  // The transcript is virtualized: its height keeps growing for a while
  // after a long chat opens, as rows are measured. Stay at the bottom while
  // that happens, or the chat opens somewhere in the middle.
  const hasTurns = Boolean(turns && turns.length);
  const followTurnCount = turns?.length ?? 0;
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !followTurnCount || typeof ResizeObserver === 'undefined') return;
    const follow = () => { if (pinnedRef.current && !el.querySelector(':scope > .fs-studio-start')) el.scrollTop = el.scrollHeight; };
    const ro = new ResizeObserver(follow);
    ro.observe(el);
    const watch = () => {
      const sizer = el.querySelector('.fs-studio__turns');
      if (sizer) ro.observe(sizer);
      if (el.firstElementChild) ro.observe(el.firstElementChild);
    };
    watch();
    // The sizer can mount a little after the turns arrive (a long chat's
    // history is large): look for it again until it is there.
    const timers = [100, 400, 1000, 2500].map((ms) => window.setTimeout(() => { watch(); follow(); }, ms));
    return () => { timers.forEach((id) => window.clearTimeout(id)); ro.disconnect(); };
  }, [sessionId, followTurnCount]);

  // Only the reader un-pins the view. The virtualizer moves scrollTop itself
  // while it measures rows; reading those moves as "the reader scrolled up"
  // left a long chat stuck tens of thousands of pixels above its end.
  const userScrollAt = useRef(0);
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const mark = () => { userScrollAt.current = Date.now(); };
    const onKey = (event: KeyboardEvent) => {
      if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key)) mark();
    };
    el.addEventListener('wheel', mark, { passive: true });
    el.addEventListener('touchmove', mark, { passive: true });
    el.addEventListener('pointerdown', mark, { passive: true });
    el.addEventListener('keydown', onKey);
    return () => {
      el.removeEventListener('wheel', mark);
      el.removeEventListener('touchmove', mark);
      el.removeEventListener('pointerdown', mark);
      el.removeEventListener('keydown', onKey);
    };
  }, [sessionId, hasTurns]);
  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 80) pinnedRef.current = true;
    else if (Date.now() - userScrollAt.current < 1500) pinnedRef.current = false;
  }, []);

  const patchLast = useCallback((fn: (turn: Turn) => Turn) => {
    setTurns((list) => {
      if (!list || list.length === 0) return list;
      let i = list.length - 1;
      while (i >= 0 && list[i].role !== 'assistant') i--;
      if (i < 0) return list;
      const next = list.slice();
      next[i] = fn(list[i]);
      return next;
    });
  }, []);

  /** After a turn lands, borrow the server's ids so edit/delete can work. */
  const syncIds = useCallback(
    async (sid: string) => {
      const epoch = runEpoch.current;
      try {
        const result = await turnsFromHistory(sid);
        if (visibleSession.current !== sid || runEpoch.current !== epoch) return;
        setTurns((list) => {
          if (!list) return list;
          const out = list.slice();
          // Runtime errors and sends without server admission cannot claim
          // history rows or shift the match for the rest of the transcript.
          const saved = result.turns.filter((turn) => !turn.terminalRun);
          // Match from the end: our last turns are the server's last turns.
          for (let i = out.length - 1, j = saved.length - 1; i >= 0 && j >= 0; i--) {
            const mine = out[i];
            if (mine.terminalRun || mine.pendingAdmission) continue;
            const theirs = saved[j];
            const differentRow = mine.dbId
              ? mine.dbId !== theirs.dbId
              : mine.historyIndex !== undefined && mine.historyIndex !== theirs.historyIndex;
            if (theirs.folded && !mine.folded) {
              // The chat was summarized during the turn: what is older now
              // sits under the summary, open if someone is reading it.
              const older = out.slice(0, i + 1);
              if (older.some((turn) => turn.pendingAdmission || turn.terminalRun)) break;
              if (!pinnedRef.current) {
                const id = theirs.folded.id;
                setOpenFolds((open) => new Set([...open, id]));
              }
              return [...saved.slice(0, j + 1), ...out.slice(i + 1)];
            }
            if (mine.role !== theirs.role || differentRow) break;
            out[i] = {
              ...mine,
              dbId: theirs.dbId,
              historyIndex: theirs.historyIndex,
              edited: theirs.edited,
              attachments: mine.attachments.length ? mine.attachments : theirs.attachments,
              // CONTRATO_MODOS Lote B: `behavior_mode`/`mode_check` are
              // stamped onto the SAVED message strictly after the live
              // stream's own `metrics` event already went out (see
              // `model.ts`'s `modeFieldsFrom` doc comment) — this history
              // re-read, already run after every send, is what actually
              // shows the mode chip on the turn that just finished.
              behaviorMode: theirs.behaviorMode ?? mine.behaviorMode,
              modeCheck: theirs.modeCheck ?? mine.modeCheck,
            };
            j--;
          }
          return out;
        });
      } catch {
        /* ids stay unknown; the actions simply hide */
      }
    },
    [turnsFromHistory],
  );

  const sendToGroup = useCallback(async (message: string, sent: Attachment[] = [], researchOverride?: boolean, composed?: string) => {
    const research = researchOverride ?? knobs.research;
    if (!groupId || !groupConversation.group) throw new Error(t('Loading the conversation'));
    const scope = 'studio:group:' + groupId;
    const attempt = coordinationAttempt(scope, message, sent.map((item) => item.id).join(','), composed);
    const execution = await executionForSend(groupId);
    const autonomy = resolveExecutionAutonomy(executionPicks, execution.defaults, knobs.autonomyPreset);
    const options: Record<string, unknown> = {
      attachments: JSON.stringify(sent.map((item) => item.id)),
      gen_overrides: JSON.stringify(gen), plan_mode: knobs.mode === 'agent' && knobs.plan && !research,
      allow_bash: knobs.mode === 'agent' && knobs.bash, allow_web_search: knobs.web,
      use_rag: knobs.rag, use_research: research, no_memory: Boolean(knobs.noMemory), no_skills: Boolean(knobs.noSkills),
      think_mode: thinkMode, behavior_mode: activeModeId ?? undefined, chat_mode: activeChatMode,
      autonomy_preset: autonomy.override, initial_response_timeout_s: executionPicks.initial_response_timeout_s,
      context_overrides: knobs.contextOverrides ? JSON.stringify(knobs.contextOverrides) : undefined,
      doc_context: knobs.docContext?.length ? JSON.stringify(knobs.docContext) : undefined,
      input_token_budget: knobs.inputTokenBudget, preset_id: preset?.id,
      active_doc_id: panel.doc && !panel.doc.streaming ? panel.doc.id ?? undefined : undefined,
    };
    const answer = await groupConversation.send(message || sent.map((item) => item.name).join(', '), options, knobs.mode, workspace, attempt.id);
    if (!answer?.turn_id) throw new Error(t('Message not confirmed. Retry the same send.'));
    acknowledgeCoordinationAttempt(scope, attempt.id);
    if (research) setKnobsState((previous) => ({...previous, research: false}));
    refreshSessions(); refreshActivity(); pinnedRef.current = true;
  }, [groupId, groupConversation, executionForSend, executionPicks, knobs, gen, thinkMode, activeModeId, activeChatMode, preset, panel.doc, workspace, refreshSessions]);

  const run = useCallback(
    async (
      sid: string,
      message: string,
      options: {
        approval?: { id: string; decision: Decision };
        attachments?: Attachment[];
        delegation?: Delegation;
        /** CALL-07/TASK-04: answering a specific ask_user question — paired
         *  with `optionIds` (the picked `AskOption.id`s, absent for free text). */
        questionId?: string;
        optionIds?: string[];
        /** PENDIENTES.md M1 / this lote: `turn.ask?.revision` from the card
         *  being answered — see `SendOptions.revision`'s doc comment. */
        revision?: number;
        /** CONTRATO_MODOS Lote B: only `send()` ever sets this, and only for
         *  a session's very first turn — see `SendOptions.behaviorMode`'s
         *  own doc comment for why every later turn omits it. */
        behaviorMode?: string;
        research?: boolean;
        execution?: { sid: string; value: SessionExecutionDefaults };
      } = {},
    ) => {
      if (groupId) {
        try {
          if (options.approval) await groupConversation.resume('', {tool_approval_id: options.approval.id, tool_approval_decision: options.approval.decision});
          else if (options.questionId) await groupConversation.resume(message, {question_id: options.questionId, question_revision: options.revision, option_ids: options.optionIds});
          else await sendToGroup(message, options.attachments, options.research);
        } catch (error) { say((error as Error).message, 'danger'); }
        return;
      }
      let resolvedExecution: SessionExecutionDefaults;
      try {
        resolvedExecution = options.execution?.sid === sid ? options.execution.value : await executionForSend(sid);
      } catch {
        // executionForSend exposes the failure next to Retry. Do not duplicate
        // that persistent message in a second notice.
        if (!options.approval && message) setDraft(current => current.trim() ? current : message);
        return;
      }
      const autonomy = resolveExecutionAutonomy(executionPicks, resolvedExecution.defaults, knobs.autonomyPreset);
      if (route?.missing) {
        // The remembered model is gone from its endpoint: say so and open the
        // picker rather than answering with a model the user never chose.
        // The text goes back to the composer: a message must never vanish
        // into a toast (seen live — typed while the routes were loading).
        say(route.kind === 'configured-default' ? t('The configured default model is unavailable right now. Its selection and your message are preserved.') : t('{model} is not installed on {where} any more — pick another model.', { model: route.model, where: route.endpointName || route.endpointUrl }), 'warning');
        setModelSignal((n) => n + 1);
        if (!options.approval && message) setDraft((current) => (current.trim() ? current : message));
        return;
      }
      const controller = new AbortController();
      runEpoch.current++;
      controllerRef.current = controller;
      setBusy(true);
      pinnedRef.current = true;
      panelDispatch({ type: 'turn-start' });
      const optimistic = options.approval ? [] : [
        { ...blankTurn('user', message), attachments: options.attachments ?? [], pendingAdmission: true },
        { ...blankTurn('assistant'), pendingAdmission: true },
      ];
      if (options.approval) {
        // Keep the sealed question until the server accepts the control.
        // A failed request must leave an actionable card, not a silent stall.
        patchLast((t) => beginApproval(t));
      } else {
        setTurns((list) => [...(list ?? []), ...optimistic]);
      }
      const research = (options.research ?? knobs.research) && !options.approval && !options.delegation;
      // Like the previous interface: the toggle is spent by the turn it starts.
      if (research) setKnobsState((k) => ({ ...k, research: false }));
      try {
        for await (const event of sendTurn({
          sessionId: sid,
          message,
          useResearch: research,
          // A delegation only makes sense with tools: it forces agent mode.
          mode: options.delegation || teamEnabled ? 'agent' : knobs.mode,
          planMode: knobs.mode === 'agent' && knobs.plan && !research,
          allowBash: (knobs.mode === 'agent' || Boolean(options.delegation) || teamEnabled) && knobs.bash,
          allowWebSearch: knobs.web,
          useRag: knobs.rag,
          noMemory: Boolean(knobs.noMemory),
          noSkills: Boolean(knobs.noSkills),
          inputTokenBudget: knobs.inputTokenBudget,
          workspace: knobs.mode === 'agent' || options.delegation || teamEnabled ? workspace || undefined : undefined,
          route,
          attachments: options.attachments?.map((a) => a.id),
          genOverrides: Object.keys(gen).length ? (gen as Record<string, number | boolean>) : undefined,
          thinkMode,
          reasoningEffort: effortPick && thinkEffort === effortPick ? effortPick : undefined,
          // Only an explicit on/off (not Auto/null) is posted; backend applies it last.
          thinkingEnabled: reasoningCaps.thinking_toggle && typeof thinkingOnPick === 'boolean' ? thinkingOnPick : undefined,
          initialResponseTimeoutS: executionPicks.initial_response_timeout_s,
          approval: options.approval,
          questionId: options.questionId,
          optionIds: options.optionIds,
          revision: options.revision,
          delegateTasks: options.delegation,
          incognito: knobs.incognito,
          autonomyPreset: autonomy.override,
          docContext: knobs.docContext,
          presetId: preset?.id,
          behaviorMode: options.behaviorMode,
          activeDocId: panel.doc && !panel.doc.streaming ? panel.doc.id ?? undefined : undefined,
          onRunId: (id) => {
            if (controller.signal.aborted || controllerRef.current !== controller) return;
            runIdRef.current = id;
            if (options.approval) {
              patchLast((t) => closeApproval(t, options.approval!.decision));
            } else {
              setTurns((list) => list?.map((turn) => {
                const admitted = id && optimistic.some((row) => row.id === turn.id);
                return closeApproval(admitted ? { ...turn, pendingAdmission: false } : turn, 'superseded');
              }) ?? list);
            }
            // The lists say "this one is working" from the first moment,
            // not after the next poll.
            refreshActivity();
          },
          signal: controller.signal,
        })) {
          if (controller.signal.aborted || controllerRef.current !== controller) break;
          if (event.type === 'steer') {
            const delivery = event.source === 'user'
              ? { runId: runIdRef.current, signal: controller.signal, via: 'stream' as const, clientId: event.clientSteerId }
              : undefined;
            setTurns((list) => appendSteer(list, event.text, event.interrupt, event.agentMessage, delivery));
          } else {
            patchLast((t) => apply(t, event));
          }
          panelDispatch({ type: 'event', event, busy: true });
          if (event.type === 'tool_output' && event.uiEvent) uiEventRef.current(event.uiEvent, false);
        }
      } catch (error) {
        if (!controller.signal.aborted && controllerRef.current === controller) {
          patchLast((t) => apply(t, { type: 'error', message: streamFailureMessage(error) }));
          patchLast((t) => apply(t, { type: 'done' }));
        }
      } finally {
        if (controllerRef.current === controller) {
          controllerRef.current = null;
          runIdRef.current = null;
          setBusy(false);
          panelDispatch({ type: 'turn-end' });
          void syncIds(sid);
          bumpExternalFollow();
        }
        refreshSessions();
        refreshActivity();
        // F1: the reply just saved may have used a wire that has since
        // moved on further, or may itself have cleared an earlier banner —
        // either way the stale-turns map is worth a fresh read now.
        refreshStaleWires(sid);
      }
    },
    [knobs, executionPicks, executionForSend, workspace, route, gen, thinkMode, thinkEffort, thinkingOnPick, effortPick, reasoningCaps.thinking_toggle, patchLast, refreshSessions, syncIds, preset, panel.doc,teamEnabled,panelDispatch,refreshStaleWires, say, groupId, groupConversation, sendToGroup, bumpExternalFollow],
  );

  /**
   * Rejoins a turn that is still running server-side.
   *
   * Leaving a conversation does not end its turn: the run is detached and
   * keeps going (`src/agent_runs.py`), and the server replays its whole
   * buffer to whoever subscribes next. Without this, coming back showed only
   * what had been written to the database — which mid-approval is the
   * question with no card under it, and reads as a hung chat.
   *
   * Yields nothing when there is no live run, which is the usual case.
   */
  /**
   * Retries a send this tab never learned the outcome of — a reload or a
   * dropped connection between the POST and its response, not a live run
   * (that's `rejoin`, below, and it always runs first).
   *
   * Reuses the outbox's id, never a new one: the server's own outbox
   * (src/chat_outbox.py) recognises it and answers from what it already has
   * — a reconnect to a run still going, or the saved result of one that
   * finished without this tab ever hearing about it — rather than opening a
   * second turn. Either way `turnsFromHistory` below is what actually
   * settles the bubble: the server's saved record is the truth, this
   * screen's reconstruction of it is only what shows while checking.
   */
  const reconcileOutbox = useCallback(
    async (sid: string) => {
      const pending = pendingOutboxFor(sid);
      if (!pending || !pending.text.trim()) return;
      const visit = visitRef.current;
      // A resend that the server did not see yet starts a real turn: it must
      // run under the same autonomy as any other send (a global read_only
      // included), never the server's fallback. If the project's preferences
      // cannot be resolved now, the message stays in the outbox for later.
      const epoch = runEpoch.current;
      let resolvedExecution: SessionExecutionDefaults;
      try {
        resolvedExecution = await executionForSend(sid);
      } catch {
        return;
      }
      // The wait above is a window: if the person moved to another
      // conversation, or a turn started or was cancelled meanwhile, this
      // recovery no longer belongs on screen. Leave the outbox, draft and
      // clientMessageId untouched for a later, valid recovery.
      if (visibleSession.current !== sid || runEpoch.current !== epoch || controllerRef.current) return;
      if (visitRef.current !== visit || pendingOutboxFor(sid)?.id !== pending.id) return;
      const autonomy = resolveExecutionAutonomy(executionPicks, resolvedExecution.defaults, knobs.autonomyPreset);
      const controller = new AbortController();
      controllerRef.current = controller;
      setBusy(true);
      pinnedRef.current = true;
      panelDispatch({ type: 'turn-start' });
      setNotice({ text: t("This message's outcome is uncertain — checking…"), tone: 'info' });
      const user = blankTurn('user', pending.text);
      setTurns((list) => [...(list ?? []), user, blankTurn('assistant')]);
      // Resend exactly what was sent: an incognito or agent turn must not come
      // back as a plain, remembered chat. Old entries without it stay chat.
      const request = pending.request;
      try {
        for await (const event of sendTurn({
          ...(request ?? { mode: 'chat' as const }),
          sessionId: sid,
          message: pending.text,
          clientMessageId: pending.id,
          attachments: pending.attachments,
          autonomyPreset: request ? request.autonomyPreset : autonomy.override,
          initialResponseTimeoutS: request ? request.initialResponseTimeoutS : executionPicks.initial_response_timeout_s,
          onRunId: (id) => {
            if (controller.signal.aborted || controllerRef.current !== controller) return;
            runIdRef.current = id;
          },
          signal: controller.signal,
        })) {
          if (controller.signal.aborted || controllerRef.current !== controller) break;
          if (event.type === 'steer') {
            const delivery = event.source === 'user'
              ? { runId: runIdRef.current, signal: controller.signal, via: 'stream' as const, clientId: event.clientSteerId }
              : undefined;
            setTurns((list) => appendSteer(list, event.text, event.interrupt, event.agentMessage, delivery));
          } else {
            patchLast((t) => apply(t, event));
          }
          panelDispatch({ type: 'event', event, busy: true });
          if (event.type === 'tool_output' && event.uiEvent) uiEventRef.current(event.uiEvent, false);
        }
      } catch (error) {
        if (!controller.signal.aborted && controllerRef.current === controller) {
          patchLast((t) => apply(t, { type: 'error', message: streamFailureMessage(error) }));
          patchLast((t) => apply(t, { type: 'done' }));
        }
      } finally {
        if (controllerRef.current === controller) {
          controllerRef.current = null;
          runIdRef.current = null;
          setBusy(false);
          panelDispatch({ type: 'turn-end' });
          bumpExternalFollow();
        }
        if (!controller.signal.aborted) {
          refreshSessions();
          refreshActivity();
          // Gate deferred history so a slow predecessor GET cannot overwrite a
          // newer external-follow terminal refresh (#941 CAS5/CAS6).
          const gate = externalFollowGateRef.current;
          const token = gate.begin();
          turnsFromHistory(sid)
            .then((result) => {
              if (
                visitRef.current !== visit || !mayApplyExternalFollow({
                  token,
                  gate,
                  visibleSession: visibleSession.current,
                  sid,
                  epoch,
                  currentEpoch: runEpoch.current,
                  hasController: Boolean(controllerRef.current),
                })
              ) {
                return;
              }
              setTurns(result.turns);
            })
            .catch(() => undefined);
        }
      }
    },
    [patchLast, refreshSessions, refreshActivity, turnsFromHistory, panelDispatch, executionForSend, executionPicks, knobs.autonomyPreset, bumpExternalFollow],
  );

  const rejoin = useCallback(
    async (sid: string, opts?: RejoinOptions) => {
      const adoptOnly = opts?.adoptOnly === true;
      const continuation = opts?.continuation;
      const epoch = runEpoch.current;
      const visit = visitRef.current;
      const pendingId = continuation ? continuation.pendingId : pendingOutboxFor(sid)?.id;
      const sameVisit = () => visibleSession.current === sid && visitRef.current === visit && runEpoch.current === epoch;
      const canRecoverOutbox = () => pendingId !== undefined && sameVisit() &&
        !controllerRef.current && pendingOutboxFor(sid)?.id === pendingId;
      const controller = new AbortController();
      controllerRef.current = controller;
      let joined = continuation?.joined ?? false;
      let cursor = continuation?.cursor;
      let runId = opts?.runId ?? null;
      let interrupted = false;
      try {
        for await (const event of resumeTurn(sid, {
          runId: runId ?? undefined,
          cursor: runId ? cursor : undefined,
          signal: controller.signal,
          onRunId: (id) => {
            if (controller.signal.aborted || controllerRef.current !== controller) return;
            runId = id ?? runId;
            runIdRef.current = runId;
          },
          onSequence: (sequence) => { cursor = Math.max(cursor ?? 0, sequence); },
        })) {
          if (controller.signal.aborted || controllerRef.current !== controller) break;
          if (event.type === 'error' && event.interruptedStream) {
            interrupted = true;
            break;
          }
          if (!joined) {
            // Only once there IS something to show: an empty rejoin must not
            // leave a ghost bubble at the end of the conversation.
            joined = true;
            setBusy(true);
            pinnedRef.current = true;
            panelDispatch({ type: 'turn-start' });
            setTurns((list) => [...(list ?? []), blankTurn('assistant')]);
            setNotice({ text: t('This conversation was still working — picking it up live.'), tone: 'info' });
          }
          if (event.type === 'steer') {
            const delivery = event.source === 'user'
              ? { runId: runIdRef.current, signal: controller.signal, via: 'stream' as const, replay: true,
                  clientId: event.clientSteerId }
              : undefined;
            setTurns((list) => appendSteer(list, event.text, event.interrupt, event.agentMessage, delivery));
          } else {
            patchLast((t) => apply(t, event));
          }
          panelDispatch({ type: 'event', event, busy: true });
          if (event.type === 'tool_output' && event.uiEvent) uiEventRef.current(event.uiEvent, true);
        }
      } catch {
        interrupted = true;
      } finally {
        const stillAttached = controllerRef.current === controller;
        const stillVisible = stillAttached && !controller.signal.aborted && sameVisit();
        if (stillAttached) {
          controllerRef.current = null;
          if (interrupted && stillVisible) {
            // Wait for a fresh activity sample. A transport break does not
            // finish the server's run or justify fetching older history.
            externalFollowGateRef.current.invalidate();
            interruptedRejoinRef.current = {
              sid, epoch, visit, pendingId, runId, cursor, joined, adoptOnly: continuation?.adoptOnly ?? adoptOnly,
              activity: activitySampleRef.current,
            };
          } else {
            runIdRef.current = null;
            setBusy(false);
            bumpExternalFollow();
          }
        }
        if (joined && !interrupted && stillVisible) {
          patchLast((turn) => turn.streaming ? apply(turn, { type: 'done' }) : turn);
          panelDispatch({ type: 'turn-end' });
          refreshSessions();
          refreshActivity();
          // The turn is saved now: re-read it so ids, harness and metadata
          // are the server's and not this screen's reconstruction. Gate the
          // GET so a slow predecessor cannot overwrite a newer follow terminal.
          const gate = externalFollowGateRef.current;
          const token = gate.begin();
          turnsFromHistory(sid)
            .then((result) => {
              if (
                !sameVisit() || !mayApplyExternalFollow({
                  token,
                  gate,
                  visibleSession: visibleSession.current,
                  sid,
                  epoch,
                  currentEpoch: runEpoch.current,
                  hasController: Boolean(controllerRef.current),
                })
              ) {
                return;
              }
              setTurns(result.turns);
              // The resumed run may belong to another device. Only its saved
              // client id can settle this tab's pending send.
              if (canRecoverOutbox() && !settleLandedOutbox(sid, result.turns ?? []) &&
                  !(continuation?.adoptOnly ?? adoptOnly)) {
                void reconcileOutbox(sid);
              }
            })
            .catch(() => undefined);
        } else if (!interrupted && stillVisible) {
          if (adoptOnly) {
            // External follow (#941): empty resume must not retry an unrelated
            // outbox Send — only adopt/refresh the canonical history. Gate the
            // deferred GET so a slow empty-resume cannot overwrite a newer
            // follow refresh that already applied the terminal transcript.
            const gate = externalFollowGateRef.current;
            const token = gate.begin();
            turnsFromHistory(sid)
              .then((result) => {
                if (
                  !sameVisit() || !mayApplyExternalFollow({
                    token,
                    gate,
                    visibleSession: visibleSession.current,
                    sid,
                    epoch,
                    currentEpoch: runEpoch.current,
                    hasController: Boolean(controllerRef.current),
                  })
                ) {
                  return;
                }
                setTitle(result.name);
                setTurns(result.turns);
              })
              .catch(() => undefined);
          } else {
            // No live run for this session — the ordinary case. But an
            // unacknowledged send (this tab reloaded, or the connection
            // dropped, between the POST and its response) is still sitting in
            // the outbox, and THAT is worth retrying with its own id -- unless
            // the saved history already holds that id (the server's replay
            // record may have expired by now).
            if (canRecoverOutbox()) {
              turnsFromHistory(sid)
                .then((result) => {
                  if (canRecoverOutbox() && !settleLandedOutbox(sid, result.turns ?? [])) void reconcileOutbox(sid);
                })
                .catch(() => { if (canRecoverOutbox()) void reconcileOutbox(sid); });
            }
          }
        }
      }
    },
    [patchLast, refreshSessions, refreshActivity, turnsFromHistory, reconcileOutbox, bumpExternalFollow],
  );
  rejoinRef.current = (sid, opts) => void rejoin(sid, opts);

  /* Reset transition memory when the open conversation changes so the first
     activity sample does not look like an external start (history-load rejoin).
     Also invalidate in-flight history callbacks from the previous session. */
  useEffect(() => {
    externalFollowPrevRef.current = undefined;
    if (interruptedRejoinRef.current) {
      interruptedRejoinRef.current = null;
      runIdRef.current = null;
    }
    externalFollowGateRef.current.invalidate();
  }, [sessionId, groupId]);

  /* Keep the open session's list watermark fresh so a full external turn that
     finishes between idle activity polls still refreshes history (messageCount /
     lastMessageAt), without Send/POST. */
  useEffect(() => {
    if (groupId || !sessionId) return;
    refreshSessions();
  }, [groupId, sessionId, chatActivity, refreshSessions]);

  /* Follow an external turn on the conversation already on screen.
     resumeTurn with adoptOnly — never outbox Send. Generation token keeps
     deferred history callbacks from racing.
     While a prior controller still drains, do not consume the new mark into
     prev — bumpExternalFollow re-runs this effect after release so the RID
     transition joins once (pending-rid race from CAS4). */
  useEffect(() => {
    if (groupId || !sessionId || !openFollowMark) return;
    const sid = sessionId;
    const epoch = runEpoch.current;
    const visit = visitRef.current;
    const pending = interruptedRejoinRef.current;
    const continuation = pending?.sid === sid && pending.epoch === epoch && pending.visit === visit ? pending : undefined;
    if (pending && !continuation) interruptedRejoinRef.current = null;
    if (continuation?.activity === chatActivity) return;
    const plan = planExternalFollowTransition({
      prev: externalFollowPrevRef.current,
      next: openFollowMark,
      hasController: Boolean(controllerRef.current),
      interruptedRun: continuation?.runId,
    });
    if (plan.kind === 'none') {
      externalFollowPrevRef.current = plan.nextPrev;
      return;
    }
    if (plan.kind === 'defer') {
      // Keep prev so oldRID→newRID remains decidable after the observer ends.
      externalFollowPrevRef.current = plan.nextPrev;
      return;
    }
    externalFollowPrevRef.current = plan.nextPrev;
    const action = plan.action;
    interruptedRejoinRef.current = null;
    const nextRunId = openFollowMark.runId || undefined;
    if (action === 'reconnect' && continuation) {
      rejoinRef.current(sid, { adoptOnly: true, runId: continuation.runId ?? nextRunId, continuation });
      return;
    }
    if (continuation) {
      runIdRef.current = null;
      setBusy(false);
      if (continuation.joined) {
        patchLast((turn) => turn.streaming ? apply(turn, { type: 'done' }) : turn);
        panelDispatch({ type: 'turn-end' });
      }
    }
    const gate = externalFollowGateRef.current;
    const token = gate.begin();
    const stillMine = () =>
      visitRef.current === visit && mayApplyExternalFollow({
        token,
        gate,
        visibleSession: visibleSession.current,
        sid,
        epoch,
        currentEpoch: runEpoch.current,
        hasController: Boolean(controllerRef.current),
      });
    if (action === 'join') {
      void turnsFromHistory(sid)
        .then((result) => {
          if (!stillMine()) return;
          setTitle(result.name);
          setTurns(result.turns);
          pinnedRef.current = true;
          refreshStaleWires(sid);
          rejoinRef.current(sid, { adoptOnly: true, runId: nextRunId });
        })
        .catch(() => {
          if (stillMine()) rejoinRef.current(sid, { adoptOnly: true, runId: nextRunId });
        });
      return;
    }
    // refresh: live→idle, cleared run id, or missed full turn via watermark.
    void turnsFromHistory(sid)
      .then((result) => {
        if (!stillMine()) return;
        setTitle(result.name);
        setTurns(result.turns);
        refreshStaleWires(sid);
        if (continuation?.pendingId !== undefined && !continuation.adoptOnly &&
            pendingOutboxFor(sid)?.id === continuation.pendingId &&
            !settleLandedOutbox(sid, result.turns ?? [])) void reconcileOutbox(sid);
      })
      .catch(() => {
        // A failed read must not drop the interrupted rejoin: keep it for the
        // next activity sample, or a pending send would never be reconciled.
        if (continuation && visitRef.current === visit && !interruptedRejoinRef.current && visibleSession.current === sid &&
            runEpoch.current === epoch) {
          interruptedRejoinRef.current = { ...continuation, activity: chatActivity };
        }
      });
  }, [groupId, sessionId, openFollowMark, chatActivity, turnsFromHistory, refreshStaleWires, externalFollowKick,
    panelDispatch, patchLast, reconcileOutbox]);

  const ensureSession = useCallback(
    async (name: string): Promise<string | null> => {
      if (sessionId) return sessionId;
      if (!route || route.missing) {
        say(t('The configured model is unavailable. Your draft and model selection are preserved.'), 'warning');
        return null;
      }
      try {
        // Nobody mode: the session is named so the list hides it, and it is
        // remembered so it can be deleted when the mode ends.
        const sid = await createSession(knobs.incognito ? 'Incognito' : name.slice(0, 60), route);
        if (knobs.incognito) rememberIncognito(sid);
        // A slow create must not pull the user back from another conversation.
        if (visibleSession.current !== sessionId) return null;
        setTitle(knobs.incognito ? t('Incognito') : name.slice(0, 60));
        freshRef.current = sid;
        const next = new URLSearchParams(params);
        next.set('s', sid);
        setParams(next, { replace: true });
        return sid;
      } catch {
        if (visibleSession.current === sessionId) say(t('Could not create the conversation. Your draft is still here; try again.'), 'danger');
        return null;
      }
    },
    [sessionId, route, params, setParams, say, knobs.incognito],
  );

  /* ── Slash commands ── */
  const runCommand = useCallback(
    async (typed: string, rest: string): Promise<boolean> => {
      const resolved = resolveCommand(typed, rest);
      if (!resolved) {
        say(t('I do not know /{name}. Type /help to see the commands.', { name: typed }), 'warning');
        return true;
      }
      const { command, args } = resolved;
      const name = command.name;
      // Every `/setup <provider>` lands on the same handler; the sub only
      // exists so the suggestions can offer the providers by name.
      const path = name === 'setup' ? 'setup' : resolved.path;
      if (command.route) {
        navigate(toolHref(command.route, project?.id, sessionId));
        return true;
      }
      switch (path) {
        case 'research':
          setKnobsState(current => ({ ...current, research: true }));
          if (args) setDraft(args);
          textareaRef.current?.focus();
          say(t('Research is ready for your next message.'));
          return true;
        case 'extract':
        case 'compare':
        case 'context':
          openChatWorkspace(path, project?.id);
          return true;
        case 'pizarra': {
          const sid = await ensureSession(args || t('Whiteboard'));
          if (!sid) return true;
          try {
            const existing = args ? [] : (await listBoards(sid)).boards;
            const board = existing[0] ?? await createBoard(sid, args || t('Untitled whiteboard'), project?.id ?? '');
            panelDispatch({ type: 'surface', kind: 'pizarra', id: board.id, title: board.title, focus: true });
          } catch (error) {
            say(t('Could not open the whiteboard.') + ' ' + (error as Error).message, 'danger');
          }
          return true;
        }
        case 'anotar': {
          // /anotar: the agent's last answer (its plan); /anotar <url|port>: a local page; /anotar <path>: a file.
          const sid = await ensureSession(args || t('Annotate'));
          if (!sid) return true;
          const arg = args.trim();
          const web = /^(https?:\/\/(localhost|127\.0\.0\.1|\[::1\])|localhost:|127\.0\.0\.1:|:?\d{2,5}$)/i.test(arg);
          const last = [...(turns || [])].reverse().find(tn => tn.role === 'assistant' && tn.text.trim());
          const target: AnnotateTarget = !arg
            ? { kind: 'plan', ref: last ? (last.dbId || last.id) : 'last', title: (last && planTitle(last.text)) || t('Plan') }
            : web
              ? { kind: 'web', ref: arg, title: '' }
              : { kind: 'file', ref: /^([a-z]:[\\/]|\/)/i.test(arg) || !workspace ? arg : `${workspace.replace(/[\\/]+$/, '')}/${arg}`, title: arg.split(/[\\/]/).pop() || arg, workspace };
          try {
            await openAnnotationTarget(sid, target);
            panelDispatch({ type: 'open', tab: 'anotar' });
          } catch (error) {
            say(t('Could not open it to annotate.') + ' ' + (error as Error).message, 'danger');
          }
          return true;
        }
        case 'revisar': {
          // /revisar [base]: the working folder's changes (HEAD = uncommitted, or against a branch) with per-line notes.
          if (!workspace) {
            say(t('Pick a working folder first: the review looks at its changes.'), 'warning');
            return true;
          }
          const sid = await ensureSession(t('Review'));
          if (!sid) return true;
          try {
            await openAnnotationReview(sid, workspace, args.trim() || 'HEAD');
            panelDispatch({ type: 'open', tab: 'anotar' });
          } catch (error) {
            say(t('Could not open the review.') + ' ' + (error as Error).message, 'danger');
          }
          return true;
        }
        case 'hoja': {
          const sid = await ensureSession(args || t('Spreadsheet'));
          if (!sid) return true;
          try {
            const existing = args ? [] : (await listSheets(sid)).sheets;
            const sheet = existing[0] ?? await createSheet(sid, args || t('Untitled spreadsheet'), project?.id ?? '');
            panelDispatch({ type: 'surface', kind: 'hoja', id: sheet.id, title: sheet.title, focus: true });
          } catch (error) {
            say(t('Could not open the spreadsheet.') + ' ' + (error as Error).message, 'danger');
          }
          return true;
        }
        case 'git':
          if (project) panelDispatch({ type: 'open', tab: 'git' });
          else navigate('/source-control');
          return true;
        case 'help':
          report(helpMarkdown(args));
          return true;
        case 'models':
          setModelSignal((n) => n + 1);
          return true;
        case 'temp':
        case 'maxtokens':
        case 'topp':
        case 'think': {
          // `/think auto|fast|think|deep` (also rápido/pensar/a fondo) picks
          // the reasoning mode; `/think on|off` keeps pinning the switch.
          const picked = name === 'think' ? parseThinkMode(args) : null;
          if (picked) {
            pickThinkMode(picked);
            say(t('Reasoning for this chat: {label}.', { label: thinkModeLabel(picked) }));
            return true;
          }
          const next = genFromArgs(name, args, gen);
          setGen(next);
          say(Object.keys(next).length ? t('Generation settings applied to this chat.') : t('Generation settings removed.'));
          return true;
        }
        case 'gen': {
          const next = genFromArgs(name, args, gen);
          setGen(next);
          say(Object.keys(next).length ? t('Generation settings applied to this chat.') : t('Generation settings removed.'));
          return true;
        }
        case 'remember': {
          if (!workspace) {
            say(t('Saving a rule needs a working folder.'), 'warning');
            return true;
          }
          try {
            const result = await rememberRule(workspace, args);
            say(result.duplicate ? t('That rule was already in the project instructions.') : t('Rule saved in {where}.', { where: result.path ?? t('the project instructions') }));
          } catch (error) {
            say(`${t('Could not save the rule')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'compact': {
          if (!sessionId) return true;
          try {
            const result = await compactSession(sessionId);
            say(result.compacted ? t('History compacted.') : result.detail ?? t('There was not enough to compact.'));
            const refreshed = await turnsFromHistory(sessionId);
            setTurns(refreshed.turns);
          } catch (error) {
            say(`${t('Could not compact')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'chats.truncate':
        case 'truncate': {
          const keep = Number.parseInt(args, 10);
          if (!sessionId || !keep || keep < 1) {
            say(t('Usage: /truncate N — keeps the first N messages and deletes the rest.'), 'warning');
            return true;
          }
          try {
            await truncateSession(sessionId, keep, 'truncate');
            const refreshed = await turnsFromHistory(sessionId);
            setTurns(refreshed.turns);
            say(t('Kept the first {n} messages. /versions recovers the deleted ones.', { n: keep }));
          } catch (error) {
            say(`${t('Could not truncate')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'versions': {
          if (!sessionId) return true;
          try {
            const versions = await listVersions(sessionId);
            report(
              versions.length
                ? [
                    `| ${t('Version')} | ${t('When')} | ${t('Why')} | ${t('Messages')} |`,
                    '| --- | --- | --- | ---: |',
                    ...versions.map(
                      (v) =>
                        `| \`/restore ${v.id}\` | ${relativeTime(v.createdAt) || String(v.createdAt)} | ${v.reason || t('edit')} | ${v.removed} |`,
                    ),
                    '',
                    versions[0]?.preview ? `> ${versions[0].preview.replace(/\s+/g, ' ').slice(0, 200)}` : '',
                  ].join('\n')
                : t('No versions yet: one is saved every time an edit or a regenerate removes messages.'),
            );
          } catch (error) {
            say(`${t('Could not read the versions')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'restore': {
          if (!sessionId || !args) {
            say(t('Usage: /restore ID (the IDs come from /versions).'), 'warning');
            return true;
          }
          try {
            await restoreVersion(sessionId, args.trim());
            const refreshed = await turnsFromHistory(sessionId);
            setTurns(refreshed.turns);
            say(t('Version restored.'));
          } catch (error) {
            say(`${t('Could not restore')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'checkpoints': {
          if (!workspace) {
            say(t('Checkpoints go with the working folder: pick one first.'), 'warning');
            return true;
          }
          try {
            const list = await listCheckpoints(workspace);
            say(
              list.length
                ? list.map((c) => `${c.sha.slice(0, 10)}  ·  ${c.createdAt ? relativeTime(c.createdAt) || c.createdAt : ''}  ·  ${c.reason ?? ''}`).join('\n') +
                    '\n\n' + t('To go back to one, use "Back to before this turn" in the turn summary.')
                : t('No checkpoints in this folder yet.'),
            );
          } catch (error) {
            say(`${t('Could not read the checkpoints')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'chats.export':
        case 'export': {
          if (!sessionId) return true;
          const fmt = (args.trim().toLowerCase() || 'md') as ExportFormat;
          if (!EXPORT_FORMATS.includes(fmt)) {
            say(t('Formats: {list}.', { list: EXPORT_FORMATS.join(', ') }), 'warning');
            return true;
          }
          try {
            await downloadExport(sessionId, fmt, sessions?.find((x) => x.id === sessionId)?.name);
          } catch (error) {
            // A blank tab is what this used to be. The server explains itself
            // — a format it does not know, a missing PDF dependency — so say
            // what it said.
            say(`${t('Could not export')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'chats.rename':
        case 'rename': {
          if (!sessionId || !args) {
            say(t('Usage: /rename new name'), 'warning');
            return true;
          }
          try {
            await renameSession(sessionId, args);
            setTitle(args);
            refreshSessions();
          } catch (error) {
            say(`${t('Could not rename')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'agents': {
          const parsed = parseDelegation(args);
          if (typeof parsed === 'string') {
            say(parsed, 'warning');
            return true;
          }
          if (busy) {
            say(t('Wait for the current turn to finish before delegating.'), 'warning');
            return true;
          }
          const label = delegationLabel(parsed);
          const sid = await ensureSession(label);
          if (sid) void run(sid, label, { delegation: parsed });
          return true;
        }
        case 'doc': {
          if (args) {
            try {
              const doc = await createDoc({ title: args, sessionId });
              panelDispatch({ type: 'doc', doc: { streaming: false, id: doc.id, title: doc.title, language: doc.language, content: doc.content, version: doc.versionCount, suggestions: [] } });
            } catch (error) {
              say(`${t('Could not create the document')}: ${(error as Error).message}`, 'danger');
            }
          } else {
            panelDispatch({ type: 'open', tab: 'doc' });
          }
          return true;
        }
        case 'browser':
          panelDispatch({ type: 'open', tab: 'browser' });
          return true;
        case 'progress':
          panelDispatch({ type: 'open', tab: 'progress' });
          return true;
        case 'open': {
          if (!workspace) {
            say(t('Opening a file needs a working folder.'), 'warning');
            return true;
          }
          if (!args) {
            say(t('Usage: /open path/to/file (relative to the working folder).'), 'warning');
            return true;
          }
          panelDispatch({ type: 'file', workspace, path: args });
          return true;
        }
        case 'usage': {
          const v = args.toLowerCase();
          const { isUsageVisible, setUsageVisible } = await import('../adapters/usage');
          const next = v === 'on' ? true : v === 'off' ? false : !isUsageVisible();
          setUsageVisible(next);
          say(next ? t('Usage is back in the header.') : t('Usage hidden. /usage on brings it back.'));
          return true;
        }
        case 'incognito': {
          const v = args.toLowerCase();
          setKnobs((k) => ({ ...k, incognito: v === 'on' ? true : v === 'off' ? false : !k.incognito }));
          return true;
        }
        case 'preset': {
          if (!args) {
            setPresetSignal((n) => n + 1);
            return true;
          }
          if (/^(off|no|none|ninguno)$/i.test(args)) {
            setPreset(null);
            say(t('No preset.'));
            return true;
          }
          try {
            const { listPresets } = await import('../adapters/presets');
            const all = await listPresets();
            const hit = all.find((p) => p.name.toLowerCase() === args.toLowerCase() || p.id.toLowerCase() === args.toLowerCase()) ?? all.find((p) => p.name.toLowerCase().includes(args.toLowerCase()));
            if (!hit) say(t('There is no preset called "{name}". The ones there are: {list}', { name: args, list: all.map((p) => p.name).join(', ') }), 'warning');
            else {
              setPreset({ id: hit.id, name: hit.name });
              say(`Preset: ${hit.name}.`);
            }
          } catch (error) {
            say(`${t('Could not read the presets')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'mode': {
          // CONTRATO_MODOS Lote B: the pure half (list/set/off/unknown)
          // lives in adapters/behaviorModes.ts so studio/checks/
          // behavior_modes.check.mjs can exercise it without a DOM; this
          // case only supplies the session I/O, exactly like `/model`
          // above supplies routing for `resolveCommand`'s parse.
          // Lean mode, pinned per chat: `/mode lean|normal` is the chat mode
          // (one switch for the prompt blocks and tools); everything else is
          // a behaviour mode, below.
          const chatWord = parseChatModeWord(args);
          if (chatWord) {
            if (await pickChatMode(chatWord)) {
              say(t('Chat mode: {label}', { label: chatWord === 'lean' ? t('Lean') : t('Normal') }));
            }
            return true;
          }
          const result = resolveModeCommand(modeCatalog.modes, activeModeId, args, lang);
          if (result.kind === 'list') {
            report(`${result.markdown ?? ''}\n\n${t('Chat mode: {label}', { label: activeChatMode === 'lean' ? t('Lean') : t('Normal') })} — /mode lean, /mode normal`);
            return true;
          }
          if (result.kind === 'unknown') { say(result.markdown ?? '', 'warning'); return true; }
          await pickBehaviorMode(result.id!);
          const picked = modeCatalog.modes.find((m) => m.id === result.id);
          say(t('Behaviour mode: {name}', { name: picked ? modeLabel(picked, lang) : result.id! }));
          return true;
        }
        case 'chats.fork':
        case 'fork':
          extrasRef.current.fork();
          return true;
        case 'tts':
          extrasRef.current.tts();
          return true;
        case 'review': {
          if (!workspace) {
            say(t('Pick a working folder first: /review looks at its changes.'), 'warning');
            return true;
          }
          const base = args.trim() || 'HEAD';
          say(t('Reviewing the changes against {base}: diff, static checks, related tests, then the model…', { base }));
          void cmd
            .worktreeReviewMarkdown(workspace, base, route?.model)
            .then((md) => report(md))
            .catch((error) => say(`${t('Could not review')}: ${(error as Error).message}`, 'danger'));
          return true;
        }
        case 'recap': {
          const days = Number.parseInt(args || '30', 10);
          void cmd
            .usageRecapMarkdown(Number.isFinite(days) ? days : 30)
            .then((md) => report(md || t('Nothing used in that period.')))
            .catch((error) => say(`${t('Could not build the recap')}: ${(error as Error).message}`, 'danger'));
          return true;
        }
        case 'turnreview': {
          if (!sessionId) {
            say(t('Open a conversation first.'), 'warning');
            return true;
          }
          const n = Number.parseInt(args || '1', 10);
          void cmd
            .turnReviewMarkdown(sessionId, Number.isFinite(n) ? n : 1)
            .then((md) => report(md))
            .catch((error) => say(`${t('Could not review the turns')}: ${(error as Error).message}`, 'danger'));
          return true;
        }
        case 'stats':
        case 'chats.info': {
          const list = turns ?? [];
          const out = list.filter((turn) => turn.role === 'assistant' && turn.metrics);
          const tokens = out.reduce((n, turn) => n + (turn.metrics?.outputTokens ?? 0), 0);
          const seconds = out.reduce((n, turn) => n + (turn.metrics?.responseTime ?? 0), 0);
          const here = [
            `### ${current?.name ?? t('This conversation')}`,
            '',
            `${tn(list.length, '{n} message', '{n} messages')} · ${t('{n} tokens generated', { n: tokens })} · ${t('{s} s of model', { s: seconds.toFixed(1) })} · \`${current?.model ?? route?.model ?? t('no model')}\``,
          ].join('\n');
          void Promise.all([
            sessionId ? cmd.sessionUsageMarkdown(sessionId).catch(() => '') : Promise.resolve(''),
            cmd.dbStats().catch(() => ''),
          ]).then(([usage, db]) => report([here, usage, db].filter(Boolean).join('\n\n')));
          return true;
        }

        /* ── Conversations ── */
        case 'chats.new':
          laterRef.current.openSession(null);
          if (args) setDraft(args);
          return true;
        case 'chats.delete': {
          if (!sessionId) return true;
          try {
            await deleteSession(sessionId);
            refreshSessions();
            navigate('/studio');
            say(t('Conversation deleted.'));
          } catch (error) {
            say(`${t('Could not delete')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'chats.archive': {
          if (!sessionId) return true;
          try {
            await archiveSession(sessionId);
            refreshSessions();
            navigate('/studio');
            say(t('Archived. The Library keeps it under "Archive".'));
          } catch (error) {
            say(`${t('Could not archive')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'chats.favorite':
        case 'chats.unfavorite': {
          if (!sessionId) return true;
          const on = path === 'chats.favorite';
          try {
            await setSessionImportant(sessionId, on);
            refreshSessions();
            say(on ? t('Marked as a favourite.') : t('No longer a favourite.'));
          } catch (error) {
            say(`${t('Could not change it')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'chats.switch': {
          const needle = args.toLowerCase();
          if (!needle) {
            say(t('Usage: /chats switch name (or part of it).'), 'warning');
            return true;
          }
          const hit = (sessions ?? []).find((session) => session.id === args) ?? (sessions ?? []).find((session) => (session.name ?? '').toLowerCase().includes(needle));
          if (!hit) {
            say(t('No conversation matches "{q}".', { q: args }), 'warning');
            return true;
          }
          laterRef.current.openSession(hit.id);
          return true;
        }
        case 'chats.sort': {
          say(t('Sorting the conversations into folders…'));
          try {
            const result = await autoSortSessions(false);
            refreshSessions();
            say(t('{n} conversations filed into {f} folders.', { n: String(result.updated), f: String(result.folders.length) }));
          } catch (error) {
            say(`${t('Could not sort them')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'chats.clear':
          setTurns([]);
          say(t('Cleared here. The conversation is still on the server: reload to see it again.'));
          return true;
        case 'chats.export-all': {
          const parts = args.split(/\s+/).filter(Boolean);
          const format = (parts.find((word) => (EXPORT_FORMATS as readonly string[]).includes(word.toLowerCase())) ?? 'md') as ExportFormat;
          const folder = parts.filter((word) => word.toLowerCase() !== format).join(' ');
          try {
            await downloadExportZip(format, folder ? { folder } : {});
          } catch (error) {
            say(`${t('Could not export')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }

        /* ── Switches ── */
        case 'toggle.web':
        case 'toggle.bash':
        case 'toggle.plan':
        case 'toggle.rag':
        case 'toggle.research': {
          const key = path.slice('toggle.'.length) as 'web' | 'bash' | 'plan' | 'rag' | 'research';
          const wanted = /^(on|off)$/i.test(args) ? args.toLowerCase() === 'on' : !knobs[key];
          setKnobs((k) => ({ ...k, [key]: wanted }));
          say(wanted ? t('{what}: on', { what: t(SWITCH_LABEL[key]) }) : t('{what}: off', { what: t(SWITCH_LABEL[key]) }));
          return true;
        }
        case 'toggle.doc':
          if (panel.open && panel.tab === 'doc') panelDispatch({ type: 'close' });
          else panelDispatch({ type: 'open', tab: 'doc' });
          return true;
        case 'toggle.sidebar':
          laterRef.current.toggleSidebar();
          return true;
        case 'toggle._show': {
          const rows = (['web', 'bash', 'plan', 'rag', 'research', 'incognito'] as const).map((key) =>
            `| ${t(SWITCH_LABEL[key])} | ${knobs[key] ? t('on') : t('off')} |`,
          );
          report([
            `| ${t('Switch')} | ${t('State')} |`,
            '| --- | --- |',
            ...rows,
            `| ${t('Mode')} | ${knobs.mode === 'agent' ? t('Agent') : t('Chat')} |`,
            `| ${t('Working folder')} | ${workspace ? `\`${workspace}\`` : t('none')} |`,
          ].join('\n'));
          return true;
        }

        /* ── The working folder ── */
        case 'workspace': {
          const word = args.split(/\s+/)[0]?.toLowerCase() ?? '';
          const tail = args.slice(word.length).trim();
          if (!args || word === 'show' || word === 'status' || word === 'info') {
            report(workspace ? t('Working folder: `{ws}`', { ws: workspace }) : t('No working folder. `/workspace pick`, or `/workspace <path>`.'));
            return true;
          }
          if (word === 'clear' || word === 'off' || word === 'none' || word === 'unset') {
            setWorkspace('');
            say(t('Working folder cleared.'));
            return true;
          }
          if (word === 'pick' || word === 'browse' || word === 'open') {
            void pickWorkspace();
            return true;
          }
          const wanted = word === 'set' || word === 'cd' || word === 'use' ? tail : args;
          if (!wanted) {
            say(t('Usage: /workspace <path> · pick · clear'), 'warning');
            return true;
          }
          try {
            const vetted = await vetWorkspace(wanted);
            if (!vetted) {
              report(t('The server will not bind `{path}` as a working folder. If Faustus runs in Docker, use the path inside the container.', { path: wanted }), 'warning');
              return true;
            }
            setWorkspace(vetted);
            say(t('Working folder: {ws}', { ws: vetted }));
          } catch (error) {
            say((error as Error).message, 'danger');
          }
          return true;
        }
        case 'github':
        case 'github.labels':
        case 'github.notes':
        case 'github.release-check': {
          if (!workspace) {
            say(t('Pick a working folder first: /github looks at its repository.'), 'warning');
            return true;
          }
          const line = resolved.sub ? `${resolved.sub.name} ${args}`.trim() : args;
          if (line) report(t('Running /github {what}…', { what: line }));
          void cmd
            .githubCommand(workspace, line)
            .then((res) => {
              report(res.markdown || res.error || t('(no output)'), res.ok === false ? 'warning' : 'info');
              if (res.approval_id) setGhApproval({ id: res.approval_id, markdown: res.markdown ?? '' });
            })
            .catch((error) => say(`${t('Could not run /github')}: ${(error as Error).message}`, 'danger'));
          return true;
        }
        case 'sh': {
          if (!args) {
            say(t('Usage: /sh command'), 'warning');
            return true;
          }
          report(t('Running `{cmd}`…', { cmd: args }));
          await reportFrom(() => cmd.shellExec(args));
          return true;
        }

        /* ── Reports ── */
        case 'backup': {
          const word = args.split(/\s+/)[0]?.toLowerCase() ?? '';
          if (word === 'now') {
            say(t('Taking a snapshot of the data folder…'));
            await reportFrom(() => cmd.backupNow());
          } else if (word === 'verify') {
            await reportFrom(() => cmd.backupVerify(Number.parseInt(args.split(/\s+/)[1] ?? '1', 10) || 1));
          } else {
            await reportFrom(() => cmd.backupList());
          }
          return true;
        }
        case 'scorecard': {
          const words = args.toLowerCase().split(/\s+/).filter(Boolean);
          if (words[0] === 'clear' || words[0] === 'reset') {
            await reportFrom(() => cmd.scorecardClear());
            return true;
          }
          const here = words.some((word) => word === 'here' || word === 'project' || word === 'workspace');
          if (here && !workspace) {
            say(t('Pick a working folder first to see the scorecard for this project.'), 'warning');
            return true;
          }
          const days = Number.parseFloat(words.find((word) => Number.isFinite(Number.parseFloat(word))) ?? '30') || 30;
          await reportFrom(() => cmd.scorecard(days, here ? workspace : undefined));
          return true;
        }
        case 'researchfit': {
          const words = args.toLowerCase().split(/\s+/).filter(Boolean);
          if (words[0] === 'apply') await reportFrom(() => cmd.researchFitApply(words.includes('fixes')));
          else await reportFrom(() => cmd.researchFit());
          return true;
        }
        case 'agentsmd': {
          if (!workspace) {
            say(t('An AGENTS.md belongs to a folder: pick a working folder first.'), 'warning');
            return true;
          }
          await reportFrom(() => cmd.agentsMd(workspace, args.toLowerCase().includes('write')));
          return true;
        }
        case 'project': {
          const list = projects ?? [];
          // The project of this conversation is the one whose folder is bound.
          const here = workspace ? list.find((p) => p.workspace === workspace) : undefined;
          const lines = here
            ? [`### [${here.name}](/projects/${here.id})`, '', t('Folder: `{ws}`', { ws: workspace }), '', here.instructions ? t('It has standing instructions.') : t('No standing instructions yet: `/agentsmd` drafts them.'), '']
            : [`### ${t('No project bound')}`, '', workspace ? t('The folder `{ws}` does not belong to a project.', { ws: workspace }) : t('No working folder either.'), ''];
          lines.push(
            list.length
              ? [`#### ${tn(list.length, '{n} project', '{n} projects')}`, '', ...list.map((p) => `- [${p.name}](/projects/${p.id})${p.workspace ? ` — \`${p.workspace}\`` : ''}`)].join('\n')
              : t('No projects yet. [Projects](/projects) is where they start.'),
          );
          report(lines.join('\n'));
          return true;
        }
        case 'ping':
          say(t('Asking the endpoints…'));
          await reportFrom(() => cmd.ping());
          return true;
        case 'probe': {
          let endpointId: string | undefined;
          if (args) {
            const found = await cmd.endpointIdByName(args);
            if (!found) {
              report(t('No endpoint matches "{q}". /ping lists them.', { q: args }), 'warning');
              return true;
            }
            endpointId = found;
          }
          report(cmd.probeMarkdown([], false));
          try {
            const rows = await cmd.probe(endpointId, (partial) => report(cmd.probeMarkdown(partial, false)));
            report(cmd.probeMarkdown(rows, true));
          } catch (error) {
            say(`${t('Could not probe')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'find': {
          if (!args) {
            say(t('Usage: /find text'), 'warning');
            return true;
          }
          await reportFrom(() => cmd.findInChats(args));
          return true;
        }
        case 'search': {
          if (!args) {
            setKnobs((k) => ({ ...k, web: !k.web }));
            say(t('Web search: {state}', { state: knobs.web ? t('off') : t('on') }));
            return true;
          }
          setKnobs((k) => ({ ...k, web: true }));
          const sid = await ensureSession(args);
          if (sid) void run(sid, args);
          return true;
        }

        /* ── Memory, skills, indexed folders ── */
        case 'memory.list': {
          await reportFrom(async () => {
            const list = await listMemories();
            if (!list.length) return t('No memories yet. `/memory add text` saves one.');
            return [
              `| ${t('Id')} | ${t('Memory')} | ${t('Category')} |`,
              '| --- | --- | --- |',
              ...list.slice(0, 40).map((m) => `| \`${m.id}\` | ${m.text.replace(/\s+/g, ' ').slice(0, 120)} | ${m.category || '—'} |`),
              '',
              t('`/memory delete id` removes one; [Memory](/memory) is the screen.'),
            ].join('\n');
          });
          return true;
        }
        case 'memory.add': {
          if (!args) {
            say(t('Usage: /memory add what to remember'), 'warning');
            return true;
          }
          try {
            await addMemory(args, 'general', sessionId);
            say(t('Saved in the memory.'));
          } catch (error) {
            say(`${t('Could not save it')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'memory.delete': {
          if (!args) {
            report(t('Usage: /memory delete id (the ids come from /memory list).'), 'warning');
            return true;
          }
          try {
            await deleteMemory(args);
            say(t('Deleted.'));
          } catch (error) {
            say(`${t('Could not delete it')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'memory.search': {
          if (!args) {
            say(t('Usage: /memory search text'), 'warning');
            return true;
          }
          await reportFrom(async () => {
            const needle = args.toLowerCase();
            const hits = (await listMemories()).filter((m) => m.text.toLowerCase().includes(needle));
            if (!hits.length) return t('Nothing in the memory matches "{q}".', { q: args });
            return [`| ${t('Id')} | ${t('Memory')} |`, '| --- | --- |', ...hits.slice(0, 40).map((m) => `| \`${m.id}\` | ${m.text.replace(/\s+/g, ' ').slice(0, 160)} |`)].join('\n');
          });
          return true;
        }
        case 'note': {
          if (!args) {
            say(t('Usage: /note what you want to remember'), 'warning');
            return true;
          }
          try {
            const created = await createNote({ content: args });
            report(t('Saved in [Notes](/notes).'), 'info', {
              label: t('Undo'),
              onClick: () => void reportFrom(async () => {
                await deleteNote(created.id);
                return t('Undone — the note was deleted.');
              }),
            });
          } catch (error) {
            say(`${t('Could not save the note')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        // UX-09: a reminder is a note with a due date (`due_date`, the same
        // field `src/task_scheduler.py` already polls to fire one — no new
        // store, COMUN rule 4). `/reminder`'s own natural-language time
        // parsing reuses `/event`'s `quickParse` below rather than a second
        // date parser.
        case 'reminder': {
          if (!args) {
            say(t('Usage: /reminder when + what — e.g. "tomorrow 9am call the dentist"'), 'warning');
            return true;
          }
          try {
            const { quickParse } = await import('../adapters/calendar');
            const parsed = await quickParse(args);
            if (!parsed?.dtstart) {
              say(t('I did not understand when to remind you. Try "/reminder tomorrow 9am …", or use /note for one with no time.'), 'warning');
              return true;
            }
            const title = (parsed.summary || args).slice(0, 60);
            const created = await createNote({ title, content: args, dueDate: parsed.dtstart });
            say(t('Reminder set for {when}.', { when: new Date(parsed.dtstart).toLocaleString(locale(), { dateStyle: 'medium', timeStyle: 'short' }) }), 'info', {
              label: t('Undo'),
              onClick: () => void reportFrom(async () => {
                await deleteNote(created.id);
                return t('Undone — the reminder was deleted.');
              }),
            });
          } catch (error) {
            say(`${t('Could not set the reminder')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'todo': {
          if (!args) {
            say(t('Usage: /todo what has to be done'), 'warning');
            return true;
          }
          try {
            await createNote({ noteType: 'checklist', title: args.slice(0, 60), items: [{ text: args, done: false }] });
            report(t('Added to [Notes](/notes).'));
          } catch (error) {
            say(`${t('Could not add it')}: ${(error as Error).message}`, 'danger');
          }
          return true;
        }
        case 'event': {
          if (!args) {
            navigate('/calendar');
            return true;
          }
          try {
            const { createEvent, quickParse } = await import('../adapters/calendar');
            const parsed = await quickParse(args);
            if (!parsed?.dtstart) {
              say(t('I did not understand that as an event. The Calendar has a form.'), 'warning');
              navigate('/calendar');
              return true;
            }
            const uid = await createEvent({
              summary: parsed.summary || args,
              dtstart: parsed.allDay ? parsed.dtstart.slice(0, 10) : parsed.dtstart,
              dtend: parsed.allDay ? null : parsed.dtend || null,
              allDay: parsed.allDay,
              location: parsed.location,
              description: parsed.description,
            });
            say(`${t('Created')}: ${parsed.summary || args}${parsed.confidence < 0.6 ? t(' (check it)') : ''}`, 'info', uid ? {
              label: t('Undo'),
              onClick: () => void reportFrom(async () => {
                const { deleteEvent } = await import('../adapters/calendar');
                await deleteEvent(uid);
                return t('Undone — the event was deleted.');
              }),
            } : undefined);
          } catch (error) {
            say(`${(error as Error).message}. ${t('The Calendar has a form.')}`, 'warning');
          }
          return true;
        }
        case 'skills':
          await reportFrom(() => cmd.skillsMarkdown(args));
          return true;
        case 'reload-skills':
          await reportFrom(() => cmd.reloadSkills());
          return true;
        case 'rag.list':
          await reportFrom(() => cmd.ragList(args));
          return true;
        case 'rag.add': {
          if (!args) {
            say(t('Usage: /rag add /path/to/folder'), 'warning');
            return true;
          }
          report(t('Indexing `{dir}`…', { dir: args }));
          await reportFrom(() => cmd.ragAdd(args));
          return true;
        }
        case 'rag.refresh': {
          if (!args) {
            say(t('Usage: /rag refresh /path/to/folder'), 'warning');
            return true;
          }
          report(t('Indexing `{dir}`…', { dir: args }));
          await reportFrom(() => cmd.ragRefresh(args));
          return true;
        }
        case 'rag.remove': {
          if (!args) {
            say(t('Usage: /rag remove /path/to/folder'), 'warning');
            return true;
          }
          await reportFrom(() => cmd.ragRemove(args));
          return true;
        }

        /* ── Look and feel ── */
        case 'model': {
          if (!args) {
            say(route ? t('Model: {name} ({where})', { name: route.model, where: route.endpointName ?? route.kind ?? '' }) : t('No model yet.'));
            return true;
          }
          const needle = args.toLowerCase();
          const hit = routes.find((r) => r.model.toLowerCase() === needle) ?? routes.find((r) => r.model.toLowerCase().includes(needle));
          if (!hit) {
            report(t('No model matches "{q}". /models opens the list.', { q: args }), 'warning');
            return true;
          }
          explicitPick.current = true;
          setRouteId(hit.id);
          say(t('Model: {name}', { name: hit.model }));
          return true;
        }
        case 'theme': {
          const wanted = args.toLowerCase().trim();
          if (!wanted) {
            navigate('/settings?s=general');
            return true;
          }
          if (wanted === 'dark' || wanted === 'light' || wanted === 'system') {
            setMode(wanted as ThemeChoice);
            say(t('Appearance: {mode}', { mode: t(wanted === 'dark' ? 'dark' : wanted === 'light' ? 'light' : 'system') }));
            return true;
          }
          navigate(`/settings?s=general&theme=${encodeURIComponent(args.trim())}`);
          return true;
        }
        case 'shortcuts': {
          const binds = await getKeybinds();
          report(
            [
              `| ${t('Shortcut')} | ${t('What it does')} |`,
              '| --- | --- |',
              ...Object.entries(binds)
                .filter(([, combo]) => combo)
                .map(([action, combo]) => `| \`${combo}\` | ${t(KEYBIND_LABELS[action] ?? action)} |`),
              '',
              t('[Settings](/settings?s=shortcuts) is where they change.'),
            ].join('\n'),
          );
          return true;
        }
        case 'setup': {
          const provider = (resolved.sub?.name ?? args.split(/\s+/)[0] ?? '').toLowerCase();
          navigate('/settings?s=models');
          // A credential does not travel in a command: Settings is where the
          // endpoint is added, and the key goes in its own field.
          if (provider) report(t('Add **{provider}** here, in "Endpoints". If you typed the key, do not paste it into a command: it stays in the conversation.', { provider }), 'warning');
          return true;
        }

        /* ── Tours ── */
        case 'demo':
        case 'tour-compare':
        case 'tour-cookbook':
        case 'tour-research':
        case 'tour-library':
        case 'tour-theme':
        case 'tour-settings':
        case 'tour-gallery':
        case 'tour-brain':
        case 'tour-task-1':
        case 'tour-task-2':
          setNotice(null);
          startTour(path);
          return true;
        case 'tours': {
          if (args.toLowerCase().startsWith('reset')) {
            resetTours();
            say(t('The tours will offer themselves again.'));
            return true;
          }
          const seen = seenTours();
          report(
            [
              `| ${t('Tour')} | ${t('Where')} | ${t('Steps')} |`,
              '| --- | --- | ---: |',
              ...TOURS.map((tour) => `| \`/${tour.id}\` | ${t(tour.title)} | ${tour.steps.length}${seen.includes(tour.id) ? ' ·' : ''} |`),
              '',
              t('A dot marks the ones you have already seen. `/tours reset` offers them again.'),
            ].join('\n'),
          );
          return true;
        }

        /* ── The hidden ones ── */
        case 'flip':
        case 'roll':
        case '8ball':
        case 'fortune':
        case 'odyssey':
        case 'ascii':
        case 'matrix':
        case 'cowsay':
        case 'wisdom':
        case 'uptime':
        case 'color':
          setNotice({ text: '', tone: 'info', egg: makeEgg(path as EggKind, args, OPENED_AT) });
          return true;

        default:
          return false;
      }
    },
    [
      say,
      report,
      reportFrom,
      navigate,
      gen,
      pickThinkMode,
      workspace,
      setWorkspace,
      pickWorkspace,
      sessionId,
      sessions,
      turnsFromHistory,
      refreshSessions,
      turns,
      current,
      route,
      routes,
      setRouteId,
      projects,
      busy,
      ensureSession,
      run,
      knobs, openChatWorkspace,
      setKnobs,
      panel.open,
      panel.tab,
      modeCatalog,
      activeModeId,
      lang,
      pickBehaviorMode,
    ],
  );

  /** A worker's task delegated again (its "Repetir…" button). */
  const rerunWorker = useCallback(
    (task: DelegationTask) => {
      if (busy) {
        say(t('Wait for the delegation to finish before repeating a worker.'), 'warning');
        return;
      }
      const delegation: Delegation = { tasks: [task], parallel: false, reviewer: false };
      const label = delegationLabel(delegation);
      void ensureSession(label).then((sid) => {
        if (sid) void run(sid, label, { delegation });
      });
    },
    [busy, say, ensureSession, run],
  );

  /** A new conversation with everything up to and including this reply. */
  const forkFrom = useCallback(
    async (turn: Turn) => {
      if (!sessionId || !turns) return;
      const index = turns.findIndex((t) => t.id === turn.id);
      if (index === -1) return;
      const keep = (turn.historyIndex ?? index) + 1;
      try {
        const copy = await forkSession(sessionId, keep);
        refreshSessions();
        say(t('Forked as "{name}".', { name: copy.name }));
        const next = new URLSearchParams(params);
        next.set('s', copy.id);
        setParams(next);
      } catch (error) {
        say(`${t('Could not fork')}: ${(error as Error).message}`, 'danger');
      }
    },
    [sessionId, turns, refreshSessions, say, params, setParams],
  );

  /** Selected text from a reply, as a quote at the end of the draft. */
  // A pick in a ```choices``` / ```decision``` reply block: the answer goes
  // into the composer (replacing an empty draft, appended otherwise) and the
  // user sends it — a click never sends on its own.
  const replyFromBlock = useCallback((text: string) => {
    setDraft((d) => (d.trim() ? `${d.trimEnd()}\n\n${text}` : text));
    requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
    });
  }, []);

  const quote = useCallback(
    (text: string) => {
      const block = text
        .split('\n')
        .map((l) => `> ${l}`)
        .join('\n');
      setDraft((d) => (d.trim() ? `${d.trimEnd()}\n\n${block}\n\n` : `${block}\n\n`));
      requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (!el) return;
        el.focus();
        el.setSelectionRange(el.value.length, el.value.length);
      });
    },
    [],
  );

  // B2/B3 (CONTRATO_EXCURSOS.md): a passage or a whole turn, offered up to
  // branch a side thread — `exploreAnchor !== null` is what opens
  // `ExploreDialog`. Disabled in Nobody mode, same as `forkFrom` above: an
  // excurso is a real, persisted, listed session, exactly what incognito's
  // "nothing outlives the tab" promise rules out.
  const [exploreAnchor, setExploreAnchor] = useState<ExploreAnchor | null>(null);
  const onExplore = knobs.incognito ? undefined : (anchor: ExploreAnchor) => setExploreAnchor(anchor);

  // F3 (CONTRATO_CABLES2): "Condense up to here" — `condenseEnd` is the
  // 0-based history index the dialog defaults its range's END to (the
  // clicked turn); `null` closes the dialog.
  const [condenseEnd, setCondenseEnd] = useState<number | null>(null);
  const onCondense = useCallback((input: { historyIndex: number }) => setCondenseEnd(input.historyIndex), []);
  // The default START: the row right after the last condensed summary this
  // session already has, or 0 when there is none — `turns` carries every
  // condensed row's own `[from, to]` range (`turnsFromHistory`).
  const condenseDefaultStart = useMemo(() => {
    let after = 0;
    for (const turn of turns ?? []) {
      if (turn.condensed) after = Math.max(after, turn.condensed.to + 1);
      if (turn.folded) after = Math.max(after, (turn.historyIndex ?? 0) + 1);
    }
    return after;
  }, [turns]);
  const onExpandCondensed = useCallback(
    (historyIndex: number) => {
      if (!sessionId) return;
      expandCondensed(sessionId, historyIndex)
        .then(() => turnsFromHistory(sessionId))
        .then((result) => setTurns(result.turns))
        .catch((error: Error) => say(`${t('Could not expand that summary')}: ${error.message}`, 'danger'));
    },
    [sessionId, turnsFromHistory, say],
  );

  const refreshModels = useCallback(() => {
    setRefreshingModels(true);
    listModels(undefined, true)
      .then((list) => {
        setRoutes(list);
        say(t('{n} models in {places} endpoints.', { n: list.length, places: new Set(list.map((r) => r.endpointId)).size }));
      })
      .catch(() => say(t('Could not refresh the models.'), 'danger'))
      .finally(() => setRefreshingModels(false));
  }, [say]);

  const lastSent = useMemo(() => {
    for (let i = (turns?.length ?? 0) - 1; i >= 0; i--) {
      const t = turns?.[i];
      if (t?.role === 'user' && t.text) return t.text;
    }
    return undefined;
  }, [turns]);

  // "Dirigir…" — a user message on the live turn. The model picks it up
  // while generating (or before its next step if a tool is in flight).
  const steerLive = useCallback(async (text: string, composed?: string): Promise<boolean> => {
    const message = text.trim();
    if (!sessionId || !message) return false;
    // 20-09-2026: the steer bubble used to go in before the server had taken
    // the message, so a refused steer (the turn is parked on an approval, or
    // it ended between the render and this send) left the text shown as
    // delivered while it had gone nowhere. Show it only once accepted; the
    // caller reopens it as a normal turn otherwise.
    const runId = runIdRef.current;
    const signal = controllerRef.current?.signal;
    const visit = visitRef.current;
    const pendingId = pendingOutboxFor(sessionId)?.id;
    const clientId = newClientId();
    const ok = await steerChat(sessionId, message, { runId, mode: 'steer', clientSteerId: clientId });
    if (!ok) return false;
    // Taken: the box drops it whatever happened to the run meanwhile. Edits made
    // during the request stay, even when they end in the same words, and so
    // does the box of another conversation: each is another composition.
    clearSent(composed);
    if (visibleSession.current !== sessionId || visitRef.current !== visit ||
        pendingOutboxFor(sessionId)?.id !== pendingId || signal?.aborted) return ok;
    // Only the view that sent it may show it: same chat, same live run and the
    // same subscription. Leaving and coming back (A -> B -> A) or a newer run
    // in A reloads the saved steer from history instead of adding a copy.
    const sameView = runIdRef.current === runId && controllerRef.current?.signal === signal;
    if (sameView) {
      setTurns((list) => appendSteer(list, message, false, undefined, { runId, signal, via: 'accepted', clientId }));
    }
    return ok;
  }, [sessionId, clearSent]);

  // #235: a message from another agent arrived while nothing was running here (an urgent one
  // wakes the chat and the turn happens on the server): read the history again to show it.
  const reloadAfterAgentMail = useCallback(() => {
    if (!sessionId) return;
    turnsFromHistory(sessionId).then((fresh) => setTurns(fresh.turns)).catch(() => undefined);
  }, [sessionId]);
  // #3257: the agent that works this thread (Faustus or a CLI runner) and its runs.
  const threadAgent = useThreadAgent(sessionId && !groupMode ? sessionId : null, reloadAfterAgentMail);

  const literalShellInFlight = useRef(false);
  const showShellResult = useCallback(async (result: ShellResult): Promise<void> => {
    if (!busy) {
      if (sessionId === result.session_id) {
        const fresh = await turnsFromHistory(result.session_id);
        setTurns(fresh.turns);
        setTitle(fresh.name);
      } else navigate(`/studio?s=${encodeURIComponent(result.session_id)}`);
    }
    refreshSessions();
    if (result.approval_id) {
      const key = result.approval_id;
      const answer = (decision: 'approve_action' | 'deny') => {
        void shellApproval(key, decision).then(showShellResult)
          .catch((error: Error) => say(error.message, 'danger'));
      };
      setNotice({ text: t(result.result.error ?? 'This shell command needs approval.'), tone: 'warning',
        action: { label: t('Allow once'), onClick: () => answer('approve_action') },
        secondaryAction: { label: t('Deny'), onClick: () => answer('deny') },
      });
    } else if (busy) {
      say(result.result.output ?? result.result.stdout ?? result.result.error ?? t('Shell command finished.'),
          result.result.blocked ? 'warning' : 'info');
    } else setNotice(null);
  }, [busy, sessionId, turnsFromHistory, navigate, refreshSessions, say]);

  useEffect(() => {
    if (!sessionId) return;
    let live = true;
    void pendingShellCommand(sessionId).then(({ approval }) => {
      if (live && approval) void showShellResult({ session_id: sessionId,
        approval_id: approval.approval_id, result: { error: approval.reason, blocked: true } });
    }).catch(() => undefined);
    return () => { live = false; };
  }, [sessionId, showShellResult]);

  /* ── Send ── */
  const send = useCallback(
    async (text: string, composed?: string) => {
      let message = text.trim();
      if ((!message && attachments.length === 0) || sendingMessage.current) return;
      let canSendAfterRejectedSteer: (() => boolean) | undefined;
      if (message.startsWith('!!')) {
        if (literalShellInFlight.current) return;
        const command = message.slice(2).trim();
        if (!command) { say(t('Type a shell command after !!.'), 'warning'); return; }
        literalShellInFlight.current = true;
        say(t('Running `{cmd}`…', { cmd: command }));
        try {
          const result = await shellCommand({ command, session_id: sessionId ?? '',
            workspace, project_id: project?.id, autonomy_preset: effectiveAutonomy });
          if (composed !== undefined && composition.id !== composed && !sessionId) {
            writeDraftFor(result.session_id, composition.text, composition.id);
          }
          clearSent(composed);
          if (!sessionId && attachments.length) writeAttachmentsFor(result.session_id, attachments, knobs.incognito);
          await showShellResult(result);
        } catch (error) { say((error as Error).message, 'danger'); }
        finally { literalShellInFlight.current = false; }
        return;
      }
      if (busy && !groupMode) {
        if (!message) return;
        // A parked turn (waiting on an approval card or a question) still
        // looks "live" here, and the server refuses a steer for it. Rather
        // than dropping the message with a warning — which is what left the
        // screen stuck on "Waiting for the model" with an orphaned card —
        // fall through and open a new turn; `run()` marks the pending card
        // superseded as it starts (20-09-2026).
        const visit = visitRef.current;
        const epoch = runEpoch.current;
        const subscription = controllerRef.current;
        const pendingId = sessionId ? pendingOutboxFor(sessionId)?.id : undefined;
        canSendAfterRejectedSteer = () => visibleSession.current === sessionId && visitRef.current === visit &&
          runEpoch.current === epoch && (!controllerRef.current || controllerRef.current === subscription) &&
          (!sessionId || pendingOutboxFor(sessionId)?.id === pendingId);
        if (await steerLive(message, composed) || !canSendAfterRejectedSteer()) return;
        setBusy(false);
        controllerRef.current?.abort();
        controllerRef.current = null;
        runIdRef.current = null;
      }

      const parsed = message ? parseCommand(message) : null;
      const researchRequest = parsed?.resolved?.command.name === 'research' && Boolean(parsed.args);
      if (researchRequest && parsed) message = parsed.args;
      else if (parsed) {
        clearSent(composed);
        await runCommand(parsed.name, parsed.args);
        return;
      }

      // `#regla` on its own line: a standing rule for the project, not a message.
      if (/^#(?!#)\s*\S/.test(message) && !message.includes('\n')) {
        clearSent(composed);
        await runCommand('remember', message.replace(/^#\s*/, ''));
        return;
      }

      if (groupMode) {
        if (!groupId) { startNewGroup(); return; }
        sendingMessage.current = true; setPreparingMessage(true);
        const sent = attachments;
        try {
          await sendToGroup(withImageReferences(message, sent), sent, researchRequest || undefined, composed);
          if (visibleSession.current !== groupId) return;
          clearSent(composed);
          const ids = new Set(sent.map((item) => item.id));
          setAttachments((list) => list.filter((item) => !ids.has(item.id)));
          setNotice(null);
        } catch (error) { say((error as Error).message, 'danger'); }
        finally { sendingMessage.current = false; setPreparingMessage(false); }
        return;
      }

      sendingMessage.current = true;
      setPreparingMessage(true);
      try {
        const sent = attachments;
        // CONTRATO_MODOS Lote B: read BEFORE ensureSession, which may create
        // a session and asynchronously update the `sessionId` prop — this is
        // the one moment that reliably tells "no session existed yet" apart
        // from "one already did".
        const isNewSession = !sessionId;
        const sid = await ensureSession(message || sent.map((a) => a.name).join(', '));
        if (!sid || canSendAfterRejectedSteer?.() === false) return;
        const execution = await executionForSend(sid);
        if (canSendAfterRejectedSteer?.() === false) return;
        clearSent(composed);
        // A fresh chat becomes a session on its first send; the message left
        // through `new`, so `new` must not offer it again to the next chat.
        if (!sessionId) writeDraftFor(null, '');
        const sentIds = new Set(sent.map(item => item.id));
        setAttachments(list => list.filter(item => !sentIds.has(item.id)));
        setNotice(null);
        // A mode picked before this session existed: persist it now that
        // there is finally a session id to persist it to (fire-and-forget —
        // the turn itself already carries the same id in its own body,
        // `run()`'s `behaviorMode` below, so a slow or failed persist never
        // costs this first reply the mode it was sent with).
        if (isNewSession && pendingModeId) void setSessionMode(sid, pendingModeId).catch(() => undefined);
        // A chat mode picked before the session existed is stored (and the
        // prompt settings pinned with it) BEFORE the first turn reads it.
        if (isNewSession && pendingChatMode) {
          chatModeTouched.current = sid;
          setChatModeState(pendingChatMode);
          await setChatMode(sid, pendingChatMode).then((view) => setChatModeState(view.mode)).catch(() => undefined);
        }
        // #3257: a thread worked by another agent (Claude Code, Codex…) sends
        // the message to it; its answer is written into the thread.
        if (!isNewSession && threadAgent.usesRunner) {
          await threadAgent.sendTurn(sid, withImageReferences(message, sent));
          return;
        }
        void run(sid, withImageReferences(message, sent), { research: researchRequest || undefined, attachments: sent, behaviorMode: isNewSession ? pendingModeId ?? undefined : undefined, execution: { sid, value: execution } });
      } catch {
        // The resolution failure is shown next to the composer; the draft and
        // attachments were not consumed.
      } finally {
        sendingMessage.current = false;
        setPreparingMessage(false);
      }
    },
    [attachments, busy, runCommand, ensureSession, executionForSend, run, sessionId, pendingModeId, pendingChatMode, steerLive, composition, clearSent,
      workspace, project, effectiveAutonomy, showShellResult, say, knobs.incognito, groupId, groupMode, sendToGroup, startNewGroup, threadAgent],
  );

  /* Notas → "Resolver con el agente": sends as soon as a route is known and
     links the new conversation back to the note (`agent_session_id`). */
  useEffect(() => {
    const pending = autoSendRef.current;
    if (!pending || busy || !route) return;
    if (pending.mode && knobs.mode !== pending.mode) return;
    autoSendRef.current = null;
    void (async () => {
      setDraft('');
      const sid = await ensureSession(pending.text.split('\n').find((l) => l.trim() && !l.startsWith('Ayúdame') && !l.startsWith('Help me')) ?? pending.text);
      if (!sid) return;
      if (pending.noteId) {
        void import('../adapters/notes')
          .then((m) => m.updateNote(pending.noteId as string, { agentSessionId: sid }))
          .catch(() => undefined);
      }
      void run(sid, pending.text, { attachments: [] });
    })();
  }, [busy, route, ensureSession, run, knobs.mode]);

  const stop = useCallback(() => {
    if (groupId) { void groupConversation.stop().catch((error: Error) => say(error.message, 'danger')); return; }
    interruptedRejoinRef.current = null;
    controllerRef.current?.abort(STOP_CHAT_ABORT);
    controllerRef.current = null;
    // Closing our stream stops nothing: the run is detached. The server only
    // cancels it when it hears the run's own id back, so a Stop without one
    // was a button that did nothing but hide the evidence.
    const runId = runIdRef.current;
    runIdRef.current = null;
    if (sessionId) {
      void stopChat(sessionId, runId).then((stopped) => {
        refreshActivity();
        if (!stopped) say(t('I could not stop it: it is finishing on the server. It will save what it has.'), 'warning');
      });
    }
    patchLast((t) => ({ ...apply(t, { type: 'done' }), halted: 'stopped' }));
    setBusy(false);
  }, [sessionId, patchLast, say, groupId, groupConversation]);

  // TASK-04/UX-04: the Stop menu's harsher scopes ("Cancel task"/"Cancel all
  // work") and the softer "Stop generation" (also what Escape now sends —
  // see Composer.tsx). Same local bookkeeping as the original `stop` above;
  // only which server scope is asked for differs.
  const stopScoped = useCallback((scope: 'generation' | 'task' | 'work') => {
    interruptedRejoinRef.current = null;
    controllerRef.current?.abort(STOP_CHAT_ABORT);
    controllerRef.current = null;
    const runId = runIdRef.current;
    runIdRef.current = null;
    if (sessionId) {
      void stopChat(sessionId, runId, scope).then((ok) => {
        refreshActivity();
        if (!ok) say(t('I could not stop it: it is finishing on the server. It will save what it has.'), 'warning');
      });
    }
    patchLast((t) => ({ ...apply(t, { type: 'done' }), halted: 'stopped' }));
    setBusy(false);
  }, [sessionId, patchLast, say]);

  /* The turn stays on screen until the server says it has stopped: it keeps
     what was written, its message id and its numbers. A tool in flight ends
     its step first; asking a second time cuts the run without waiting. */
  const haltAsked = useRef(false);
  useEffect(() => { if (!busy) haltAsked.current = false; }, [busy]);
  const pauseGeneration = useCallback(() => {
    const controller = controllerRef.current;
    if (!sessionId || !controller || haltAsked.current) { stop(); return; }
    haltAsked.current = true;
    patchLast((turn) => (turn.streaming ? { ...turn, halting: true } : turn));
    void pauseChat(sessionId, runIdRef.current).then((ok) => {
      refreshActivity();
      if (!ok && controllerRef.current === controller) stop();
    });
  }, [sessionId, patchLast, stop]);

  const cancelTask = useCallback(() => stopScoped('task'), [stopScoped]);
  const cancelWork = useCallback(() => stopScoped('work'), [stopScoped]);

  // "Enviar después" — held server-side, delivered as a new turn once this
  // one ends; never touches the live turn.
  const queueSend = useCallback((text: string, composed?: string) => {
    if (!sessionId) return;
    void steerChat(sessionId, text, { runId: runIdRef.current, mode: 'queue' }).then((ok) => {
      if (!ok) { say(t('I could not queue that — nothing is running right now.'), 'warning'); return; }
      clearSent(composed);
      window.dispatchEvent(new Event(QUEUE_CHANGED));
    });
  }, [sessionId, say, clearSent]);

  // H19: a "send after" message is handed to the client once its turn has
  // ended (the server never starts a turn by itself). The client sends it as
  // a normal turn and only then acknowledges it; until that acknowledgement
  // the server does not call it delivered, and a restart in between drops it
  // with a reason and carries it into the next turn's context.
  const claimingSends = useRef(false);
  const busyNow = useRef(false);
  busyNow.current = busy;
  useEffect(() => {
    if (groupMode || !sessionId || busy || executionBlocked || claimingSends.current || knobs.incognito) return;
    claimingSends.current = true;
    void (async () => {
      try {
        const { messages } = await claimQueuedSends(sessionId);
        if (messages.length === 0) return;
        // Everything held for this turn goes out as one new turn, in the
        // order it was typed; each receipt is acknowledged once it has gone.
        const joined = messages.map((m) => m.text).join('\n\n');
        if (busyNow.current) {
          // The user started another turn while we were asking: hold the text
          // again behind that one instead of interleaving two turns.
          if (!(await steerChat(sessionId, joined, { runId: runIdRef.current, mode: 'queue' }))) return;
        } else {
          void run(sessionId, joined);
        }
        for (const m of messages) await acknowledgeQueuedSend(m.receiptId);
      } finally {
        claimingSends.current = false;
      }
    })();
  }, [busy, executionBlocked, sessionId, run, knobs.incognito, groupMode]);

  /* ── Earlier answers (‹ 1/3 ›): what a regenerate or an edit replaced ── */
  const [answerVersions, setAnswerVersions] = useState<Record<string, AnswerVersion[]>>({});
  const turnCount = turns?.length ?? 0;
  useEffect(() => {
    if (!sessionId || busy || knobs.incognito) {
      if (!sessionId) setAnswerVersions({});
      return;
    }
    const controller = new AbortController();
    listAlternatives(sessionId, controller.signal)
      .then(setAnswerVersions)
      .catch(() => {
        /* no arrows rather than a broken chat */
      });
    return () => controller.abort();
  }, [sessionId, busy, turnCount, knobs.incognito]);

  const adoptVersion = useCallback(
    async (versionId: string) => {
      if (!sessionId) return;
      try {
        await restoreVersion(sessionId, versionId);
        const refreshed = await turnsFromHistory(sessionId);
        setTurns(refreshed.turns);
        setAnswerVersions(await listAlternatives(sessionId));
        say(t('Now using that version of the answer.'));
      } catch (error) {
        say(`${t('Could not restore')}: ${(error as Error).message}`, 'danger');
      }
    },
    [sessionId, say],
  );

  /* ── Message actions ── */
  const regenerateFrom = useCallback(
    async (turn: Turn, text?: string) => {
      if (!sessionId || !turns) return;
      const index = turns.findIndex((t) => t.id === turn.id);
      if (index === -1) return;
      // The server counts its own messages, which may include ones the list
      // hides; prefer the position it gave us, fall back to the list's.
      const keep = turn.historyIndex ?? index;
      try {
        await truncateSession(sessionId, keep, text === undefined ? 'regenerate' : 'edit');
      } catch (error) {
        say(`${t('Could not prepare the regeneration')}: ${(error as Error).message}`, 'danger');
        return;
      }
      setTurns(turns.slice(0, index));
      void run(sessionId, text ?? turn.text, { attachments: turn.attachments });
    },
    [sessionId, turns, run, say],
  );

  /** F1 (CONTRATO_CABLES2): "Regenerar la última (turno M)" from the wiring
   *  panel — the panel only knows the 0-based history index of the reply to
   *  redo; this looks the matching turn up and hands it to the SAME
   *  truncate+resend `regenerateFrom` above, exactly like the transcript's
   *  own "Regenerate" button. */
  const onRegenerateTurn = useCallback(
    (historyIndex: number) => {
      const turn = turns?.find((tn) => tn.historyIndex === historyIndex);
      if (turn) void regenerateFrom(turn);
    },
    [turns, regenerateFrom],
  );

  const onEdit = useCallback(
    async (turn: Turn, text: string, regenerate: boolean) => {
      if (!sessionId) return;
      if (regenerate) {
        await regenerateFrom(turn, text);
        return;
      }
      if (!turn.dbId) return;
      try {
        await editMessage(sessionId, turn.dbId, text);
        setTurns((list) => list?.map((t) => (t.id === turn.id ? { ...t, text, edited: true } : t)) ?? list);
      } catch (error) {
        say(`${t('Could not save the edit')}: ${(error as Error).message}`, 'danger');
      }
    },
    [sessionId, regenerateFrom, say],
  );

  /**
   * Deleting a message is final: the server drops the row and, unlike
   * truncating, keeps no version to restore. So it asks first and then says
   * plainly that it is gone — the previous interface deleted on the first
   * click with nothing but a toast afterwards.
   */
  const [confirmDelete, setConfirmDelete] = useState<Turn | null>(null);

  const onDelete = useCallback((turn: Turn) => setConfirmDelete(turn), []);

  const deleteNow = useCallback(
    async (turn: Turn) => {
      setConfirmDelete(null);
      if (!sessionId || !turn.dbId) return;
      try {
        await deleteMessages(sessionId, [turn.dbId]);
        setTurns((list) => list?.filter((t) => t.id !== turn.id) ?? list);
        say(t('Message deleted.'));
      } catch (error) {
        say(`${t('Could not delete the message')}: ${(error as Error).message}`, 'danger');
      }
    },
    [sessionId, say],
  );

  const openSession = (id: string | null) => {
    if (groupMode && !id) {
      startNewGroup();
      return;
    }
    if (groupContext) { groupContext.onSelect(id || ''); setDrawerOpen(false); return; }
    // Group parents open this same Studio, with the native group conductor.
    if (id && knownGroupParents().has(id)) {
      navigate(`/studio?agora=${encodeURIComponent(id)}`);
      return;
    }
    const next = new URLSearchParams(params);
    next.delete('agora');
    if (id) next.set('s', id);
    else next.delete('s');
    setParams(next);
    setDrawerOpen(false);
    requestAnimationFrame(() => textareaRef.current?.focus());
  };

  extrasRef.current = {
    fork: () => {
      const last = [...(turns ?? [])].reverse().find((t) => t.role === 'assistant' && t.dbId);
      if (last) void forkFrom(last);
      else say(t('Nothing to fork yet.'), 'warning');
    },
    tts: () => {
      const last = [...(turns ?? [])].reverse().find((t) => t.role === 'assistant' && t.text);
      if (last) void speak(last.text, { sessionId, onUnavailable: (message) => say(message, 'info') })
        .catch(() => say(t('No voice available.'), 'warning'));
      else say(t('There is no reply to read.'), 'warning');
    },
  };

  /* ── Keyboard shortcuts: the previous interface's, with its keybinds ── */
  const shortcutsRef = useRef<Record<string, () => void>>({});
  const deleteArmedRef = useRef(0);
  const narrow = () => window.matchMedia('(max-width: 1023px)').matches;
  const shownProposals = useRef(new Set<string>());
  useEffect(() => {
    const born = sessionId ? proposals.list.find((p) => p.session === sessionId && p.pending > 0 && !shownProposals.current.has(p.id)) : undefined;
    if (!born) return;
    shownProposals.current.add(born.id);
    if (autoOpenEnabled()) panelDispatch({ type: 'open', tab: 'propuestas' });
  }, [proposals.list, sessionId, panelDispatch]);

  const toggleSidebar = () => {
    if (narrow()) {
      setDrawerOpen((v) => !v);
      return;
    }
    // While the App tab is at its automatic width the list steps aside to give the app room (narrow windows
    // only); asking for the list brings it back for as long as the App tab stays.
    if (panel.open && isWideTab(panel.tab) && panel.widthAuto && !paneKeep && window.matchMedia('(min-width: 1280px) and (max-width: 1699px)').matches) {
      setPaneKeep(true);
      return;
    }
    setPaneHidden((v) => {
      writeJson(PANE_KEY, { hidden: !v });
      return !v;
    });
  };
  laterRef.current = { openSession, toggleSidebar };

  shortcutsRef.current = {
    search: () => {
      if (narrow()) setDrawerOpen(true);
      else setPaneHidden(false);
      requestAnimationFrame(() => searchRef.current?.focus());
    },
    toggle_sidebar: toggleSidebar,
    toggle_nav: flipNav,
    new_session: () => openSession(null),
    fav_session: () => {
      if (!sessionId || !current) return;
      setSessionImportant(sessionId, !current.isImportant)
        .then(() => {
          refreshSessions();
          say(current.isImportant ? t('Removed from favourites.') : t('Marked as favourite.'));
        })
        .catch(() => say(t('Could not change the favourite.'), 'danger'));
    },
    delete_session: () => {
      if (!sessionId) return;
      const now = Date.now();
      if (now - deleteArmedRef.current > 4000) {
        deleteArmedRef.current = now;
        say(t('Press the shortcut again within 4 s to delete this conversation.'), 'warning');
        return;
      }
      deleteArmedRef.current = 0;
      deleteSession(sessionId)
        .then(() => {
          refreshSessions();
          openSession(null);
          say(t('Conversation deleted.'));
        })
        .catch(() => say(t('Could not delete it.'), 'danger'));
    },
    cancel: () => {
      if (busy) stop();
      stopSpeaking();
    },
    tts: () => {
      const last = [...(turns ?? [])].reverse().find((t) => t.role === 'assistant' && t.text);
      if (last) void speak(last.text, { sessionId, onUnavailable: (message) => say(message, 'info') })
        .catch(() => say(t('No voice available.'), 'warning'));
    },
    incognito: () => setKnobs((k) => ({ ...k, incognito: !k.incognito })),
    settings: () => navigate('/settings'),
    focus_input: () => textareaRef.current?.focus(),
    open_calendar: () => navigate('/calendar'),
    open_compare: () => navigate('/compare'),
    open_cookbook: () => navigate('/cookbook'),
    open_research: () => { setKnobsState(current => ({ ...current, research: true })); textareaRef.current?.focus(); },
    open_gallery: () => navigate('/library?type=imagen'),
    open_library: () => navigate('/library'),
    open_memory: () => navigate('/memory'),
    open_notes: () => navigate('/notes'),
    open_tasks: () => navigate('/automations'),
    open_theme: () => navigate('/settings?s=general'),
  };
  useEffect(() => {
    let binds: Record<string, string> | null = null;
    void getKeybinds().then((b) => {
      binds = b;
    });
    const onKey = (e: KeyboardEvent) => {
      if (!binds) return;
      const target = e.target as HTMLElement | null;
      const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable);
      for (const [action, combo] of Object.entries(binds)) {
        if (!combo || !matchesCombo(e, combo)) continue;
        // Holding a key needs its release too: the composer listens for this one.
        if (action === 'dictate') return;
        // Plain Escape inside the composer is its own affair (stop / close
        // the pickers); the global one only runs outside text fields.
        if (action === 'cancel' && typing) return;
        // With a dialog, menu or popover open, Escape belongs to it (Radix
        // listens on the document, below this capture listener).
        if (action === 'cancel' && document.querySelector('#fs-overlay-root [data-state="open"], #fs-overlay-root [role="dialog"]')) return;
        // Ctrl+K is the shell palette's; leave it alone.
        if (action === 'search' && combo === 'ctrl+k') return;
        // The previous shell's keyboard-shortcuts.js still listens on the
        // document underneath the pilot and would act twice (Ctrl+Alt+N made
        // it create an empty session of its own). This listener runs in the
        // capture phase on window, so stopping here keeps the key ours.
        e.stopPropagation();
        const fn = shortcutsRef.current[action];
        if (!fn) return;
        e.preventDefault();
        fn();
        return;
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, []);

  /* CMP-01-layout: Ctrl+Alt+L cycles conversation → document → review. Its
     own listener (not a `getKeybinds()` action above) because that table
     lives in adapters/settings.ts, which W2-A2 does not own — this combo is
     not in DEFAULT_KEYBINDS/KEYBIND_LABELS and so cannot collide with a
     configured one. */
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!matchesCombo(e, 'ctrl+alt+l')) return;
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable)) return;
      e.preventDefault();
      setLayout(layout === 'conversation' ? 'document' : layout === 'document' ? 'review' : 'conversation');
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [layout, setLayout]);

  const pending = Boolean(groupConversation.ask) || (turns?.length ? Boolean(turns[turns.length - 1].ask) : false);
  const place = useChatPlace({ sessionId, title, turns, draft, off: groupMode || quickQuestion || knobs.incognito });
  /* What the transcript, the list and the panel call back: steady, so a keystroke in the composer
     or a word arriving does not draw them again. */
  const talk = useSteady<TranscriptHandlers>({
    onApproval: (turn, decision) => {
      if (sessionId && turn.ask?.approvalId) void run(sessionId, '', { approval: { id: turn.ask.approvalId, decision } });
    },
    // CALL-07/TASK-04: answers a specific ask_user question — like onApproval above, this calls run()
    // directly rather than send() (which manages the composer draft); a question answer never touches
    // `draft`, so a 409 rejection (shown as an error bubble via sendTurn's questionRejectionMessage)
    // leaves whatever the user was mid-typing untouched.
    onAnswer: (turn, text, optionIds) => {
      if (sessionId) void run(sessionId, text, { questionId: turn.ask?.questionId, optionIds, revision: turn.ask?.revision });
    },
    onEdit,
    onRegenerate: (turn) => void regenerateFrom(turn),
    onResume: () => { if (sessionId) void run(sessionId, t('Go on from where you left off.')); },
    onDelete,
    onNotice: say,
    onUseVersion: (id) => void adoptVersion(id),
    onOpenFile: workspace || turns?.some((turn) => turn.summary?.workspace) ? (path, folder) => {
      const where = folder || workspace;
      if (where) panelDispatch({ type: 'file', workspace: where, path });
      else say(t('Choose the folder of this conversation to open its files.'));
    } : undefined,
    onOpenDoc: (docId, title) => {
      const open = (id: string) => panelDispatch({ type: 'doc', doc: { streaming: false, id, title: '', language: '', content: '', version: 0, suggestions: [] } });
      if (docId) { open(docId); return; }
      // A link the model wrote without its id: find the document by title.
      const wanted = (title || '').trim();
      if (!wanted) return;
      void import('../adapters/documents').then(({ loadDocLibrary }) => loadDocLibrary({ search: wanted, limit: 5 }))
        .then((page) => {
          const hit = page.documents.find((d) => d.title.trim() === wanted) ?? page.documents[0];
          if (hit) open(hit.id); else say(t('No document called «{title}» was found.', { title: wanted }), 'warning');
        })
        .catch((error) => say((error as Error).message, 'danger'));
    },
    onOpenEvidence: setEvidenceRef,
    onRerun: rerunWorker,
    onFork: knobs.incognito ? undefined : (turn) => void forkFrom(turn),
    onQuote: quote,
    onExplore,
    onCondense: knobs.incognito ? undefined : onCondense,
    onExpandCondensed: knobs.incognito ? undefined : onExpandCondensed,
    onOpenSourceControl: () => panelDispatch({ type: 'open', tab: 'git' }),
    onOpenBoardIssue: (id) => panelDispatch({ type: 'board-issue', id }),
  });
  const list = useSteady({ onOpen: openSession, onChanged: refreshSessions, onNotice: say });

  const isEmpty = !sessionId && turns !== null && turns.length === 0;
  const groupSessions: ChatSession[] | null = groups?.map((group) => sessions?.find((session) => session.id === group.parentId) ?? {
    id: group.parentId, name: '[GRP] ' + group.name, model: group.participants.map(speakerName).join(', '), endpointUrl: '',
    mode: group.executionMode ?? 'agent', messageCount: 0, lastMessageAt: null, createdAt: null,
    folder: groupContext?.project?.folder ?? null, isImportant: false, hasDocuments: false, hasImages: false, totalTokens: 0,
  }) ?? null;

  return (
    <div className="fs-studio" style={{['--fs-panel-width' as string]:`${panel.width}px`}} data-testid="studio" data-gone={loadError === 'gone' || undefined} data-voice={Boolean(voiceSession && voiceSession === sessionId) || undefined} data-drawer={drawerOpen || undefined} data-pane={paneHidden || chatTool ? 'hidden' : undefined} data-panel={panel.open || chatTool || undefined} data-chat-tool={chatTool || undefined} data-incognito={knobs.incognito || undefined} data-layout={layout} data-panel-tab={panel.open ? panel.tab : undefined} data-width-auto={panel.open && panel.widthAuto ? 'true' : undefined} data-pane-keep={paneKeep || undefined} data-maximized={panel.open && panel.maximized && isWideTab(panel.tab) ? 'true' : undefined}>
      <SessionsPane
        sessions={groupMode ? groupSessions : sessions}
        currentId={sessionId}
        filter={filter}
        setFilter={setFilter}
        searchRef={searchRef}
        {...list}
      />
      {drawerOpen && <button type="button" className="fs-studio__scrim" aria-label={t('Close the conversation list')} onClick={() => setDrawerOpen(false)} />}

      <section className="fs-studio__stage">
        {quickQuestion ? <QuickQuestion input={textareaRef} onContinue={async () => {
          const text = textareaRef.current?.value ?? draft;
          const files = [...attachments];
          try {
            const hasDraft = Boolean(text || files.length);
            const sid = sessionId || (hasDraft ? await ensureSession(t('Quick question')) : undefined);
            if (sid === null) return;
            if (sid && (hasDraft || !busy)) {
              writeDraftFor(sid, text);
              writeAttachmentsFor(sid, files, knobs.incognito);
              if (!knobs.incognito) await saveSessionDraft(sid, text, files.map(a => a.id));
            }
            if (window.faustusQuick) await window.faustusQuick.openStudio(sid);
            else navigate(sid ? '/studio?s=' + encodeURIComponent(sid) : '/studio');
          } catch (error) { say((error as Error).message, 'danger'); }
        }} /> : <header className="fs-studio__head">
          {!isMobile && <span className="fs-studio__drawer-btn"><IconButton icon={PanelLeft} size="sm" aria-expanded={drawerOpen || (!paneHidden && !chatTool)} label={t('Show or hide the conversations (Ctrl+B)')}
            onClick={() => { if (chatTool) { openChatWorkspace(null); if (paneHidden) toggleSidebar(); } else toggleSidebar(); }} testId="studio-drawer" /></span>}
          <h1 className="fs-studio__title" title={title || undefined}>
            {groupMode ? groupConversation.group?.name || t('New room') : sessionId ? stripGroupPrefix(current?.name || title || t('Conversation')) : t('New conversation')}
          </h1>
          {project && (
            <Link to={`/projects/${encodeURIComponent(project.id)}`} className="fs-studio__chip fs-studio__project" title={t('Open the project {name}', { name: project.name })} data-testid="studio-project">
              <FolderKanban size={13} aria-hidden="true" />
              <span>{project.name}</span>
            </Link>
          )}
          {groupMode && <Link className="fs-studio__chip" data-testid="studio-group-tasks"
            to={project ? `/projects/${encodeURIComponent(project.id)}?tab=objetivos` : `/agora?space_id=${encodeURIComponent(homeSpace)}&mode=development`}>
            <CheckSquare size={13} aria-hidden="true" /><span>{t('Tasks')}</span>
          </Link>}
          {!isMobile && <Popover align="end" className="fs-chat-information" testId="chat-information" trigger={<IconButton icon={Info} label={t('Conversation information')} size="sm" testId="chat-information-trigger" />}>
            <section className="fs-chat-information__content" aria-label={t('Conversation information')}>
          {/* CMP-01-layout (W2-A2): three arrangements of the same
              conversation+panel — pure presentation, see `layout` above. */}
          <div className="fs-studio__layout-switch" role="radiogroup" aria-label={t('Layout')} data-testid="studio-layout-switch">
            <span className="fs-studio__layout-thumb" data-layout={layout} aria-hidden="true" />
            <button type="button" role="radio" aria-checked={layout === 'conversation'} title={t('Main conversation (Ctrl+Alt+L)')} onClick={() => setLayout('conversation')} data-testid="studio-layout-conversation">
              <MessageSquare size={13} aria-hidden="true" />
              <span className="fs-sr-only">{t('Conversation')}</span>
            </button>
            <button type="button" role="radio" aria-checked={layout === 'document'} title={t('Main document (Ctrl+Alt+L)')} onClick={() => setLayout('document')} data-testid="studio-layout-document">
              <FileText size={13} aria-hidden="true" />
              <span className="fs-sr-only">{t('Document')}</span>
            </button>
            <button type="button" role="radio" aria-checked={layout === 'review'} title={t('Review (Ctrl+Alt+L)')} onClick={() => setLayout('review')} data-testid="studio-layout-review">
              <CheckSquare size={13} aria-hidden="true" />
              <span className="fs-sr-only">{t('Review')}</span>
            </button>
          </div>
            </section>
          </Popover>}
          {/* #235: messages other agents left for this chat (the transcript shows the delivered ones). */}
          <AgentInbox sessionId={sessionId} busy={busy} onNew={reloadAfterAgentMail} />
          <div className="fs-studio__head-actions">
            <span className="fs-studio__head-slot" ref={setHeadSlot} />
            <ChatToolsMenu projectId={project?.id} sessionId={sessionId} onResearch={() => { setKnobsState(current => ({ ...current, research: true })); textareaRef.current?.focus(); }} onWorkspace={tool => openChatWorkspace(tool, project?.id)} more={isMobile ? [
              ...(sessionId ? [{ label: t('Context wires'), icon: Waypoints, onSelect: () => setHeadSheet('wires') }] : []),
              ...(sessionId && !groupMode ? [{ label: t('Agent working this thread'), icon: Bot, onSelect: () => setHeadSheet('agent') }] : []),
              { label: t('Open an app beside the chat'), icon: AppWindow, onSelect: () => panelDispatch({ type: 'open', tab: 'app' }) },
              { label: t('Open a whiteboard beside the chat'), icon: PenTool, onSelect: () => void runCommand('pizarra', '') },
              { label: t('Open a spreadsheet beside the chat'), icon: Table2, onSelect: () => void runCommand('hoja', '') },
              ...(workspace || project ? [{ label: t('Source control'), icon: GitBranch, onSelect: () => panelDispatch({ type: 'open', tab: 'git' }) }] : []),
              { label: t('Machines'), icon: Cpu, onSelect: () => setHeadSheet('machines') },
              null,
            ] : []} />
            {!isMobile && <>
            {/* Lote 86 (CONTRATO_GIT_4.md, OBJ-4): "gestionarlo en vivo con
                el modelo" — a repo only exists to manage once there is a
                workspace or a project's linked folders to find one in. */}
            {(workspace || project) && (
              <span className="fs-studio__beside-tools"><IconButton
                icon={GitBranch}
                label={t('Source control')}
                size="sm"
                onClick={() => panelDispatch({ type: 'open', tab: 'git' })}
                testId="studio-open-source-control"
              /></span>
            )}
            {/* B4 (CONTRATO_EXCURSOS.md): a Popover, not a SidePanel tab —
                SidePanel.tsx is a fichero ajeno to this lote (see
                SideThreadsPanel.tsx's own header comment for why). Radix
                unmounts the Popover's content on close, so the panel fetches
                fresh every time this opens; no side thread yet on a chat
                that has not been sent means nothing to branch from.
                CONTRATO_CABLES2: the trigger's label moves from "Side
                threads" to "Context wires" — the panel now covers
                materials and condensed turns too, not only excursos. */}
            {sessionId && (
              <Popover
                testId="side-threads-popover"
                align="end"
                className="fs-st__popover"
                trigger={<IconButton icon={Waypoints} label={t('Context wires')} size="sm" testId="studio-open-side-threads" />}
              >
                <SideThreadsPanel sessionId={sessionId} onNotice={say} onRegenerateTurn={onRegenerateTurn} />
              </Popover>
            )}
            {sessionId && !groupMode && (
              <Popover
                testId="thread-agent-popover"
                align="end"
                className="fs-thread-agent__popover"
                trigger={threadAgent.usesRunner && threadAgent.state
                  ? <button type="button" className="fs-studio__chip" title={t('Agent working this thread')} data-testid="studio-open-thread-agent">
                      <Bot size={13} aria-hidden="true" /><span className="fs-thread-agent__chip">{threadAgent.state.agent_label}</span>
                    </button>
                  : <IconButton icon={Bot} label={t('Agent working this thread')} size="sm" testId="studio-open-thread-agent" />}
              >
                <ThreadAgentPanel sessionId={sessionId} state={threadAgent.state} workspace={workspace}
                  refresh={threadAgent.refresh} onChanged={reloadAfterAgentMail} onNotice={say} />
              </Popover>
            )}
            {/* With the panel open and little room, its own menu opens these. */}
            <span className="fs-studio__beside-tools">
            <IconButton
              icon={AppWindow}
              label={t('Open an app beside the chat')}
              size="sm"
              onClick={() => panelDispatch({ type: 'open', tab: 'app' })}
              testId="studio-open-app-dock"
            />
            <IconButton
              icon={PenTool}
              label={t('Open a whiteboard beside the chat')}
              size="sm"
              onClick={() => void runCommand('pizarra', '')}
              testId="studio-open-pizarra"
            />
            <IconButton
              icon={Table2}
              label={t('Open a spreadsheet beside the chat')}
              size="sm"
              onClick={() => void runCommand('hoja', '')}
              testId="studio-open-hoja"
            />
            </span>
            <IconButton
              icon={PanelRight}
              label={panel.open ? t('Close the side panel') : t('Side panel: browser, document, file')}
              size="sm"
              badge={!panel.open && proposals.list.length > 0}
              onClick={() => panelDispatch(panel.open ? { type: 'close' } : besideAction(panel, turns ?? [], workspace, proposals.list.length))}
            />
            </>}
          </div>
          {isMobile && <div className="fs-studio__views" role="tablist" aria-label={t('View')}>
            <button type="button" role="tab" aria-selected={drawerOpen} onClick={() => { panelDispatch({ type: 'close' }); if (chatTool) openChatWorkspace(null); setDrawerOpen(true); }} data-testid="studio-drawer">{t('Chats')}</button>
            <button type="button" role="tab" aria-selected={!drawerOpen && !panel.open && !chatTool} onClick={() => { setDrawerOpen(false); panelDispatch({ type: 'close' }); if (chatTool) openChatWorkspace(null); }} data-testid="studio-view-chat">{t('Conversation')}</button>
            {panel.open && !chatTool
              ? <span className="fs-studio__view-slot" ref={setViewSlot} />
              : <button type="button" role="tab" aria-selected={!drawerOpen && Boolean(chatTool)} data-dot={proposals.list.length > 0 || undefined} onClick={() => { setDrawerOpen(false); if (!panel.open) panelDispatch(besideAction(panel, turns ?? [], workspace, proposals.list.length)); }} data-testid="studio-view-side">{panel.tab === 'doc' ? t('Document') : t('Beside')}</button>}
          </div>}
        </header>}

        {headSheet && <Dialog open onOpenChange={open => { if (!open) setHeadSheet(null); }} testId="studio-head-sheet"
          title={headSheet === 'wires' ? t('Context wires') : headSheet === 'agent' ? t('Agent working this thread') : t('Machines')}>
          {headSheet === 'wires' && sessionId && <SideThreadsPanel sessionId={sessionId} onNotice={say} onRegenerateTurn={onRegenerateTurn} />}
          {headSheet === 'agent' && sessionId && <ThreadAgentPanel sessionId={sessionId} state={threadAgent.state} workspace={workspace} refresh={threadAgent.refresh} onChanged={reloadAfterAgentMail} onNotice={say} />}
          {headSheet === 'machines' && <div className="fs-studio__machines"><Vitals busy={busy} /><SparkVitals /></div>}
        </Dialog>}

        {!quickQuestion && sessionId && !loadError && !groupMode && !knobs.incognito && <ConversationObjective key={sessionId} sessionId={sessionId} projectId={project?.id} workspace={workspace} route={route} turns={turns || []}
          onContinue={(runId) => { if (!controllerRef.current) void rejoin(sessionId, {runId: runId || undefined}); refreshActivity(); }}
          onFile={(folder, path) => panelDispatch({type: 'file', workspace: folder, path})}
          onAgents={() => panelDispatch({type: 'open', tab: 'agents'})}
          onTasks={() => panelDispatch({type: 'open', tab: 'board'})} slot={headSlot} />}
        <div className="fs-studio__transcript-stage" data-message-nav={turns&&turns.length>1||undefined}>
        <div className="fs-studio__scroll" ref={scrollRef} onScroll={onScroll} data-testid="studio-transcript">
          {turns === null && !loadError && (
            <div className="fs-studio__loading">
              <Skeleton label={t('Loading the conversation')} count={4} height="64px" />
            </div>
          )}
          {loadError && <div className="fs-studio__unopened" data-testid="studio-unopened">
            {loadError === 'gone'
              ? <EmptyState icon={MessageSquare} title={t('This conversation no longer exists')} body={t('It was deleted, or the link is not from this Faustus.')}
                primaryAction={{ label: t('New conversation'), onClick: () => navigate('/studio') }} />
              : <EmptyState icon={MessageSquare} title={t('Could not open this conversation.')} body={t('What was said is kept.')}
                primaryAction={{ label: t('Retry'), onClick: () => setReopen((n) => n + 1) }} />}
          </div>}
          {groupConversation.error && <p className="fs-notice" data-tone="danger">{groupConversation.error}</p>}

          {isEmpty && quickQuestion && <p className="fs-quick__empty">{t('Ask a question or paste text or an image. Esc hides this window; your conversation stays in Studio.')}</p>}
          {isEmpty && !quickQuestion && !groupMode && !knobs.incognito && <StudioStart welcome={display.welcome} onDraft={text => {
            const current = textareaRef.current?.value ?? draft;
            setDraft([current.trimEnd(), text].filter(Boolean).join('\n\n'));
            textareaRef.current?.focus();
          }} />}

          {turns && turns.length > 0 && (
            <RichReply.Provider value={replyFromBlock}>
            <Transcript
              turns={shown ?? turns}
              openFolds={openFolds}
              onToggleFold={toggleFold}
              busy={busy}
              sessionId={sessionId}
              answerVersions={answerVersions}
              projectId={project?.id}
              boardKey={boardKey}
              {...talk}
            />
            </RichReply.Provider>
          )}
          {place && sessionId && <WhereYouWere key={sessionId} sessionId={sessionId} place={place} />}
        </div>

        {turns&&<MessageNavigator key={sessionId||'new'} turns={shown??turns} all={turns} onReveal={revealTurn} scrollRef={scrollRef} slot={headSlot} onJump={()=>{pinnedRef.current=false;}}/>}
        {/* OBJ-1 in the chat: the model of this turn does not fit next to what is loaded. */}
        <VramAdmissionDialog
          blocked={turns?.map((tn) => tn.vram).find((v) => v && v.ticket !== vramAnswered) ?? null}
          onDone={() => setVramAnswered(turns?.map((tn) => tn.vram).find(Boolean)?.ticket ?? null)}
          say={(text, tone) => say(text, tone === 'warn' ? 'warning' : 'info')}
        />
        {/* BENCH-03 (Lote 50 wiring): a tool card's "ver evidencia" button. */}
        <Dialog
          open={evidenceRef !== null}
          onOpenChange={(open) => { if (!open) setEvidenceRef(null); }}
          title={t('Evidence')}
          testId="evidence-dialog"
        >
          {evidenceRef && (
            <Suspense fallback={<Skeleton label={t('Loading evidence')} />}>
              <EvidenceInspector evidence={evidenceRef} workspace={workspace} />
            </Suspense>
          )}
        </Dialog>
        {/* B3 (CONTRATO_EXCURSOS.md): "Explorar aparte" — the confirmation
            step for both entry points Transcript.tsx offers (a quoted
            passage, or a whole turn with no passage). */}
        <ExploreDialog
          open={exploreAnchor !== null}
          onOpenChange={(open) => {
            if (!open) setExploreAnchor(null);
          }}
          sessionId={sessionId}
          anchor={exploreAnchor}
          onNotice={say}
          onCreated={(newSessionId, question) => {
            try {
              sessionStorage.setItem(`${EXCURSO_DRAFT_PREFIX}${newSessionId}`, question);
            } catch {
              /* private mode: the new thread opens with an empty composer instead */
            }
            setExploreAnchor(null);
            openSession(newSessionId);
            say(t('Side thread opened.'));
          }}
        />
        {/* F3 (CONTRATO_CABLES2): "Condense up to here" — one summary row
            replaces a chosen range of already-settled turns. */}
        <CondenseDialog
          open={condenseEnd !== null}
          onOpenChange={(open) => {
            if (!open) setCondenseEnd(null);
          }}
          sessionId={sessionId}
          toHistoryIndex={condenseEnd}
          defaultStart={condenseDefaultStart}
          modelLabel={route?.model}
          onNotice={say}
          onDone={() => {
            if (sessionId) turnsFromHistory(sessionId).then((result) => setTurns(result.turns)).catch(() => undefined);
          }}
        />
        </div>

        {notice && (
          <div className="fs-notice fs-studio__notice" data-tone={notice.tone} data-wide={notice.rich || notice.egg ? '' : undefined} role="status" data-testid="studio-notice">
            {notice.egg ? (
              <Egg data={notice.egg} />
            ) : notice.rich ? (
              <div className="fs-studio__report">
                <Rich text={notice.text} />
              </div>
            ) : (
              <pre className="fs-studio__notice-text">{notice.text}</pre>
            )}
            {notice.action && (
              <Button variant="ghost" size="sm" label={notice.action.label} onClick={notice.action.onClick} testId="studio-notice-undo" />
            )}
            {notice.secondaryAction && (
              <Button variant="ghost" size="sm" label={notice.secondaryAction.label} onClick={notice.secondaryAction.onClick} testId="studio-notice-deny" />
            )}
            <IconButton icon={X} label={t('Dismiss notice')} size="sm" onClick={() => setNotice(null)} />
          </div>
        )}

        {voiceSession && voiceSession === sessionId && <Suspense fallback={<div className="fs-studio__notice" role="status">{t('Opening voice mode…')}</div>}>
          <VoicePanel key={voiceSession} sessionId={sessionId} projectId={project?.id} sessionName={project?.name || title || t('Conversation')} busy={busy}
            turn={turns?.slice().reverse().find(turn => turn.role === 'assistant')}
            onSend={text => void send(text)} onStop={stop} onClose={() => setVoiceSession(null)}
            brain={!knobs.noMemory && !knobs.incognito} onBrain={on => setKnobs(k => ({ ...k, noMemory: !on }))} />
        </Suspense>}
        <CoordinationStatus sessionId={sessionId} projectId={project?.id} busy={busy} />
        {executionBlocked && !loadError && !(executionFailed && lineIsOff()) && <div className="fs-studio__notice" role="status" data-testid="execution-preferences-status">
          {executionFailed ? t('Could not load project execution preferences. Your draft is kept; retry before sending.') : t('Loading project execution preferences… Your draft is kept.')}
          {executionFailed && <Button size="sm" variant="ghost" label={t('Retry')} onClick={() => setExecutionReload(value => value + 1)} />}
        </div>}
        {!groupMode && !loadError && !lineIsOff() && <ModelAway endpointId={route?.endpointId ?? ''} model={route?.model ?? ''} held={!!route?.missing} onLoad={() => void openPrometheus()}
          onBack={() => { if (route?.missing) void listModels(undefined, true).then(setRoutes).catch(() => undefined); }} />}
        {groupConversation.ask && <div className="fs-room__ask">
          <AskCard ask={groupConversation.ask} busy={preparingMessage}
            onAnswer={(text, optionIds) => void groupConversation.resume(text, {question_id: groupConversation.ask?.questionId,
              question_revision: groupConversation.ask?.revision, option_ids: optionIds}).catch((error: Error) => say(error.message, 'danger'))}
            onApproval={(decision) => void groupConversation.resume('', {tool_approval_id: groupConversation.ask?.approvalId,
              tool_approval_decision: decision}).catch((error: Error) => say(error.message, 'danger'))} />
        </div>}
        {!groupMode && <Queued sessionId={sessionId} busy={busy} onNotice={say}
          onNow={(text) => void steerLive(text).then((ok) => { if (!ok) setDraft(draft.trim() ? `${text}\n\n${draft}` : text); })}
          onEdit={(text) => { setDraft(draft.trim() ? `${text}\n\n${draft}` : text); textareaRef.current?.focus(); }} />}
        <Composer
          projectId={project?.id}
          draft={draft}
          setDraft={setDraft}
          composition={composition}
          busy={busy}
          pending={pending}
          preparing={preparingMessage}
          sendBlocked={executionBlocked || (routesPending && !groupMode) || catchingUp}
          knobs={{ ...knobs, autonomyPreset: effectiveAutonomy }}
          onSetAutonomyPreset={value => pickExecution('autonomy_preset', value)}
          initialResponseTimeoutS={executionPicks.initial_response_timeout_s ?? executionDefaults.initial_response_timeout_s}
          initialResponseTimeoutPick={executionPicks.initial_response_timeout_s}
          onSetInitialResponseTimeout={value => pickExecution('initial_response_timeout_s', value)}
          setKnobs={setKnobs}
          workspace={workspace}
          onPickWorkspace={() => void pickWorkspace()}
          onClearWorkspace={() => setWorkspace('')}
          gen={gen}
          onClearGen={() => setGen({})}
          onSetGen={setGen}
          modelName={groupMode ? null : route?.model ?? null}
          endpointId={groupMode ? null : route?.endpointId ?? null}
          thinkMode={thinkMode}
          thinkChosen={thinkChosen}
          onSetThinkMode={pickThinkMode}
          reasoningLevels={groupMode ? [] : reasoningLevels}
          thinkingSupported={groupMode ? false : reasoningCaps.thinking_supported}
          thinkingToggle={groupMode ? false : reasoningCaps.thinking_toggle}
          thinkingOn={thinkingOn}
          onSetThinkingOn={reasoningCaps.thinking_toggle ? pickThinkingOn : undefined}
          thinkEffort={thinkEffort}
          effortPick={effortPick}
          onSetThinkEffort={pickThinkEffort}
          attachments={attachments}
          setAttachments={(update) => setAttachments(update)}
          sessionId={sessionId}
          participants={groupConversation.group?.participants.map((member) => ({handle: shortHandle(member, groupConversation.group!.participants), label: speakerName(member)}))}
          onSend={(text, composed) => void send(text, composed)}
          onStop={stop}
          onPauseGeneration={groupMode ? undefined : pauseGeneration}
          onCancelTask={groupMode ? undefined : cancelTask}
          onCancelWork={groupMode ? undefined : cancelWork}
          onSteer={groupMode ? (text, composed) => void send(text, composed) : steerLive}
          onQueueSend={groupMode ? (text, composed) => void send(text, composed) : queueSend}
          onVoice={() => {
            if (voiceSession) { setVoiceSession(null); return; }
            void ensureSession(t('Voice conversation')).then(sid => {
              if (sid && (visibleSession.current === sid || freshRef.current === sid)) setVoiceSession(sid);
            });
          }}
          voiceActive={Boolean(voiceSession)}
          onNotice={say}
          modelPicker={groupMode ? <StudioGroupControls snapshot={groupConversation.snapshot} routes={routes}
            navigation={groupContext?.navigation}
            spaceId={homeSpace} projectId={project?.id} newSignal={newGroupSignal} say={say}
            onChanged={() => setGroupReload((value) => value + 1)}
            onOpen={(state) => { if (groupContext) groupContext.onSelect(state.parentId); else navigate(`/studio?agora=${encodeURIComponent(state.parentId)}`); }} />
            : <ModelPicker routes={routes} current={route} onPick={(r) => { explicitPick.current = true; pendingSessionRoute.current = null; setRouteId(r.id); }} onRefresh={refreshModels} refreshing={refreshingModels} openSignal={modelSignal} />}
          behaviorModes={modeCatalog.modes}
          behaviorModeId={activeModeId}
          onPickBehaviorMode={pickBehaviorMode}
          chatModeChip={<ChatModeChip mode={activeChatMode} onPick={(next) => { void pickChatMode(next); }} />}
          activePresetChip={<PresetPicker current={preset} onPick={(p) => setPreset(p ? { id: p.id, name: p.name } : null)} onNotice={say} openSignal={presetSignal} hideWhenEmpty />}
          presetChip={<><button type="button" className="fs-studio__chip" aria-pressed={Boolean(preset)} title={preset ? `Preset: ${preset.name}` : t('Preset or persona (system prompt)')} onClick={() => setPresetSignal((n) => n + 1)} data-testid="studio-preset-menu"><Sparkles size={13} aria-hidden="true" /> <span>{preset ? preset.name : t('Preset')}</span></button>{!knobs.incognito&&<ChatTeam sessionId={sessionId} routes={routes} coordinator={route} busy={busy} ensureSession={()=>ensureSession(t('Conversation'))} onEnabled={setTeamEnabled}/>}</>}
          lastSent={lastSent}
          extraControls={<><LocalVideo/><StyleLab key={'style:'+sessionId} model={route?route.model+'@'+route.endpointName:''} onSaved={saved=>setPreset({id:saved.id,name:saved.name})}/>{project&&!knobs.incognito?<ProjectVisualReferences key={sessionId||project.id} projectId={project.id} onUse={async(file,referenceRole)=>{
            const sid=sessionId;
            const uploaded=await uploadFiles([file],sid);
            if(visibleSession.current!==sid)return;
            if(!uploaded.length)throw new Error(t('The gallery did not return an image.'));
            setAttachments(items=>[...items,...uploaded.map(item=>({...item,referenceRole}))]);
          }}/>:null}</>}
          textareaRef={textareaRef}
        />
      </section>

      {chatTool && <ChatToolWorkspace tool={chatTool} onClose={() => { openChatWorkspace(null); requestAnimationFrame(() => textareaRef.current?.focus()); }} onUse={text => { setDraft(current => [current.trimEnd(), text].filter(Boolean).join('\n\n')); openChatWorkspace(null); requestAnimationFrame(() => textareaRef.current?.focus()); }} />}
      {panel.open && !chatTool && (
        <Suspense fallback={<aside className="fs-panel" aria-busy="true" />}>
          <SidePanel state={panel} viewSlot={isMobile ? viewSlot : null} dispatch={panelDispatch} onNotice={say} turns={turns||[]} workspace={workspace} project={project} busy={busy} onRerun={rerunWorker} sessionId={sessionId} proposals={proposals.list} onProposalsChanged={proposals.reload} onDockMessage={(text, sendNow) => { if (sendNow) void send(text); else setDraft(current => [current.trimEnd(), text].filter(Boolean).join('\n\n')); }} onVisualSelection={async selection=>{
            const sid=sessionId;
            const file=await selectionImage(selection);
            if(visibleSession.current!==sid)return;
            const uploaded=await uploadFiles([file],sid);
            if(visibleSession.current!==sid)return;
            if(!uploaded.length)throw new Error(t('Could not prepare the capture.'));
            setAttachments(items=>[...items,...uploaded]);
            setDraft(text=>[text.trimEnd(),selectionPrompt(selection)].filter(Boolean).join('\n\n'));
            say(t('Capture and change request added to your draft.'));
          }}/>
        </Suspense>
      )}

      {/* CMP-01-layout (W2-A2): "review" adds this fourth column next to
          the panel (a fifth grid track only exists at the 1280px breakpoint
          — see studio.css; hidden below that, same as the panel becoming an
          overlay there). `docId` is read from `panel.doc`, never copied. */}
      {layout === 'review' && panel.open && !chatTool && (
        <div className="fs-review" data-testid="studio-review-pane">
          <Suspense fallback={<div aria-busy="true" />}>
            <ReviewPane docId={panel.doc && !panel.doc.streaming ? panel.doc.id : null} />
          </Suspense>
        </div>
      )}

      {wsOpen && (
        // QA-44 hueco 1: a real (if invisible) placeholder, not `null` — see
        // `pickWorkspace`'s doc comment for why the chunk is almost always
        // already warm by the time this renders at all, and why an EMPTY
        // fallback specifically (no DOM node at all, however briefly) is
        // what let the trigger keep focus with nothing to hand it off to.
        <Suspense fallback={<div aria-hidden="true" data-testid="workspace-dialog-loading" />}>
          <WorkspaceDialog open initial={workspace} onClose={() => setWsOpen(false)} onPick={setWorkspace} />
        </Suspense>
      )}

      {ghApproval && (
        <Dialog
          open
          onOpenChange={(o) => {
            if (!o) setGhApproval(null);
          }}
          title={t('Apply these labels on GitHub?')}
          description={t('This writes to the GitHub repository. Nothing is sent until you approve.')}
          testId="confirm-github-labels"
          footer={
            <>
              <Button variant="ghost" size="sm" label={t('Cancel')} onClick={() => setGhApproval(null)} />
              <Button
                variant="primary"
                size="sm"
                label={t('Approve and apply')}
                onClick={() => {
                  const pending = ghApproval;
                  setGhApproval(null);
                  report(t('Applying the labels…'));
                  void cmd
                    .githubApply(pending.id)
                    .then((res) => report(res.markdown || res.error || t('(no output)'), res.ok === false ? 'warning' : 'info'))
                    .catch((error) => say(`${t('Could not apply the labels')}: ${(error as Error).message}`, 'danger'));
                }}
              />
            </>
          }
        >
          <Rich text={ghApproval.markdown} />
        </Dialog>
      )}

      {confirmDelete && (
        <Dialog
          open
          onOpenChange={(o) => {
            if (!o) setConfirmDelete(null);
          }}
          title={t('Delete this message?')}
          description={t('It does not go anywhere you can get it back from: the conversation loses it for good.')}
          testId="confirm-delete-message"
          footer={
            <>
              <Button variant="ghost" size="sm" label={t('Cancel')} onClick={() => setConfirmDelete(null)} />
              <Button variant="danger-solid" size="sm" label={t('Delete')} onClick={() => void deleteNow(confirmDelete)} />
            </>
          }
        >
          <p className="fs-prose">{confirmDelete.text.slice(0, 240) || t('(no text)')}</p>
        </Dialog>
      )}
    </div>
  );
}
