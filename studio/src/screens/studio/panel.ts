import type { BrowserFrame, ChatEvent, DocSuggestion, Todo } from '../../adapters/chat';
import { pingGitRefresh } from '../../adapters/git';
import { pingBoardRefresh } from '../../adapters/board';
import { t } from '../../i18n';

/**
 * The side panel next to the transcript: what the agent sees (browser and
 * desktop frames), the document it is writing, a file from the workspace,
 * (Lote 86) the workspace's git repository, live, (Lote 93) the
 * project's work board, and the todowrite list the agent is working through.
 * State and reducer only; SidePanel.tsx paints it.
 */

export type PanelTab = 'outputs' | 'files' | 'sources' | 'progress' | 'agents' | 'browser' | 'doc' | 'file' | 'git' | 'board' | 'app' | 'pizarra' | 'hoja' | 'anotar' | 'propuestas';
export interface SurfaceRef { id: string; title: string }
/** Tabs that open wide and can take the whole work area: the App tab, the whiteboard, the spreadsheet and Annotate. */
export const isWideTab = (tab: PanelTab): boolean => tab === 'app' || tab === 'pizarra' || tab === 'hoja' || tab === 'anotar';
/** What is read beside the talk: it opens with room for the page and the reasons in its margin. */
export const isPageTab = (tab: PanelTab): boolean => tab === 'doc' || tab === 'file' || tab === 'propuestas';
/** `draftId` is the identity of this edit (lib/composition.ts): a save clears the draft it sent, not another one with the same text. */
export interface PanelDraft {text:string; base:string; revision?:string; draftId:string}

export interface DocState {
  /** Set while the agent streams the document; the id arrives at the end. */
  streaming: boolean;
  id: string | null;
  title: string;
  language: string;
  content: string;
  version: number;
  suggestions: DocSuggestion[];
}

export interface PanelState {
  open: boolean;
  tab: PanelTab;
  frames: BrowserFrame[];
  active: number;
  /** A browser action happened in the turn streaming now. */
  live: boolean;
  doc: DocState | null;
  file: { workspace: string; path: string } | null;
  documents: DocState[];
  files: {workspace:string;path:string}[];
  drafts: Record<string,PanelDraft>;
  width: number;
  /** The width the person chose by dragging, per tab (the App tab starts wider than the others). */
  widths: Partial<Record<PanelTab, number>>;
  /** The App tab takes the whole work area; the chat shrinks to a composer strip. */
  maximized: boolean;
  /** The App tab is at its automatic width (about 60% of the work area): nobody has dragged it yet. */
  widthAuto: boolean;
  streamDoc: DocState | null;
  /** Lote 93: the issue open in the Board tab's detail view, or `null` for
   *  the list (ready + in_progress). Set by the Board tab's own row clicks,
   *  and by an issue-id chip elsewhere in the chat (Transcript.tsx) via the
   *  `board-issue` action below, so both land on the same tab+state. */
  boardIssue: string | null;
  /** The whiteboard and the spreadsheet open in their tabs. */
  pizarra: SurfaceRef | null;
  hoja: SurfaceRef | null;
  /** The agent's current todowrite list. Session-level, replaced on every
   *  `progress_update` so the Progress tab stays current instead of freezing
   *  the first snapshot at the top of the transcript. Not persisted — the
   *  server file (`GET /api/agent/progress/{id}`) is the restore source. */
  todos: Todo[];
  /** A live `progress_update` already wrote `todos` this mount; a late
   *  restore must not overwrite it with a stale GET. */
  todosLive: boolean;
  /** This turn already had a chance to open the Progress tab — same
   *  once-per-turn rule as `live` for browser frames. Reset on turn-start
   *  so the next task can surface the list again. */
  progressRevealed: boolean;
}

export const MAX_FRAMES = 8;
const AUTO_KEY = 'odysseus.browserView.auto'; // shared with the legacy panel

export function autoOpenEnabled(): boolean {
  try {
    const v = localStorage.getItem(AUTO_KEY);
    return v === null ? true : v !== '0';
  } catch {
    return true;
  }
}

export function setAutoOpen(on: boolean): void {
  try {
    localStorage.setItem(AUTO_KEY, on ? '1' : '0');
  } catch {
    /* private mode */
  }
}

export const initialPanel: PanelState = {
  open: false,
  tab: 'outputs',
  frames: [],
  active: -1,
  live: false,
  doc: null,
  file: null,
  documents: [], files: [], drafts: {}, width: 520, widths: {}, maximized: false, widthAuto: false, streamDoc: null,
  boardIssue: null,
  pizarra: null,
  hoja: null,
  todos: [],
  todosLive: false,
  progressRevealed: false,
};

export type PanelAction =
  | {type:'draft';key:string;draft:PanelDraft|null}
  | {type:'draft-saved';key:string;submitted:PanelDraft;base:string;revision?:string}
  | {type:'width';width:number}
  | {type:'maximize';on?:boolean}
  | {type:'surface';kind:'pizarra'|'hoja';id:string;title:string;focus?:boolean}
  | {type:'surface-title';kind:'pizarra'|'hoja';id:string;title:string}
  | {type:'surface-close';kind:'pizarra'|'hoja'}
  | {type:'forget';key:string}
  | {type:'doc-saved';doc:DocState}
  | {type:'doc-renamed';id:string;title:string}
  | { type: 'event'; event: ChatEvent; busy: boolean }
  | { type: 'open'; tab?: PanelTab }
  | { type: 'close' }
  | { type: 'tab'; tab: PanelTab }
  | { type: 'show'; index: number }
  | { type: 'turn-start' }
  | { type: 'turn-end' }
  | { type: 'file'; workspace: string; path: string }
  | { type: 'doc'; doc: DocState | null }
  | { type: 'suggestions'; docId?:string|null; suggestions: DocSuggestion[] }
  | { type: 'session-switch' }
  /** Restore the session's saved todowrite list. Ignored once a live
   *  `progress_update` has already written this mount's list. */
  | { type: 'progress'; todos: Todo[] }
  /** Lote 93: open the Board tab, optionally straight to one issue's
   *  detail (an issue-id chip elsewhere in the chat) — `id: null` opens
   *  the list. */
  | { type: 'board-issue'; id: string | null };

function urlFromCommand(command: string): string {
  const text = String(command || '').trim();
  if (!text.startsWith('{')) return '';
  try {
    const parsed = JSON.parse(text) as { url?: unknown };
    const url = typeof parsed?.url === 'string' ? parsed.url.trim() : '';
    if (!url || url.length > 2048) return '';
    return /^(https?:\/\/|about:)/i.test(url) ? url : '';
  } catch {
    return '';
  }
}

function frameFromToolOutput(ev: Extract<ChatEvent, { type: 'tool_output' }>): BrowserFrame {
  const desktop = /^desktop_/.test(ev.tool);
  const url = (ev.browserUrl || urlFromCommand(ev.command)).slice(0, 2048);
  const title = (ev.browserTitle || (desktop ? t('Desktop') : url) || t('Browser')).slice(0, 300);
  return {
    src: ev.screenshot as string,
    url,
    title,
    tool: ev.tool,
    source: desktop ? 'desktop' : 'browser',
    at: Date.now(),
  };
}

/** Each browser ACTION yields a tool_output screenshot and a `browser_view`
 *  frame of the same capture. Stacking both filled the 8-slot strip with
 *  twins and hid the URL on the first of each pair. */
function absorbFrame(state: PanelState, frame: BrowserFrame, busy: boolean): PanelState {
  const last = state.frames[state.frames.length - 1];
  const replace = Boolean(last && last.src === frame.src);
  const next = replace && last
    ? { ...last, ...frame, url: frame.url || last.url, title: frame.title || last.title }
    : frame;
  const frames = replace
    ? [...state.frames.slice(0, -1), next]
    : [...state.frames, frame].slice(-MAX_FRAMES);
  const first = !state.live;
  return {
    ...state,
    frames,
    active: frames.length - 1,
    live: busy,
    open: state.open || (first && autoOpenEnabled()),
    tab: first && autoOpenEnabled() && !state.open ? 'browser' : state.tab,
  };
}

/** Open the Progress tab the first time a turn produces a todo list, the
 *  same once-per-turn rule the browser tab uses for frames. */
function revealProgress(state: PanelState, todos: Todo[], busy: boolean): PanelState {
  const first = !state.progressRevealed && todos.length > 0;
  const steal = !state.open || state.tab === 'outputs';
  const openNow = first && busy && autoOpenEnabled() && steal;
  return {
    ...state,
    todos,
    todosLive: true,
    progressRevealed: state.progressRevealed || todos.length > 0,
    open: state.open || openNow,
    tab: openNow ? 'progress' : state.tab,
  };
}

function reducePanel(state: PanelState, action: PanelAction): PanelState {
  switch (action.type) {
    case 'open':
      return { ...state, open: true, tab: action.tab ?? state.tab };
    case 'close':
      return { ...state, open: false };
    case 'tab':
      return { ...state, tab: action.tab, open: true };
    case 'show':
      return action.index >= 0 && action.index < state.frames.length ? { ...state, active: action.index } : state;
    case 'turn-start':
      return { ...state, live: false, progressRevealed: false };
    case 'turn-end':
      return { ...state, live: false, doc: state.doc?.streaming ? { ...state.doc, streaming: false } : state.doc };
    case 'session-switch':
      return { ...initialPanel };
    case 'progress': {
      if (state.todosLive) return state;
      const working = action.todos.some((step) => step.status === 'in_progress');
      const steal = !state.open || state.tab === 'outputs';
      const openNow = working && autoOpenEnabled() && steal;
      return {
        ...state,
        todos: action.todos,
        open: state.open || openNow,
        tab: openNow ? 'progress' : state.tab,
      };
    }
    case 'board-issue':
      return { ...state, open: true, tab: 'board', boardIssue: action.id };
    case 'file':
      return { ...state, open: true, tab: 'file', file: { workspace: action.workspace, path: action.path } };
    case 'doc':
      return { ...state, open: action.doc ? true : state.open, tab: action.doc ? 'doc' : state.tab, doc: action.doc };
    case 'suggestions':
      return state.doc ? { ...state, doc: { ...state.doc, suggestions: action.suggestions } } : state;
    case 'event': {
      const ev = action.event;
      if (ev.type === 'frame' || (ev.type === 'tool_output' && ev.screenshot)) {
        return absorbFrame(state, ev.type === 'frame' ? ev.frame : frameFromToolOutput(ev), action.busy);
      }
      if (ev.type === 'doc_open') {
        return {
          ...state,
          open: true,
          tab: 'doc',
          doc: { streaming: true, id: null, title: ev.title || t('Document'), language: ev.language, content: '', version: 1, suggestions: [] },
        };
      }
      if (ev.type === 'doc_delta') {
        const doc = state.doc ?? { streaming: true, id: null, title: t('Document'), language: '', content: '', version: 1, suggestions: [] };
        return { ...state, doc: { ...doc, streaming: true, content: ev.content } };
      }
      if (ev.type === 'doc_update') {
        return {
          ...state,
          open: true,
          tab: 'doc',
          doc: {
            streaming: false,
            id: ev.doc.id,
            title: ev.doc.title || state.doc?.title || t('Document'),
            language: ev.doc.language || state.doc?.language || '',
            content: ev.doc.content,
            version: ev.doc.version,
            suggestions: state.doc?.id === ev.doc.id ? state.doc.suggestions : [],
          },
        };
      }
      if (ev.type === 'doc_suggestions') {
        if (!ev.suggestions.length) return state;
        const doc = state.doc && (!ev.docId || state.doc.id === ev.docId) ? state.doc : null;
        if (!doc) {
          // Suggestions for a document that is not open: open it by id, the
          // panel fetches it.
          return {
            ...state,
            open: true,
            tab: 'doc',
            doc: { streaming: false, id: ev.docId || null, title: '', language: '', content: '', version: 0, suggestions: ev.suggestions },
          };
        }
        const known = new Set(doc.suggestions.map((s) => s.id));
        return { ...state, open: true, tab: 'doc', doc: { ...doc, suggestions: [...doc.suggestions, ...ev.suggestions.filter((s) => !known.has(s.id))] } };
      }
      if (ev.type === 'progress') {
        return revealProgress(state, ev.todos, action.busy);
      }
      if (ev.type === 'tool_output' && ev.docId && ['create_document', 'update_document', 'edit_document'].includes(ev.tool)) {
        // The doc_update event normally follows; if it does not, the tool
        // result still names the document, and the panel fetches it.
        if (state.doc?.id === ev.docId) return state;
        return { ...state, open: true, tab: 'doc', doc: { streaming: false, id: ev.docId, title: '', language: '', content: '', version: 0, suggestions: [] } };
      }
      return state;
    }
    default: return state;
  }
}

const WIDTH_KEY = 'faustus.panel.width.';
/** The widest the panel may be: the App tab may take most of the window, the others stay at 900. */
export function maxPanelWidth(tab: PanelTab): number {
  const w = typeof window === 'undefined' ? 1280 : window.innerWidth;
  return isWideTab(tab) ? Math.max(900, Math.floor(w * 0.8)) : isPageTab(tab) ? Math.max(900, Math.floor(w * 0.7)) : 900;
}
export const clampPanelWidth = (tab: PanelTab, width: number): number => Math.max(320, Math.min(maxPanelWidth(tab), Math.round(width)));
function storedWidth(tab: PanelTab): number | null {
  try {
    const v = Number(localStorage.getItem(WIDTH_KEY + tab));
    return Number.isFinite(v) && v >= 320 ? v : null;
  } catch { return null; }
}
/** The App tab opens at about 60% of the window and a page at half of it; every other tab at 520. A width the person dragged wins. */
export function defaultPanelWidth(tab: PanelTab): number {
  const w = typeof window === 'undefined' ? 1280 : window.innerWidth;
  if (isPageTab(tab)) return clampPanelWidth(tab, w * 0.52);
  return isWideTab(tab) ? Math.round(w * 0.6) : 520;
}
export const fileKey=(file:{workspace:string;path:string})=>'file:'+JSON.stringify([file.workspace,file.path]);
export const docKey=(doc:DocState)=>'doc:'+(doc.id || 'streaming');
export function panelReducer(state:PanelState,action:PanelAction):PanelState {
  // Lote 86: "the panel refreshes as the turn ends" (a `git_policy` event, or
  // the turn's own end) — a UI-only DOM ping, not part of the state shape,
  // so `SourceControlPanel` (fixed props: no room for a dedicated signal
  // prop) can refetch status live wherever it happens to be mounted.
  if(action.type==='turn-end'||(action.type==='event'&&action.event.type==='git_policy')) pingGitRefresh();
  // Lote 93: any turn may have used board_* tools — same "ping on turn-end"
  // rule as git, one dedicated event so a mounted board panel and a
  // mounted git panel each refresh only their own concern.
  if(action.type==='turn-end') pingBoardRefresh();
  if(action.type==='suggestions' && action.docId !== undefined) {
    const update=(doc:DocState)=>doc.id===action.docId?{...doc,suggestions:action.suggestions}:doc;
    return {...state,documents:state.documents.map(update),doc:state.doc?update(state.doc):null};
  }
  if(action.type==='doc-renamed') {
    const rename=(doc:DocState)=>doc.id===action.id?{...doc,title:action.title}:doc;
    return {...state,documents:state.documents.map(rename),doc:state.doc?rename(state.doc):null};
  }
  if(action.type==='draft-saved') {
    const current=state.drafts[action.key];
    if(!current)return state;
    const drafts={...state.drafts};
    if(current.draftId===action.submitted.draftId)delete drafts[action.key];
    else if(current.base===action.submitted.base&&current.revision===action.submitted.revision)drafts[action.key]={...current,base:action.base,revision:action.revision};
    else return state;
    return {...state,drafts};
  }
  if(action.type==='doc-saved') return {...state,documents:[...state.documents.filter(d=>d.id!==action.doc.id),action.doc],doc:state.doc?.id===action.doc.id?action.doc:state.doc};
  if(action.type==='draft') {const drafts={...state.drafts};if(action.draft)drafts[action.key]=action.draft;else delete drafts[action.key];return {...state,drafts};}
  if(action.type==='width') {
    const width=clampPanelWidth(state.tab,action.width);
    try{localStorage.setItem(WIDTH_KEY+state.tab,String(width));}catch{/* private mode */}
    return {...state,width,widthAuto:false,widths:{...state.widths,[state.tab]:width}};
  }
  if(action.type==='maximize') return isWideTab(state.tab)?{...state,maximized:action.on??!state.maximized}:state;
  if(action.type==='surface') {
    const ref={id:action.id,title:action.title};
    const same=state[action.kind]?.id===action.id;
    const base={...state,[action.kind]:ref} as PanelState;
    // A board the agent opens does not steal the tab the person is working in; one the person opens does.
    if(action.focus===false&&state.open&&state.tab!==action.kind) return same&&state[action.kind]?.title===action.title?state:base;
    return panelReducer({...base,open:true,tab:state.tab},{type:'tab',tab:action.kind});
  }
  if(action.type==='surface-title') {
    const cur=state[action.kind];
    return cur&&cur.id===action.id&&cur.title!==action.title?{...state,[action.kind]:{id:cur.id,title:action.title}}:state;
  }
  if(action.type==='surface-close') return {...state,[action.kind]:null,tab:state.tab===action.kind?'outputs':state.tab,maximized:state.tab===action.kind?false:state.maximized};
  if(action.type==='session-switch') return {...initialPanel,widths:state.widths};
  if(action.type==='close'&&state.maximized) return {...state,open:false,maximized:false};
  if(action.type==='forget') {
    if(state.drafts[action.key]) return state;
    const documents=state.documents.filter(d=>docKey(d)!==action.key),files=state.files.filter(f=>fileKey(f)!==action.key);
    const closingDoc=Boolean(state.doc&&docKey(state.doc)===action.key),closingFile=Boolean(state.file&&fileKey(state.file)===action.key);
    return {...state,documents,files,doc:closingDoc?null:state.doc,file:closingFile?null:state.file,tab:(closingDoc&&state.tab==='doc')||(closingFile&&state.tab==='file')?'outputs':state.tab};
  }
  const streamingEvent=action.type==='event'&&action.event.type==='doc_delta';
  const next=reducePanel(streamingEvent?{...state,doc:state.streamDoc}:state,action);
  if(next===state)return state;
  if(action.type==='event'&&(action.event.type==='doc_open'||action.event.type==='doc_delta')) next.streamDoc=next.doc;
  if(action.type==='event'&&action.event.type==='doc_update') next.streamDoc=null;
  if(next.doc?.id) next.documents=[...next.documents.filter(d=>d.id!==next.doc?.id),next.doc];
  if(next.file) next.files=[...next.files.filter(f=>fileKey(f)!==fileKey(next.file!)),next.file];
  // Background output is recorded without navigating away from the person's
  // selected resource. Updates to that same document still show its latest base.
  if(action.type==='event'&&state.open&&state.tab!=='outputs') {
    next.tab=state.tab;
    if(state.doc?.id&&next.doc?.id!==state.doc.id) next.doc=state.doc;
  }
  if(next.tab!==state.tab) {
    // Each tab keeps the width the person gave it; the App tab starts wide.
    next.width=clampPanelWidth(next.tab,next.widths[next.tab]??storedWidth(next.tab)??defaultPanelWidth(next.tab));
    if(!isWideTab(next.tab)) next.maximized=false;
    next.widthAuto=(isWideTab(next.tab)||isPageTab(next.tab))&&next.widths[next.tab]===undefined&&storedWidth(next.tab)===null;
  }
  return next;
}
