import { ChevronDown, ChevronUp } from 'lucide-react';
import { Fragment, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Button, IconButton } from '../../components';
import { t } from '../../i18n';
import { layable, paperBlocks, refineChange, refineLines, type Mark, type PaperBlock, type TextChange } from '../../lib/paper';
import { Rich } from '../rich';
import './beside.css';

/** A change as the person sees it: where it falls, what comes, and why. */
export interface PaperChange extends TextChange {
  reason?: string;
  /** It cannot be placed any more; the text says what happened. */
  note?: string;
}

export interface PaperProps {
  text: string;
  changes: PaperChange[];
  current: string | null;
  onCurrent: (id: string) => void;
  onKeep: (id: string) => void;
  onDiscard: (id: string) => void;
  busy?: boolean;
  /** Source code keeps its spacing and its own type. */
  code?: boolean;
  /** Changes that have no place in the text any more, told apart below it. */
  loose?: PaperChange[];
}

/** Under this width the reasons go to a strip at the bottom instead of the margin. */
const MARGIN_FROM = 620;

function markup(mark: Mark): ReactNode {
  let out: ReactNode = mark.text;
  const { bold, italic, code, href } = mark.style;
  if (code) out = <code>{out}</code>;
  if (italic) out = <em>{out}</em>;
  if (bold) out = <strong>{out}</strong>;
  if (href && mark.kind === 'text') out = <a href={/^(https?:|\/)/i.test(href) ? href : undefined} target="_blank" rel="noreferrer">{out}</a>;
  return out;
}

/** The marks of one block, each change in one piece that can be pressed. */
function Marks({ marks, current, onCurrent }: { marks: Mark[]; current: string | null; onCurrent: (id: string) => void }) {
  const groups: { id?: string; marks: Mark[] }[] = [];
  for (const mark of marks) {
    const last = groups[groups.length - 1];
    if (last && last.id === mark.id && mark.id) last.marks.push(mark);
    else groups.push({ id: mark.id, marks: [mark] });
  }
  return groups.map((group, i) => {
    const inside = group.marks.map((mark, k) => mark.kind === 'text'
      ? <Fragment key={k}>{markup(mark)}</Fragment>
      : mark.kind === 'del' ? <del key={k}>{markup(mark)}</del> : <ins key={k}>{markup(mark)}</ins>);
    if (!group.id) return <Fragment key={i}>{inside}</Fragment>;
    const id = group.id;
    return (
      <span key={i} className="fs-paper__change" data-change={id} data-active={current === id || undefined}
        role="button" tabIndex={-1} aria-pressed={current === id} onMouseDown={() => onCurrent(id)}>
        {inside}
      </span>
    );
  });
}

const Block = memo(function Block({ block, source, current, onCurrent }: { block: PaperBlock; source: string; current: string | null; onCurrent: (id: string) => void }) {
  if (block.kind === 'rule') return <hr />;
  // A table, or a fenced block, that nothing touches is drawn as what it is.
  if ((block.kind === 'table' || block.kind === 'code') && block.ids.length === 0 && block.end - block.start < 40_000) {
    return <div className="fs-paper__whole"><Rich text={source.slice(block.start, block.end)} /></div>;
  }
  const body = <Marks marks={block.marks} current={current} onCurrent={onCurrent} />;
  if (block.kind === 'heading') return block.level === 1 ? <h1>{body}</h1> : block.level === 2 ? <h2>{body}</h2> : <h3>{body}</h3>;
  if (block.kind === 'item') return <p className="fs-paper__item" style={{ ['--level' as string]: block.level }}><i aria-hidden="true">{block.marker}</i><span>{body}</span></p>;
  if (block.kind === 'quote') return <blockquote>{body}</blockquote>;
  if (block.kind === 'code' || block.kind === 'table') return <pre>{body}</pre>;
  return <p>{body}</p>;
});

/**
 * A document the way it reads, with every proposed change in its place: what
 * goes struck through, what comes beside it, and the reason in the margin at
 * the same height. On a narrow pane, or a phone, the reason and its two keys
 * travel in a strip under the thumb.
 */
export function Paper({ text, changes, current, onCurrent, onKeep, onDiscard, busy = false, code = false, loose = [] }: PaperProps) {
  const root = useRef<HTMLDivElement>(null);
  const margin = useRef<HTMLElement>(null);
  const [wide, setWide] = useState(true);
  const [tops, setTops] = useState<Record<string, number>>({});
  const ids = changes.map((c) => c.id).join(' ');

  const { blocks, hidden, book } = useMemo(() => {
    const { laid, loose: over } = layable(changes);
    const list = paperBlocks(text, laid.flatMap((c) => (code ? refineLines : refineChange)(text, c)), code);
    // A story is set like one: paragraphs run on, each with its first line in.
    const lines = list.filter((b) => b.kind === 'text');
    const story = !code && lines.length > 3 && list.every((b) => b.kind === 'text' || b.kind === 'heading' || b.kind === 'rule')
      && lines.some((b) => /^[—–«“"]/.test(text.slice(b.start, b.start + 1)));
    return { blocks: list, hidden: new Set(over), book: story };
  }, [text, changes, code]);

  /** Each reason at the height of its change; the open one keeps its place and the others make room. */
  const place = useCallback(() => {
    const el = root.current;
    const side = margin.current;
    if (!el) return;
    const base = el.getBoundingClientRect().top;
    const notes = changes.flatMap((c) => {
      const mark = el.querySelector<HTMLElement>(`[data-change="${CSS.escape(c.id)}"]`);
      const note = side?.querySelector<HTMLElement>(`[data-note="${CSS.escape(c.id)}"]`);
      if (!mark || !note) return [];
      const line = mark.getClientRects()[0] ?? mark.getBoundingClientRect();
      return [{ id: c.id, top: line.top - base, height: note.offsetHeight }];
    }).sort((a, b) => a.top - b.top);
    const at = Math.max(0, notes.findIndex((n) => n.id === current));
    const out: Record<string, number> = {};
    let edge = -Infinity;
    for (let i = at; i < notes.length; i++) {
      const top = Math.max(notes[i].top, edge);
      out[notes[i].id] = Math.round(top);
      edge = top + notes[i].height + 10;
    }
    let roof = notes[at] ? out[notes[at].id] : 0;
    for (let i = at - 1; i >= 0; i--) {
      const top = Math.min(notes[i].top, roof - notes[i].height - 10);
      out[notes[i].id] = Math.round(top);
      roof = top;
    }
    setTops((was) => (Object.keys(out).length === Object.keys(was).length && Object.entries(out).every(([id, top]) => was[id] === top) ? was : out));
  }, [changes, current]);

  useLayoutEffect(place, [place, blocks, wide]);
  useEffect(() => {
    const el = root.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const watch = new ResizeObserver(() => { setWide(el.clientWidth >= MARGIN_FROM); place(); });
    watch.observe(el);
    void document.fonts?.ready.then(place);
    return () => watch.disconnect();
  }, [place]);

  // Moving to a change brings it into view, never when it already is.
  const shown = useRef<string | null>(null);
  useEffect(() => {
    if (!current || shown.current === current) return;
    const first = shown.current === null;
    shown.current = current;
    const mark = root.current?.querySelector<HTMLElement>(`[data-change="${CSS.escape(current)}"]`);
    const view = root.current?.closest<HTMLElement>('.fs-beside__scroll');
    if (!mark || !view || first && view.scrollTop > 0) return;
    const box = mark.getBoundingClientRect();
    const frame = view.getBoundingClientRect();
    if (box.top >= frame.top + 40 && box.bottom <= frame.bottom - 150) return;
    view.scrollTo({ top: view.scrollTop + box.top - frame.top - frame.height * 0.32, behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
  }, [current, ids]);

  const at = changes.findIndex((c) => c.id === current);
  const open = at >= 0 ? changes[at] : null;
  const step = (delta: number) => { if (changes.length) onCurrent(changes[(at + delta + changes.length) % changes.length].id); };
  const why = (c: PaperChange) => c.note || c.reason || '';

  return (
    <>
      <div className="fs-paper" ref={root} data-wide={(wide && changes.length > 0) || undefined} data-testid="paper">
        <article className="fs-paper__sheet" data-code={code || undefined} data-book={book || undefined} lang={document.documentElement.lang || undefined}>
          {blocks.map((block, i) => (
            <Block key={`${block.start}:${i}`} block={block} source={text} current={block.ids.includes(current ?? '') ? current : null} onCurrent={onCurrent} />
          ))}
        </article>
        {wide && changes.length > 0 && (
          <aside className="fs-paper__margin" ref={margin} aria-label={t('Reasons')}>
            {changes.filter((c) => !hidden.has(c.id)).map((c) => (
              <section key={c.id} className="fs-paper__note" data-note={c.id} data-active={c.id === current || undefined}
                style={{ transform: `translateY(${tops[c.id] ?? 0}px)`, visibility: tops[c.id] === undefined ? 'hidden' : undefined }} onMouseDown={() => onCurrent(c.id)}>
                {why(c) && <p>{why(c)}</p>}
                {c.id === current && (
                  <div>
                    <Button size="sm" variant="primary" label={t('Keep#change')} hint="A" disabled={busy} onClick={() => onKeep(c.id)} testId="change-keep" />
                    <Button size="sm" label={t('Discard')} hint="X" disabled={busy} onClick={() => onDiscard(c.id)} testId="change-discard" />
                  </div>
                )}
              </section>
            ))}
          </aside>
        )}
        {(loose.length > 0 || hidden.size > 0) && (
          <ul className="fs-paper__loose">
            {[...changes.filter((c) => hidden.has(c.id)), ...loose].map((c) => (
              <li key={c.id}>
                <span>{c.after ? <ins>{c.after}</ins> : t('Delete')} <small>{why(c) || t('It has no place in the text any more.')}</small></span>
                <Button size="sm" label={t('Discard')} disabled={busy} onClick={() => onDiscard(c.id)} />
              </li>
            ))}
          </ul>
        )}
      </div>
      {!wide && open && (
        <div className="fs-paper__strip" role="group" aria-label={t('Change {n} of {total}', { n: at + 1, total: changes.length })} data-testid="change-strip">
          {why(open) && <p>{why(open)}</p>}
          <div>
            <IconButton icon={ChevronUp} label={t('Previous change')} disabled={changes.length < 2} onClick={() => step(-1)} />
            <small>{t('{a} of {b}', { a: at + 1, b: changes.length })}</small>
            <IconButton icon={ChevronDown} label={t('Next change')} disabled={changes.length < 2} onClick={() => step(1)} />
            <Button label={t('Discard')} disabled={busy} onClick={() => onDiscard(open.id)} testId="change-discard" />
            <Button variant="primary" label={t('Keep#change')} disabled={busy} onClick={() => onKeep(open.id)} testId="change-keep" />
          </div>
        </div>
      )}
    </>
  );
}
