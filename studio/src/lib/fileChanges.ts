import { lineDiff } from './diff';

/** One stretch a turn changed: where it is in the text it found, and where in the one it left. */
export interface FileChange {
  id: string;
  /** Offsets in the text as it was. */
  start: number;
  end: number;
  was: string;
  /** What stands there now, and from where in the text as it is. */
  now: string;
  at: number;
}

/** Stable over re-reads, so a decision taken on a change is still known after a reload. */
function stamp(was: string, now: string): string {
  let h = 5381;
  for (const text of [was, '\u0000', now]) for (let i = 0; i < text.length; i++) h = ((h * 33) ^ text.charCodeAt(i)) >>> 0;
  return h.toString(36);
}

/**
 * The changes between two versions of a file, whole lines each. Lines the
 * turn left alone between two edits, when there are only one or two, belong
 * to the same change: nobody wants to decide on half a sentence.
 */
export function fileChanges(before: string, after: string): FileChange[] | null {
  if (before === after) return [];
  const entries = lineDiff(before, after);
  if (!entries) return null;
  const out: FileChange[] = [];
  const seen = new Map<string, number>();
  let a = 0;
  let b = 0;
  let open: { start: number; at: number; was: string; now: string; quiet: string; idle: number } | null = null;
  const close = () => {
    if (!open) return;
    const base = stamp(open.was, open.now);
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    out.push({ id: n ? `${base}-${n}` : base, start: open.start, end: open.start + open.was.length, was: open.was, now: open.now, at: open.at });
    open = null;
  };
  entries.forEach((entry, i) => {
    // The last line has no break of its own; every other one keeps it, so the pieces add up to the text.
    const line = entry.line;
    const oldEnd = a + line.length;
    const newEnd = b + line.length;
    const withOld = before[oldEnd] === '\n' ? `${line}\n` : line;
    const withNew = after[newEnd] === '\n' ? `${line}\n` : line;
    // The same words with a line break more or less at the end of the file: not the same line.
    if (entry.type === 'equal' && withOld === withNew) {
      if (open) {
        open.quiet += withOld;
        open.idle += 1;
        const next = entries.slice(i + 1, i + 3).some((e) => e.type !== 'equal');
        if (open.idle > 2 || !next || !line.trim() && open.idle > 1) close();
      }
      a += withOld.length;
      b += withNew.length;
      return;
    }
    open ??= { start: a, at: b, was: '', now: '', quiet: '', idle: 0 };
    if (open.quiet) { open.was += open.quiet; open.now += open.quiet; open.quiet = ''; }
    open.idle = 0;
    if (entry.type !== 'insert') { open.was += withOld; a += withOld.length; }
    if (entry.type !== 'delete') { open.now += withNew; b += withNew.length; }
  });
  close();
  return out;
}

/** Rows and columns of a CSV or TSV, quotes included. */
export function parseRows(text: string, limit = 2000): { rows: string[][]; more: number } {
  const first = text.slice(0, text.indexOf('\n') < 0 ? text.length : text.indexOf('\n'));
  const count = (c: string) => first.split(c).length;
  const comma = count('\t') > count(',') && count('\t') > count(';') ? '\t' : count(';') > count(',') ? ';' : ',';
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = '';
  let quoted = false;
  let extra = 0;
  const endRow = () => {
    row.push(cell);
    cell = '';
    if (rows.length < limit) { if (row.length > 1 || row[0] !== '') rows.push(row); } else extra += 1;
    row = [];
  };
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) {
      if (c === '"') { if (text[i + 1] === '"') { cell += '"'; i += 1; } else quoted = false; } else cell += c;
    } else if (c === '"' && cell === '') quoted = true;
    else if (c === comma) { row.push(cell); cell = ''; }
    else if (c === '\n') endRow();
    else if (c !== '\r') cell += c;
  }
  if (cell !== '' || row.length) endRow();
  return { rows, more: extra };
}
