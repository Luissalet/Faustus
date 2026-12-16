import { AgoraPersonContext } from './agora/util';
import { t } from '../i18n';
import { Check, ChevronDown, Code2, Copy, CornerDownLeft, ImageOff, Play } from 'lucide-react';
import { createContext, useContext, useEffect, useId, useMemo, useState, type ReactNode } from 'react';
import { findSensitive, getDisplay, stripEmojis, useDisplay } from '../shell/display';
import { writeClipboardText } from '../lib/clipboard-write';
import { parseMarkdown, safeHref, safeSrc, workspaceLink, type Block, type Footnote, type Inline } from '../lib/markdown';
import { familyLocator, familyUri, findResponseSource, parsePresentation, PRESENTATION_LANGS, type ResponseSource } from '../lib/responsePresentation';
import { SourceLink } from '../components/ResponseSources';
import { FamilyLink } from '../components/FamilyLink';
import './response-quality.css';
import { replaceShortcodesInProse } from '../lib/emoji';
import { CHART_FENCE_LANGS, parseChartSpec } from '../lib/chartSpec';
import { ChartBlock } from '../components/ChartBlock';
import { AppFrame } from '../components/AppFrame';
import { UI_BLOCK_LANGS, parseUiBlock } from '../lib/uiBlocks';
import { UiBlock } from '../components/UiBlock';
import { MermaidView } from '../components/MermaidView';

/**
 * The transcript's reader. Parsing lives in lib/markdown.ts; this turns the
 * tree into React and keeps the two things only the shell knows about: the
 * blur (a secret in a reply becomes a click-to-reveal button) and the emoji
 * switch.
 */

function Mention({ id, children }: { id: string; children: ReactNode }) {
  const person = useContext(AgoraPersonContext);
  return <span className="fs-rich__mention" data-mention={id} data-person-mention={Boolean(person && (id === person.id || id === 'person')) || undefined}>{children}</span>;
}

/** A run of plain text; with the blur on, its secrets become reveal-on-click buttons. */
function plain(text: string, key: string): ReactNode[] {
  const mentions = (value: string, prefix: string): ReactNode[] => {
    const out: ReactNode[] = [];
    const pattern = /(?<![\p{L}\p{N}_@/\\.-])@[\p{L}\p{N}_](?:[\p{L}\p{N}_.-]*[\p{L}\p{N}_])?(?![\p{L}\p{N}_/\\-])/gu;
    let end = 0;
    for (const match of value.matchAll(pattern)) {
      const start = match.index!;
      if (start > end) out.push(value.slice(end, start));
      out.push(<Mention id={match[0].slice(1).toLowerCase()} key={`${prefix}-${start}`}>{match[0]}</Mention>);
      end = start + match[0].length;
    }
    if (end < value.length) out.push(value.slice(end));
    return out;
  };
  if (!getDisplay().blur) return mentions(text, key);
  return findSensitive(text).map((run, i) =>
    run.sensitive ? <Censored key={`${key}-${i}`} text={run.text} /> : mentions(run.text, `${key}-${i}`),
  );
}

function Censored({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  return (
    <button type="button" className="fs-censor" data-open={open || undefined} title={open ? t('Hide again') : t('Blurred: click to reveal')} onClick={() => setOpen((o) => !o)}>
      {text}
    </button>
  );
}

const OpenWorkspaceFile = createContext<((path: string) => void) | undefined>(undefined);
/** Opens a document in the side panel: by id, or by title when the link lost its id. */
const OpenDocument = createContext<((id: string, title: string) => void) | undefined>(undefined);
const ObservedSources = createContext<readonly ResponseSource[]>([]);

/** Where a pick in a ```choices``` / ```decision``` block goes: the
 * conversation's composer. Studio provides it around the transcript; every
 * other reader leaves it unset and the block's buttons stay disabled. */
export const RichReply = createContext<((text: string) => void) | undefined>(undefined);

function UiFence({ lang, code }: { lang: string; code: string }) {
  const onReply = useContext(RichReply);
  const parsed = useMemo(() => parseUiBlock(lang, code), [lang, code]);
  if (!parsed.ok) return <CodeBlock lang={lang} code={code} />;
  return <UiBlock spec={parsed.spec} onReply={onReply} />;
}

/* ── Remote pictures wait for a click ──
 * A reply can carry `![x](https://host/?q=…)`: loading it on sight sends
 * whatever is in that URL to that host, which is how an injected page turns
 * a model into a beacon (security audit 26-09). Pictures from this app,
 * data: URLs and hosts already allowed in this tab load straight away;
 * anything else shows its host and a button. */
const allowedImageHosts = new Set<string>();
const hostListeners = new Set<() => void>();
function allowImageHost(host: string) {
  allowedImageHosts.add(host);
  hostListeners.forEach((fn) => fn());
}

function remoteImageHost(src: string): string | null {
  try {
    const url = new URL(src, window.location.href);
    if (url.protocol === 'data:' || url.protocol === 'blob:') return null;
    if (url.origin === window.location.origin) return null;
    return url.host || null;
  } catch {
    return null;
  }
}

function RichImage({ src, alt }: { src: string; alt: string }) {
  const host = remoteImageHost(src);
  const [shown, setShown] = useState(() => !host || allowedImageHosts.has(host));
  // One click on a host shows every picture from it already on screen.
  useEffect(() => {
    if (shown || !host) return;
    const listener = () => {
      if (allowedImageHosts.has(host)) setShown(true);
    };
    hostListeners.add(listener);
    return () => {
      hostListeners.delete(listener);
    };
  }, [shown, host]);
  if (shown) return <img className="fs-rich__img" src={src} alt={alt} loading="lazy" />;
  return (
    <span className="fs-rich__img-wait" data-testid="rich-remote-image">
      <ImageOff size={14} aria-hidden="true" />
      <span className="fs-rich__img-wait-text">
        {alt ? `${alt} · ` : ''}
        {t('Image from {host}', { host: host ?? '' })}
      </span>
      <button
        type="button"
        className="fs-rich__img-wait-btn"
        onClick={() => {
          setShown(true);
          if (host) allowImageHost(host);
        }}
        title={t('Loading it tells {host} that you opened it, and anything written in its address.', { host: host ?? '' })}
      >
        {t('Show')}
      </button>
    </span>
  );
}

/** `[Title](#document-<id>)` is how the document tools link what they wrote.
 * Returns the id ('' when the model dropped it) or null for any other href. */
export function documentLinkId(href: string): string | null {
  const match = /^#document-([\w-]*)$/.exec(String(href || '').trim());
  return match ? match[1] : null;
}

/** An in-app link (a fragment or a path on this same server) must never get
 * `target=_blank`: in the desktop app that opens a second Faustus window. */
function sameOrigin(href: string): boolean {
  if (href.startsWith('#')) return true;
  try {
    return new URL(href, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

function RichLink({ href, children }: { href: string; children: ReactNode }) {
  const onOpenFile = useContext(OpenWorkspaceFile);
  const onOpenDoc = useContext(OpenDocument);
  const source = findResponseSource(href, useContext(ObservedSources));
  const path = workspaceLink(href);
  const docId = documentLinkId(href);
  if (source) return <SourceLink source={source} href={href}>{children}</SourceLink>;
  const family = familyUri(href);
  if (family) return <FamilyLink uri={family} locator={familyLocator(href)} describe>{children}</FamilyLink>;
  if (docId !== null) {
    return <a className="fs-link" href={href} onClick={event => {
      event.preventDefault();
      onOpenDoc?.(docId, (event.currentTarget.textContent || '').trim());
    }}>{children}</a>;
  }
  const local = sameOrigin(href);
  return <a className="fs-link" href={href} target={(path && onOpenFile) || local ? undefined : '_blank'} rel="noreferrer" onClick={event => {
    if (!path || !onOpenFile || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onOpenFile(path);
  }}>{children}</a>;
}

function inlines(nodes: Inline[], key: string, uid: string): ReactNode[] {
  const out: ReactNode[] = [];
  nodes.forEach((node, i) => {
    const k = `${key}-${i}`;
    switch (node.kind) {
      case 'text':
        out.push(...plain(node.text, k));
        break;
      case 'break':
        out.push(<br key={k} />);
        break;
      case 'code':
        out.push(<code key={k}>{node.text}</code>);
        break;
      case 'strong':
        out.push(<strong key={k}>{inlines(node.children, k, uid)}</strong>);
        break;
      case 'em':
        out.push(<em key={k}>{inlines(node.children, k, uid)}</em>);
        break;
      case 'del':
        out.push(<del key={k}>{inlines(node.children, k, uid)}</del>);
        break;
      case 'image':
        out.push(<RichImage key={k} src={node.src} alt={node.alt} />);
        break;
      case 'note':
        out.push(
          <a key={k} className="fs-rich__ref" id={`${uid}-ref-${node.index}`} href={`#${uid}-note-${node.index}`} aria-label={t('Footnote {n}').replace('{n}', String(node.index))}>
            {node.index}
          </a>,
        );
        break;
      default:
        out.push(
          <RichLink key={k} href={node.href}>
            {inlines(node.children, k, uid)}
          </RichLink>,
        );
    }
  });
  return out;
}

const DIAGRAM_LANGS = new Set(['mermaid', 'mmd']);

/** Fenced languages a reply can run as a small app, right in the chat. */
const RUNNABLE_LANGS = new Set(['html', 'htm', 'svg']);

function CodeBlock({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);
  const runnable = RUNNABLE_LANGS.has(lang.trim().toLowerCase());
  const [running, setRunning] = useState(false);
  if (runnable && running) {
    return (
      <div className="fs-rich__codewrap fs-rich__appwrap">
        <AppFrame code={code} />
        <button type="button" className="fs-rich__copy fs-rich__run" aria-label={t('Show the code')} title={t('Show the code')}
          onClick={() => setRunning(false)}>
          <Code2 size={13} aria-hidden="true" />
        </button>
      </div>
    );
  }
  return (
    <div className="fs-rich__codewrap">
      <pre className="fs-rich__code" data-lang={lang || undefined}>
        <code>{code}</code>
      </pre>
      {runnable && (
        <button type="button" className="fs-rich__copy fs-rich__run" aria-label={t('Run it here')} title={t('Run it here (offline, sandboxed)')}
          onClick={() => setRunning(true)}>
          <Play size={13} aria-hidden="true" />
        </button>
      )}
      <button
        type="button"
        className="fs-rich__copy"
        aria-label={copied ? t('Copied') : t('Copy code')}
        title={copied ? t('Copied') : t('Copy code')}
        onClick={() => {
          void writeClipboardText(code).then((ok) => {
            if (!ok) return;
            setCopied(true);
            setTimeout(() => setCopied(false), 1400);
          });
        }}
      >
        {copied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
      </button>
    </div>
  );
}

const HEADINGS = ['h1', 'h2', 'h3', 'h4', 'h5', 'h6'] as const;

function PresentationFence({ lang, code }: { lang: string; code: string }) {
  const sources = useContext(ObservedSources);
  const onOpenFile = useContext(OpenWorkspaceFile);
  const spec = useMemo(() => parsePresentation(lang, code), [lang, code]);
  if (!spec) return <CodeBlock lang={lang} code={code} />;
  const content = <Rich text={spec.body} sources={sources} onOpenFile={onOpenFile} />;
  if (spec.kind === 'details') return <details className="fs-response-details"><summary><ChevronDown size={14} aria-hidden="true" />{plain(spec.summary, 'summary')}</summary>{content}</details>;
  return <section className="fs-response-entity" aria-label={spec.title}>
    {spec.image && <div className="fs-response-entity__image"><RichImage src={safeSrc(spec.image)} alt={spec.alt || spec.title} /></div>}
    <div className="fs-response-entity__content">
      <h3 className="fs-response-entity__title">{spec.url ? <RichLink href={safeHref(spec.url)}>{plain(spec.title, 'title')}</RichLink> : plain(spec.title, 'title')}</h3>
      {content}
    </div>
  </section>;
}

function Item({ item, k, uid }: { item: { task?: boolean; done?: boolean; blocks: Block[] }; k: string; uid: string }) {
  const only = item.blocks.length === 1 && item.blocks[0].kind === 'para' ? item.blocks[0] : null;
  const body = only ? inlines(only.children, k, uid) : <Blocks blocks={item.blocks} k={k} uid={uid} />;
  if (!item.task) return <li className="fs-rich__item">{body}</li>;
  return (
    <li className="fs-rich__item fs-rich__task" data-done={item.done || undefined}>
      <input type="checkbox" checked={item.done ?? false} readOnly disabled aria-label={item.done ? t('Done') : t('Not done')} />
      <span>{body}</span>
    </li>
  );
}

function One({ block, k, uid }: { block: Block; k: string; uid: string }) {
  switch (block.kind) {
    case 'heading': {
      const H = HEADINGS[block.level - 1];
      return (
        <H className="fs-rich__h" data-level={block.level}>
          {inlines(block.children, k, uid)}
        </H>
      );
    }
    case 'code': {
      if (PRESENTATION_LANGS.has(block.lang.trim().toLowerCase())) {
        return <PresentationFence lang={block.lang.trim()} code={block.code} />;
      }
      if (CHART_FENCE_LANGS.has(block.lang.trim().toLowerCase())) {
        const parsed = parseChartSpec(block.code);
        if (parsed.ok) return <ChartBlock spec={parsed.spec} />;
        // Invalid chart JSON: never crash, never raw HTML — fall through to
        // the plain code block exactly like any other fenced language.
      }
      // Invalid block JSON falls back to the plain code block inside UiFence.
      if (UI_BLOCK_LANGS.has(block.lang.trim().toLowerCase())) return <UiFence lang={block.lang} code={block.code} />;
      if (DIAGRAM_LANGS.has(block.lang.trim().toLowerCase())) return <MermaidView code={block.code} />;
      return <CodeBlock lang={block.lang} code={block.code} />;
    }
    case 'rule':
      return <hr className="fs-rich__rule" />;
    case 'quote':
      return (
        <blockquote className="fs-rich__quote">
          <Blocks blocks={block.blocks} k={k} uid={uid} />
        </blockquote>
      );
    case 'list': {
      const List = block.ordered ? 'ol' : 'ul';
      return (
        <List className="fs-rich__list" start={block.ordered && block.start !== 1 ? block.start : undefined}>
          {block.items.map((item, i) => (
            <Item key={i} item={item} k={`${k}-i${i}`} uid={uid} />
          ))}
        </List>
      );
    }
    case 'table':
      return (
        <div className="fs-rich__tablewrap" role="region" aria-label={t('Table')} tabIndex={0}>
          <table className="fs-rich__table">
            <thead>
              <tr>
                {block.head.map((cell, i) => (
                  <th key={i} data-align={block.align[i] ?? undefined} scope="col">
                    {inlines(cell, `${k}-h${i}`, uid)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, r) => (
                <tr key={r}>
                  {row.map((cell, c) => (
                    <td key={c} data-align={block.align[c] ?? undefined}>
                      {inlines(cell, `${k}-r${r}c${c}`, uid)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    default:
      return <p>{inlines(block.children, k, uid)}</p>;
  }
}

function Blocks({ blocks, k, uid }: { blocks: Block[]; k: string; uid: string }) {
  return (
    <>
      {blocks.map((block, i) => (
        <One key={i} block={block} k={`${k}-${i}`} uid={uid} />
      ))}
    </>
  );
}

function Notes({ notes, uid }: { notes: Footnote[]; uid: string }) {
  return (
    <section className="fs-rich__notes" aria-label={t('Footnotes')}>
      <ol>
        {notes.map((note) => (
          <li key={note.id} id={`${uid}-note-${note.index}`}>
            <Blocks blocks={note.blocks} k={`n${note.index}`} uid={uid} />
            <a className="fs-rich__back" href={`#${uid}-ref-${note.index}`} title={t('Back to the text')} aria-label={t('Back to the text')}>
              <CornerDownLeft size={12} aria-hidden="true" />
            </a>
          </li>
        ))}
      </ol>
    </section>
  );
}

export function Rich({ text: raw, onOpenFile, onOpenDoc, sources = [] }: { text: string; onOpenFile?: (path:string)=>void; onOpenDoc?: (id: string, title: string) => void; sources?: readonly ResponseSource[] }) {
  const display = useDisplay();
  // useId gives ':r3:'; a colon in a fragment id is legal but awkward to link.
  const uid = useId().replace(/:/g, 'x');
  // `:blush:` is what the model writes; 😊 is what it meant. Convert first,
  // then honour the toggle, so switching emojis off does not leave the
  // shortcode behind as literal text.
  const written = replaceShortcodesInProse(raw);
  const text = display.emojis ? written : stripEmojis(written);
  const { blocks, footnotes } = useMemo(() => parseMarkdown(text), [text]);
  return (
    <OpenWorkspaceFile.Provider value={onOpenFile}>
    <OpenDocument.Provider value={onOpenDoc}>
    <ObservedSources.Provider value={sources}>
    <div className="fs-rich">
      <Blocks blocks={blocks} k="b" uid={uid} />
      {footnotes.length > 0 && <Notes notes={footnotes} uid={uid} />}
    </div>
    </ObservedSources.Provider>
    </OpenDocument.Provider>
    </OpenWorkspaceFile.Provider>
  );
}
