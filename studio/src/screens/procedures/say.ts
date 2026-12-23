import { t } from '../../i18n';
import type { Check, Condition, Phrase, Step } from '../../adapters/procedures';

/**
 * A step in words. The document stays the source (it is what the editor shows); these sentences only read it aloud:
 * a value is a piece of text, an input or something an earlier step answered.
 */
export type Piece = string | { input: string } | { from: string; text: string };

/** A name from a tool, as words. */
export const words = (name: string): string => name.replace(/_/g, ' ');

const last = (pointer: unknown): string => {
  const one = Array.isArray(pointer) ? pointer[0] : pointer;
  const parts = String(one ?? '').split('/').filter((p) => p && !/^\d+$/.test(p));
  return words(parts[parts.length - 1]?.replace(/~1/g, '/').replace(/~0/g, '~') ?? '');
};
const place = (pointer: unknown): string => {
  const one = String((Array.isArray(pointer) ? pointer[0] : pointer) ?? '');
  const first = /\/0(\/|$)/.test(one) ? ` (${t('the first one')})` : '';
  return (last(one) || t('the whole answer')) + first;
};
const obj = (v: unknown): Record<string, unknown> | null => (v && typeof v === 'object' && !Array.isArray(v) ? (v as Record<string, unknown>) : null);

function day(offset: number): string {
  if (offset === 0) return t('today');
  if (offset === 1) return t('tomorrow');
  if (offset === -1) return t('yesterday');
  return offset > 0 ? t('in {n} days', { n: offset }) : t('{n} days ago', { n: -offset });
}

const flat = (pieces: Piece[]): string => pieces.map((p) => (typeof p === 'string' ? p : 'input' in p ? p.input : `${p.text} (${words(p.from)})`)).join('');

export function value(v: unknown): Piece[] {
  if (typeof v === 'string') return v.includes('{{') ? template(v) : [v];
  if (Array.isArray(v)) return v.flatMap((x, i) => (i ? [', ', ...value(x)] : value(x)));
  const o = obj(v);
  if (!o) return [v === null ? '—' : String(v)];
  if ('$input' in o) return [{ input: String(o.$input) }];
  if ('$date' in o) return [day(Number(o.$date) || 0)];
  if ('$text' in o) return (o.$text as unknown[]).flatMap(value);
  const parts = (o.$sum ?? o.$minus) as unknown[] | undefined;
  if (parts) return parts.flatMap((x, i) => (i ? [o.$sum ? ' + ' : ' − ', ...value(x)] : value(x)));
  if ('$days' in o) return [o.since ? t('days since') : t('days until'), ' ', ...value(o.$days)];
  if ('of' in o) {
    const field = o.of === 'count' ? last(o.in) : last(o.at);
    const what = o.of === 'count' ? t('how many {field}', { field }) : o.of === 'sum' ? t('the sum of {field}', { field }) : t('the average of {field}', { field });
    return [{ from: String(o.$result), text: what }];
  }
  if ('$result' in o) {
    const from = String(o.$result);
    if ('after' in o) return [{ from, text: t('what follows “{text}”', { text: String(o.after) }) }];
    if (!('in' in o)) return [{ from, text: place(o.at) }];
    const rules = (Array.isArray(o.where) ? o.where : o.where ? [o.where] : []).map((w) => {
      const c = obj(w) ?? {};
      return `${last(c.field)} ${c.op === 'contains' ? t('contains') : '='} ${flat(value(c.value))}`;
    });
    const pick = obj(o.pick);
    if (pick) rules.push(pick.order === 'max' ? t('the highest {field}', { field: last(pick.by) }) : t('the lowest {field}', { field: last(pick.by) }));
    return [{ from, text: t('{field} of the item with {rule}', { field: last(o.at) || last(o.in), rule: rules.join(', ') }) }];
  }
  return Object.entries(o).flatMap(([k, x], i) => [`${i ? ', ' : ''}${k}: `, ...value(x)]);
}

function template(text: string): Piece[] {
  const out: Piece[] = [];
  let at = 0;
  for (const m of text.matchAll(/\{\{\s*([^{}]+?)\s*\}\}/g)) {
    if (m.index > at) out.push(text.slice(at, m.index));
    const body = m[1].split('|')[0].trim();
    const result = /^([\w.-]+):(\/.*|)$/.exec(body);
    if (result) out.push({ from: result[1], text: place(result[2].split(' or ')[0]) });
    else if (/^today([+-]\d+)?$/.test(body)) out.push(day(Number(body.slice(5)) || 0));
    else out.push({ input: body });
    at = m.index + m[0].length;
  }
  if (at < text.length) out.push(text.slice(at));
  return out;
}

export const toolName = (tool: string): string => tool.split('__').pop()!.split('/').pop()!.replace(/_/g, ' ');

export const appName = (step: { tool: string; app?: string; app_name?: string }): string => step.app_name || step.app || (step.tool.startsWith('mcp__') ? step.tool.split('__')[1] : '');

/** The arguments worth reading: page rules are shown apart. */
export function args(step: Step): [string, Piece[]][] {
  return Object.entries(step.args).filter(([k]) => !(step.tool === 'page_fields' && k === 'fields')).map(([k, v]) => [words(k), value(v)]);
}

const TYPES: Record<string, () => string> = {
  number: () => t('a number'), text: () => t('text'), list: () => t('a list'), object: () => t('an object'), boolean: () => t('yes or no'),
};

/** What a step or an answer depends on. */
export const condition = (c: Condition): string => check({ key: '', field: '', op: c.op, expected: c.expected }, flat(value(c.value)));

export function check(c: Check, field = last(c.field) || t('the answer')): string {
  const wanted = flat(value(c.expected));
  switch (c.op) {
    case 'type': return t('{field} is {type}', { field, type: TYPES[String(c.expected)]?.() ?? wanted });
    case 'between': {
      const [lo, hi] = Array.isArray(c.expected) ? c.expected : [];
      return t('{field} is between {lo} and {hi}', { field, lo: String(lo), hi: String(hi) });
    }
    case 'min_items': return t('{field} has at least {n}', { field, n: wanted });
    case 'exists': return t('{field} is not empty', { field });
    case 'contains': return t('{field} contains {value}', { field, value: wanted });
    case 'matches': return t('{field} matches {value}', { field, value: wanted });
    case 'ne': return t('{field} is not {value}', { field, value: wanted });
    case 'gte': return t('{field} is at least {value}', { field, value: wanted });
    case 'lte': return t('{field} is at most {value}', { field, value: wanted });
    default: return t('{field} is {value}', { field, value: wanted });
  }
}

export interface RuleText { name: string; rules: string[] }

/** How a page's fields are found. */
export function pageRules(step: Step): RuleText[] {
  const fields = obj(step.args.fields) ?? {};
  return Object.entries(fields).map(([name, spec]) => {
    const o = obj(spec) ?? {};
    const rules = Array.isArray(spec) ? spec : Array.isArray(o.rules) ? o.rules : [spec];
    return {
      name,
      rules: rules.map((r) => {
        const x = obj(r) ?? {};
        if ('jsonld' in x) return t('{type} data of the page, {field}', { type: String(x.jsonld), field: last(x.at) });
        if ('meta' in x) return t('meta tag {name}', { name: String(x.meta) });
        if ('css' in x) return String(x.css) + (x.attr ? ` [${String(x.attr)}]` : '') + (x.nth ? ` (${String(x.nth)})` : '');
        if ('near' in x) return t('next to “{text}”', { text: String(x.near) });
        if ('each' in x) return t('one per {selector}', { selector: String(x.each) });
        return String(x.json ?? '');
      }),
    };
  });
}

/** A sentence of the server in the reader's language. Steps, fields and tools are read as words. */
export function phrase(p: string | Phrase): string {
  if (typeof p === 'string') return t(p);
  const plain = new Set(['request', 'phrase', 'value']);
  return t(p[0], Object.fromEntries(Object.entries(p[1]).map(([k, v]) => [k, k === 'why' ? t(String(v)) : plain.has(k) ? String(v) : words(String(v).replace(/^\//, ''))])));
}

/** What a check found instead. */
export const found = (v: unknown): string => {
  const text = v === null || v === undefined ? t('nothing') : typeof v === 'string' ? v : JSON.stringify(v);
  return text.length > 120 ? `${text.slice(0, 120)}…` : text;
};
