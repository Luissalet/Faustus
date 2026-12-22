import { wordDiff } from './diff';

/**
 * A text laid out as pages of prose with changes marked where they fall:
 * what goes, struck through, and what comes, beside it. Pure and over the
 * SOURCE offsets, so a mark can always be traced back to the characters it
 * stands for; the document itself is never touched here.
 */

export interface TextChange {
  id: string;
  /** What it replaces, in source offsets. `start === end` is an insertion. */
  start: number;
  end: number;
  after: string;
}

export interface MarkStyle { bold?: boolean; italic?: boolean; code?: boolean; href?: string }

export interface Mark {
  kind: 'text' | 'del' | 'ins';
  text: string;
  style: MarkStyle;
  /** The change this belongs to. */
  id?: string;
}

export interface PaperBlock {
  /** `code` keeps its spacing; `table` is drawn whole by the caller when nothing in it changes. */
  kind: 'heading' | 'text' | 'item' | 'quote' | 'rule' | 'code' | 'table';
  level: number;
  /** A list's own mark: `•` or `3.`. */
  marker?: string;
  start: number;
  end: number;
  marks: Mark[];
  /** The changes that touch it. */
  ids: string[];
}

interface Run { start: number; end: number; style: MarkStyle }

const INLINE = /(\*\*|__)(?=\S)([\s\S]+?)(?<=\S)\1|(?<![\w*])([*_])(?=[^\s*_])([\s\S]*?[^\s*_])\3(?![\w*])|`([^`\n]+)`|!?\[([^\]\n]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)|\\([*_`[\]#>~-])/g;

/** What a stretch of the source shows, without the characters that only style it. */
export function inlineRuns(source: string, start: number, end: number, style: MarkStyle = {}): Run[] {
  const out: Run[] = [];
  const text = source.slice(start, end);
  let at = 0;
  const plain = (from: number, to: number) => { if (to > from) out.push({ start: start + from, end: start + to, style }); };
  for (const m of text.matchAll(INLINE)) {
    const i = m.index;
    if (i < at) continue;
    plain(at, i);
    at = i + m[0].length;
    if (m[1]) out.push(...inlineRuns(source, start + i + 2, start + at - 2, { ...style, bold: true }));
    else if (m[3]) out.push(...inlineRuns(source, start + i + 1, start + at - 1, { ...style, italic: true }));
    else if (m[5] !== undefined) out.push({ start: start + i + 1, end: start + at - 1, style: { ...style, code: true } });
    else if (m[7] !== undefined) {
      const label = i + m[0].indexOf('[') + 1;
      out.push(...inlineRuns(source, start + label, start + label + m[6].length, { ...style, href: m[7] }));
    } else out.push({ start: start + i + 1, end: start + at, style });
  }
  plain(at, text.length);
  return out;
}

const HEADING = /^(#{1,6})[ \t]+/;
const RULE = /^[ \t]*(?:-[ \t]*){3,}$|^[ \t]*(?:\*[ \t]*){3,}$|^[ \t]*(?:_[ \t]*){3,}$/;
const ITEM = /^([ \t]*)([-*+]|\d{1,3}[.)])[ \t]+/;
const QUOTE = /^[ \t]*>[ \t]?/;
const FENCE = /^[ \t]*(```|~~~)/;

type Bare = Omit<PaperBlock, 'marks' | 'ids'>;

function split(text: string): Bare[] {
  const blocks: Bare[] = [];
  let open: Bare | null = null;
  const close = () => { if (open) blocks.push(open); open = null; };
  let at = 0;
  let fence = '';
  for (const line of text.split('\n')) {
    const end = at + line.length;
    if (fence) {
      if (open) (open as Bare).end = end;
      if (line.trim().startsWith(fence)) { fence = ''; close(); }
    } else if (FENCE.test(line)) {
      close();
      fence = FENCE.exec(line)?.[1] ?? '```';
      open = { kind: 'code', level: 0, start: at, end };
    } else if (!line.trim()) close();
    else if (HEADING.test(line)) {
      close();
      const m = HEADING.exec(line) as RegExpExecArray;
      blocks.push({ kind: 'heading', level: m[1].length, start: at + m[0].length, end: at + line.replace(/[ \t]+#+[ \t]*$/, '').length });
    } else if (RULE.test(line)) { close(); blocks.push({ kind: 'rule', level: 0, start: at, end }); }
    else if (ITEM.test(line)) {
      close();
      const m = ITEM.exec(line) as RegExpExecArray;
      open = { kind: 'item', level: Math.floor(m[1].replace(/\t/g, '    ').length / 2), marker: /\d/.test(m[2]) ? m[2] : '•', start: at + m[0].length, end };
    } else if (QUOTE.test(line)) {
      // Each quoted line on its own: a mark inside them never has to skip the `>`.
      close();
      blocks.push({ kind: 'quote', level: 0, start: at + (QUOTE.exec(line)?.[0].length ?? 0), end });
    } else if (/^[ \t]*\|/.test(line)) {
      if (open && (open as Bare).kind === 'table') (open as Bare).end = end;
      else { close(); open = { kind: 'table', level: 0, start: at, end }; }
    } else if (open && (open as Bare).kind !== 'table') (open as Bare).end = end;
    else { close(); open = { kind: 'text', level: 0, start: at, end }; }
    at = end + 1;
  }
  close();
  return blocks;
}

function marksOf(source: string, block: Bare, changes: TextChange[], closing: Map<string, Bare>): Mark[] {
  const raw = block.kind === 'code' || block.kind === 'table';
  const runs = raw ? [{ start: block.start, end: block.end, style: {} }] : inlineRuns(source, block.start, block.end);
  const marks: Mark[] = [];
  const pending = changes.filter((c) => closing.get(c.id) === block && c.after).sort((a, b) => a.end - b.end);
  const put = (upTo: number) => {
    while (pending.length && pending[0].end <= upTo) {
      const c = pending.shift() as TextChange;
      if (raw) marks.push({ kind: 'ins', text: c.after, style: {}, id: c.id });
      else for (const run of inlineRuns(c.after, 0, c.after.length)) marks.push({ kind: 'ins', text: c.after.slice(run.start, run.end), style: run.style, id: c.id });
    }
  };
  for (const run of runs) {
    let from = run.start;
    const cuts = changes.flatMap((c) => [c.start, c.end]).filter((n) => n > run.start && n < run.end);
    for (const to of [...new Set([...cuts, run.end])].sort((a, b) => a - b)) {
      put(from);
      const over = changes.find((c) => c.start <= from && c.end >= to && c.end > c.start);
      marks.push({ kind: over ? 'del' : 'text', text: source.slice(from, to), style: run.style, ...(over ? { id: over.id } : {}) });
      from = to;
    }
  }
  put(Number.MAX_SAFE_INTEGER);
  return marks;
}

/** The text as blocks, each with its marks. Changes must not overlap one another. */
export function paperBlocks(source: string, changes: TextChange[] = [], code = false): PaperBlock[] {
  const blocks = code ? [{ kind: 'code' as const, level: 0, start: 0, end: source.length }] : split(source);
  if (!blocks.length) blocks.push({ kind: 'text', level: 0, start: 0, end: source.length });
  // Where each change says what comes instead: the last block it touches, or the one it falls behind.
  const closing = new Map<string, Bare>();
  for (const c of changes) {
    const touched = blocks.filter((b) => c.start < b.end && c.end > b.start);
    const holder = touched[touched.length - 1] ?? blocks.find((b) => c.start >= b.start && c.start <= b.end) ?? [...blocks].reverse().find((b) => b.end <= c.start) ?? blocks[0];
    closing.set(c.id, holder);
  }
  return blocks.map((block) => {
    const here = changes.filter((c) => (c.start < block.end && c.end > block.start) || closing.get(c.id) === block);
    return { ...block, marks: marksOf(source, block, here, closing), ids: here.map((c) => c.id) };
  });
}

/** Word edges, so a mark never cuts a word in two. */
const inWord = (text: string, i: number) => i > 0 && i < text.length && /[\p{L}\p{N}]/u.test(text[i - 1]) && /[\p{L}\p{N}]/u.test(text[i]);

/**
 * A replacement reduced to what really changes: an agent that rewrites a
 * paragraph to touch four words shows four words. When little is left in
 * common it stays whole, because a confetti of marks reads worse than two
 * sentences.
 */
export function refineChange(source: string, change: TextChange): TextChange[] {
  const before = source.slice(change.start, change.end);
  const after = change.after;
  if (!before || !after || before === after) return [change];
  let head = 0;
  while (head < before.length && head < after.length && before[head] === after[head]) head += 1;
  while (head > 0 && (inWord(before, head) || inWord(after, head))) head -= 1;
  let tail = 0;
  while (tail < before.length - head && tail < after.length - head && before[before.length - 1 - tail] === after[after.length - 1 - tail]) tail += 1;
  while (tail > 0 && (inWord(before, before.length - tail) || inWord(after, after.length - tail))) tail -= 1;
  const middle: TextChange = { id: change.id, start: change.start + head, end: change.end - tail, after: after.slice(head, after.length - tail) };
  const gone = source.slice(middle.start, middle.end);
  if (gone.length < 40 || middle.after.length < 40 || gone.length + middle.after.length > 12_000) return [middle];

  const parts: TextChange[] = [];
  let at = middle.start;
  let same = 0;
  let open: TextChange | null = null;
  for (const piece of wordDiff(gone, middle.after)) {
    if (piece.type === 'equal') {
      const words = (piece.text.match(/[\p{L}\p{N}]+/gu) ?? []).length;
      // One or two words alike between two edits are chance, not something kept.
      if (open && words < 3 && at + piece.text.length < middle.end) {
        open.end = at + piece.text.length;
        open.after += piece.text;
      } else {
        if (open) parts.push(open);
        open = null;
        same += piece.text.length;
      }
      at += piece.text.length;
    } else {
      open ??= { id: change.id, start: at, end: at, after: '' };
      if (piece.type === 'delete') { at += piece.text.length; open.end = at; }
      else open.after += piece.text;
    }
  }
  if (open) parts.push(open);
  return same * 2 >= Math.max(gone.length, middle.after.length) && parts.length <= 8 ? parts : [middle];
}

/** A change in source code, line by line: what is alike at its two ends stays out, whole lines only. */
export function refineLines(source: string, change: TextChange): TextChange[] {
  const before = source.slice(change.start, change.end).split('\n');
  const after = change.after.split('\n');
  let head = 0;
  while (head < before.length - 1 && head < after.length - 1 && before[head] === after[head]) head += 1;
  let tail = 0;
  while (tail < before.length - head - 1 && tail < after.length - head - 1 && before[before.length - 1 - tail] === after[after.length - 1 - tail]) tail += 1;
  const size = (lines: string[]) => lines.reduce((n, line) => n + line.length + 1, 0);
  return [{
    id: change.id, start: change.start + size(before.slice(0, head)), end: change.end - size(before.slice(before.length - tail)),
    after: after.slice(head, after.length - tail).join('\n'),
  }];
}

/** Changes in reading order without the ones that step on another: those cannot be shown in place. */
export function layable(changes: TextChange[]): { laid: TextChange[]; loose: string[] } {
  const laid: TextChange[] = [];
  const loose: string[] = [];
  let edge = -1;
  for (const c of [...changes].sort((a, b) => a.start - b.start || a.end - b.end)) {
    if (c.start < edge) loose.push(c.id);
    else { laid.push(c); edge = Math.max(edge, c.end); }
  }
  return { laid, loose };
}
