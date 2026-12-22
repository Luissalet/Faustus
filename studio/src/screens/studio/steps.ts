import { locale, t, tn } from '../../i18n';
import type { Step } from './model';

/**
 * A tool call as a sentence: what it did, to what, and how much. The rail
 * draws the four parts in columns (verb, object, amount, time), so a turn of
 * twelve calls reads like a list of facts instead of twelve JSON strings.
 *
 * Pure except for `t`: everything comes from the call's own arguments and
 * its result. What cannot be known is left out, never guessed.
 */
export interface StepLine {
  /** «Read», already translated. */
  verb: string;
  /** What it was done to: a file name, a search, a title. */
  object: string;
  /** The useful figure of the result: words, matches, changed lines. */
  amount: string;
  /** The family app that did it, when it was one of them. */
  app?: string;
  /** The file or document this step can open beside the chat. */
  opens?: { kind: 'file' | 'doc'; ref: string };
}

/** Hue of each family app (`oklch(.74 .08 H)`), the one its own window uses. */
const APP_HUE: Record<string, number> = {
  argus: 164, atlas: 329, babel: 145, baird: 54, boltagon: 106, borges: 20, cassandra: 188, cicero: 2, coase: 82, daguerre: 299,
  dantzig: 11, darwin: 98, funes: 220, galton: 248, gulliver: 116, hermes: 182, hyde: 46, hypatia: 278, kafka: 125, laplace: 195,
  ledger: 319, links: 257, lumiere: 339, midas: 268, mopple: 208, nightingale: 238, nikias: 68, phidias: 226, phileas: 309,
  prometheus: 61, prospero: 350, pygmalion: 154, scheherazade: 288, scribe: 90, seurat: 30, silver: 173, talos: 233, tantalus: 135,
  vitruvius: 202, vulcan: 39, writer: 75, writers: 75, home: 110, people: 24, cook: 40, gamer: 262, magellan: 215, maxwell: 285, drucker: 88,
};

/** `writer`, `writers-hoard`, `Writer's Hoard` → the id the hues use. */
export function appKey(name: string): string {
  return name.toLowerCase().replace(/['’]/g, '').replace(/[\s_-]*hoard(-app)?$/, '').replace(/[^a-z0-9]+/g, '').replace(/^(\w+)shoard$/, '$1');
}

export function appTone(app?: string): string | undefined {
  if (!app) return undefined;
  const hue = APP_HUE[appKey(app)] ?? APP_HUE[appKey(app).replace(/s$/, '')];
  return hue === undefined ? undefined : `oklch(.74 .08 ${hue})`;
}

const VERBS: Record<string, string> = {
  bash: 'Run', powershell: 'Run', python: 'Run', run_code: 'Run', run_shell: 'Run',
  read_file: 'Read', view_tile: 'Look at', write_file: 'Write', create_file: 'Write', edit_file: 'Change', multi_edit: 'Change', apply_patch: 'Change',
  replace_across_files: 'Change', ls: 'List', glob: 'Find files', grep: 'Search', get_workspace: 'Look at',
  web_search: 'Search the web', web_fetch: 'Open', page_fields: 'Open', fetch_url: 'Open', page_window: 'Open', page_find: 'Search', reach_read: 'Open', reach_search: 'Search the web',
  create_document: 'Create', edit_document: 'Change', update_document: 'Change', suggest_document: 'Propose', manage_documents: 'Document',
  generate_image: 'Draw', edit_image: 'Retouch', delegate_agents: 'Hand out', agent_message: 'Tell', ask_user: 'Ask', update_plan: 'Plan', todowrite: 'Plan',
  plan_task: 'Plan', manage_memory: 'Remember', family_memory_search: 'Look up', search_chats: 'Search', search_project_chats: 'Search',
  lookup_tools: 'Look for tools', trigger_research: 'Research', inspect_deliverable: 'Check', inspect_media: 'Check', inspect_image: 'Look at',
  git_commit: 'Commit', git_diff: 'Compare', git_status: 'Look at', git_log: 'Look at', git_push: 'Push', git_branch: 'Branch', git_checkout: 'Switch to',
  manage_calendar: 'Calendar', manage_notes: 'Notes', manage_tasks: 'Schedule', send_email: 'Send', reply_to_email: 'Reply', read_email: 'Read', list_emails: 'Mail',
  hub_call_app: 'Use', hub_find_tool: 'Look for tools',
};

/** Verbs of an app's own tools, from the word their name carries. */
const WORDS: [RegExp, string][] = [
  [/(^|_)(get|read|view|open|show|describe|status|info)(_|$)/, 'Read'],
  [/(^|_)(list|index|catalog)(_|$)/, 'List'],
  [/(^|_)(search|find|query|lookup|match)(_|$)/, 'Search'],
  [/(^|_)(create|add|new|insert|import|upload|save|make)(_|$)/, 'Create'],
  [/(^|_)(update|edit|set|patch|rename|move|reorder|change|apply)(_|$)/, 'Change'],
  [/(^|_)(delete|remove|archive|clear)(_|$)/, 'Remove'],
  [/(^|_)(render|generate|draw|build|compose|synth|speak)(_|$)/, 'Generate'],
  [/(^|_)(export|download)(_|$)/, 'Export'],
  [/(^|_)(send|publish|post|notify)(_|$)/, 'Send'],
  [/(^|_)(run|start|launch|execute|call)(_|$)/, 'Run'],
  [/(^|_)(check|validate|verify|test|inspect|review)(_|$)/, 'Check'],
  [/proposal/, 'Propose'],
];

const SHELL = /^(bash|powershell|python|run_code|run_shell)$/;
const FILES = /^(read_file|write_file|create_file|edit_file|multi_edit|apply_patch|ls)$/;
/** An argument worth showing as the object of the sentence, in this order. */
const NAMED = ['title', 'name', 'query', 'q', 'pattern', 'path', 'paths', 'file', 'files', 'url', 'urls', 'question', 'prompt', 'text', 'uri', 'topic', 'subject', 'id'];

function args(command: string): Record<string, unknown> | null {
  const raw = command.trim();
  if (!raw.startsWith('{')) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed as Record<string, unknown> : null;
  } catch {
    // The rail keeps only the start of a long call: read the fields that did arrive whole.
    const out: Record<string, unknown> = {};
    for (const m of raw.matchAll(/"([\w-]+)":\s*\[?\s*"((?:[^"\\]|\\.)*)"/g)) {
      try { out[m[1]] ??= JSON.parse(`"${m[2]}"`); } catch { /* a cut escape */ }
    }
    return Object.keys(out).length ? out : null;
  }
}

const one = (value: unknown): string => Array.isArray(value) ? value.map(one).filter(Boolean).slice(0, 3).join(', ') : typeof value === 'string' ? value.replace(/\s+/g, ' ').trim() : typeof value === 'number' ? String(value) : '';

function named(input: Record<string, unknown> | null): string {
  if (!input) return '';
  for (const key of NAMED) {
    const value = one(input[key]);
    if (value) return value;
  }
  const other = Object.entries(input).find(([key, value]) => /_id$|title|name/.test(key) && one(value));
  return other ? one(other[1]) : '';
}

/** `C:\a\b\chapter.md` → `chapter.md`; a short relative path stays whole. */
function fileName(path: string): string {
  const clean = path.replace(/\\/g, '/').replace(/\/$/, '');
  return clean.length <= 38 && !/^(\/|[A-Za-z]:)/.test(clean) ? clean : clean.split('/').pop() || clean;
}

const number = (n: number) => new Intl.NumberFormat(locale(), { useGrouping: 'always' } as unknown as Intl.NumberFormatOptions).format(n);

function countWords(text: string): number {
  return (text.match(/[\p{L}\p{N}]+/gu) ?? []).length;
}

const lineCount = (text: string) => text.split('\n').filter((line) => line.trim() && !line.startsWith('[')).length;

/** What a test run says of itself, if it was one. */
function testResult(output: string): string {
  const failed = /(\d+) (?:failed|failing)/.exec(output);
  const passed = /(\d+) (?:passed|passing)/.exec(output);
  if (failed) return tn(Number(failed[1]), '{n} test fails', '{n} tests fail');
  if (passed) return tn(Number(passed[1]), '{n} test passes', '{n} tests pass');
  return '';
}

function amountOf(step: Step, input: Record<string, unknown> | null): string {
  const output = String(step.output || '');
  if (step.diff) {
    return [step.diff.added > 0 ? `+${step.diff.added}` : '', step.diff.removed > 0 ? `−${step.diff.removed}` : ''].filter(Boolean).join(' ')
      + ' ' + tn(step.diff.added + step.diff.removed, 'line', 'lines');
  }
  if (step.state === 'failed') {
    const code = /exit (\d+)/.exec(step.meta || '');
    return SHELL.test(step.tool) && code ? (testResult(output) || t('exit {n}', { n: code[1] })) : t('failed');
  }
  if (step.state === 'running' || step.state === 'waiting' || !output) return '';
  if (SHELL.test(step.tool)) return testResult(output);
  if (step.tool === 'read_file') {
    const path = one(input?.path) || step.command || '';
    if (/\.(md|txt|rst|docx?|pdf|html?)$/i.test(path.split('\n')[0].trim())) {
      const words = countWords(output);
      return tn(words, '{n} word', '{n} words', { n: number(words) });
    }
    const lines = output.split('\n').length;
    return tn(lines, '{n} line', '{n} lines', { n: number(lines) });
  }
  if (step.tool === 'grep') {
    const hits = (output.match(/^.+?:\d+:/gm) ?? []).length || (/no matches|sin resultados/i.test(output) ? 0 : lineCount(output));
    return tn(hits, '{n} match', '{n} matches', { n: number(hits) });
  }
  if (step.tool === 'glob' || step.tool === 'ls') {
    const found = lineCount(output);
    return tn(found, '{n} entry', '{n} entries', { n: number(found) });
  }
  if (/search/.test(step.tool)) {
    const found = new Set(output.match(/https?:\/\/[^\s)\]"'>]+/g) ?? []).size;
    if (found) return tn(found, '{n} result', '{n} results', { n: number(found) });
  }
  if (/fetch|page_window|reach_read/.test(step.tool)) {
    const words = countWords(output);
    return tn(words, '{n} word', '{n} words', { n: number(words) });
  }
  // An app's answer: a list says how many, a single thing says nothing more than its name.
  if (output.startsWith('{') || output.startsWith('[')) {
    try {
      const data: unknown = JSON.parse(output);
      const list = Array.isArray(data) ? data : Object.values(data as Record<string, unknown>).find(Array.isArray);
      if (Array.isArray(list)) return tn(list.length, '{n} item', '{n} items', { n: number(list.length) });
    } catch { /* cut or not JSON */ }
  }
  return '';
}

/** A verb in the person's language; a word that is something else elsewhere has its own `#step` row. */
function say(verb: string): string {
  const own = t(`${verb}#step`);
  return own.endsWith('#step') ? t(verb) : own;
}

/** Server id → the name a person gave it; filled by `rememberServers` (the ids are random). */
const servers = new Map<string, string>();

export function rememberServers(list: { id: string; name: string }[]): void {
  for (const server of list) if (server.id && server.name) servers.set(server.id, server.name);
}

export function describeStep(step: Step): StepLine {
  const command = String(step.command || '');
  let input = args(command);
  let tool = step.tool;
  let app: string | undefined;

  // An app's tool: `mcp__<server>__<tool>`, or the same through the Hub's relay.
  const mcp = /^mcp__(.+?)__(.+)$/.exec(tool);
  if (mcp) {
    app = servers.get(mcp[1]) ?? (/^[0-9a-f]{8}$/.test(mcp[1]) ? undefined : mcp[1]);
    tool = mcp[2];
  }
  if (/hub_call_app$/.test(tool) && input) {
    app = one(input.app) || app;
    tool = one(input.tool) || tool;
    const inner = input.arguments ?? input.args;
    input = inner && typeof inner === 'object' ? inner as Record<string, unknown> : input;
  }
  // A step a procedure repeats carries the text of the call whole, under `content`.
  if (input && Object.keys(input).length === 1 && typeof input.content === 'string') return describeStep({ ...step, tool, command: input.content });
  const known = VERBS[tool];
  const verb = say(known ?? WORDS.find(([word]) => word.test(tool))?.[1] ?? 'Use');

  let object = '';
  if (SHELL.test(tool)) object = (one(input?.command) || one(input?.code) || command.trim().split('\n')[0]).replace(/\s*2>&1.*$/, '');
  else if (FILES.test(tool)) object = fileName((one(input?.path) || step.diff?.file || /"path"\s*:\s*"([^"]+)"/.exec(command)?.[1] || command.split('\n')[0]).trim());
  else if (tool === 'grep' || tool === 'glob') {
    const pattern = one(input?.pattern) || command.split('\n')[0];
    const where = one(input?.path);
    object = where && where !== '.' ? t('{what} in {where}', { what: `«${pattern}»`, where: fileName(where) }) : `«${pattern}»`;
  } else if (tool === 'suggest_document') {
    const changes = Array.isArray(input?.suggestions) ? input.suggestions.length : (command.match(/<<<FIND>>>/g) ?? []).length;
    object = changes ? tn(changes, '{n} change', '{n} changes') : t('changes');
  } else if (tool === 'delegate_agents') {
    const tasks = Array.isArray(input?.tasks) ? input.tasks.length : 0;
    object = tasks ? tn(tasks, '{n} task#', '{n} tasks#') : named(input);
  } else if (tool === 'web_fetch' || tool === 'page_fields' || tool === 'fetch_url') object = (one(input?.url) || command.trim()).replace(/^https?:\/\/(www\.)?/, '').replace(/\/$/, '');
  else object = named(input) || (input ? '' : command.trim().split('\n')[0]);

  // A tool nobody wrote a verb for keeps its own name, so «Use» never stands alone.
  if (!known && !WORDS.some(([word]) => word.test(tool))) object = [tool.replace(/_/g, ' '), object].filter(Boolean).join(' ');
  else if (!object && !known) object = tool.replace(/_/g, ' ');
  if (app) object = [appName(app), object].filter(Boolean).join(', ');

  // A long call can arrive cut, and then it is not JSON: its path is still in the first words.
  const cut = /^\s*\{/.test(command) ? /"path"\s*:\s*"((?:[^"\\]|\\.)+)"/.exec(command)?.[1].replace(/\\(["\\/])/g, '$1') ?? '' : command.split('\n')[0];
  const patched = tool === 'apply_patch' ? /\*\*\* (?:Add|Update) File: (.+?)(?:\\n|\n|"|$)/.exec(command)?.[1] : undefined;
  const path = (patched || step.diff?.file || one(input?.path) || (FILES.test(tool) && !cut.startsWith('***') ? cut : '')).trim();
  return {
    verb, object: object.slice(0, 220), amount: amountOf(step, input), app,
    opens: step.docId ? { kind: 'doc', ref: step.docId } : path && (FILES.test(tool) || step.diff) && tool !== 'ls' ? { kind: 'file', ref: path } : undefined,
  };
}

/** The app's own name, without the family's surname: «Kafka», not «Kafka's Hoard». */
export function appName(name: string): string {
  const bare = name.replace(/['’]s? Hoard$/i, '').replace(/[-_ ]?hoard$/i, '').trim();
  return bare.charAt(0).toUpperCase() + bare.slice(1);
}

/** «0,4 s», «41 s», «3 min 5 s». */
export function stepTime(ms: number | undefined): string {
  if (ms === undefined || !Number.isFinite(ms) || ms < 0) return '';
  const s = ms / 1000;
  if (s < 10) return `${new Intl.NumberFormat(locale(), { maximumFractionDigits: 1, minimumFractionDigits: s < 0.05 ? 0 : 1 }).format(s)} s`;
  if (s < 60) return `${Math.round(s)} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min ${Math.round(s - m * 60)} s`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

/** The verbs and how many of each, for a run of steps folded into one line: «Leer 6, Buscar 3, Cambiar 2». */
export function foldedLine(steps: Step[]): string {
  const counts = new Map<string, number>();
  for (const step of steps) {
    const { verb } = describeStep(step);
    counts.set(verb, (counts.get(verb) ?? 0) + 1);
  }
  return [...counts].sort((a, b) => b[1] - a[1]).slice(0, 5).map(([verb, n]) => `${verb} ${n}`).join(', ');
}
