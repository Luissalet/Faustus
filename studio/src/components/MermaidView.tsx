import { Check, Code2, Copy, Download, Maximize2, Minus, Plus, Scan, Workflow } from 'lucide-react';
import { useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent, type ReactNode, type WheelEvent } from 'react';
import { Dialog } from './Dialog';
import { IconButton } from './IconButton';
import { t } from '../i18n';
import { writeClipboardText } from '../lib/clipboard-write';
import { drawMermaid, standaloneSvg, svgSize } from '../lib/mermaid';

export interface MermaidViewProps {
  code: string;
  /** Defaults to a generic name — callers with a natural id (a run id, a
   *  future id) should pass their own so the download is identifiable. */
  filename?: string;
}

/** A reply that is still arriving changes every few milliseconds: draw when it pauses. */
const DRAW_MS = 180;
/** How long the source must stay still before an invalid one is called an error. */
const SETTLED_MS = 1200;

/** The colours in force, as one string: it changes with the theme (explicit
 *  choice, system, or the app's own colours) and not with the other styles the
 *  shell keeps writing on the root element. */
const themeKey = () => {
  const style = getComputedStyle(document.documentElement);
  return ['--fs-surface-1', '--fs-surface-3', '--fs-text-1', '--fs-brand'].map((token) => style.getPropertyValue(token).trim()).join(' ');
};
function useThemeKey(): string {
  const [key, setKey] = useState(themeKey);
  useEffect(() => {
    const read = () => setKey(themeKey());
    const observer = new MutationObserver(read);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'data-theme-source'] });
    const system = window.matchMedia('(prefers-color-scheme: light)');
    system.addEventListener('change', read);
    return () => { observer.disconnect(); system.removeEventListener('change', read); };
  }, []);
  return key;
}

/**
 * A Mermaid diagram: the drawing, with its source one click away, SVG copy
 * and download, and a full-screen view with zoom. Used by ```mermaid```
 * fences in replies and by the screens that get a diagram from the server.
 *
 * While the source is incomplete (a reply being written) the last good
 * drawing stays; before there is one, the source is shown as text. The
 * engine runs in strict mode: labels are text, and scripts in the source
 * are dropped.
 */
export function MermaidView({ code, filename = 'diagram.mmd' }: MermaidViewProps) {
  const host = useRef<HTMLDivElement>(null);
  const theme = useThemeKey();
  const [svg, setSvg] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [source, setSource] = useState(false);
  const [full, setFull] = useState(false);
  const [copied, setCopied] = useState<'svg' | 'code' | null>(null);
  const [refused, setRefused] = useState(false);

  useEffect(() => {
    let stale = false;
    let settle: ReturnType<typeof setTimeout> | undefined;
    const pending = setTimeout(() => {
      const el = host.current;
      if (!el) return;
      drawMermaid(code, el).then((drawn) => {
        if (stale) return;
        setSvg(drawn);
        setError(null);
      }, (reason: unknown) => {
        if (stale) return;
        settle = setTimeout(() => setError(String((reason as Error)?.message ?? reason)), SETTLED_MS);
      });
    }, DRAW_MS);
    return () => { stale = true; clearTimeout(pending); clearTimeout(settle); };
  }, [code, theme]);

  const size = useMemo(() => svgSize(svg), [svg]);
  const stem = filename.replace(/\.mmd$/, '');
  const file = () => standaloneSvg(svg, host.current ? getComputedStyle(host.current).getPropertyValue('--fs-surface-1').trim() : 'white');

  const copy = async (what: 'svg' | 'code') => {
    const ok = await writeClipboardText(what === 'svg' ? file() : code);
    setRefused(!ok);
    if (!ok) return;
    setCopied(what);
    setTimeout(() => setCopied(null), 1600);
  };
  const download = () => {
    const blob = svg ? new Blob([file()], { type: 'image/svg+xml' }) : new Blob([code], { type: 'text/vnd.mermaid' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = svg ? `${stem}.svg` : `${stem}.mmd`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const showSource = source || !svg;
  const exports = <>
    <IconButton size="sm" icon={copied === 'svg' ? Check : Copy} label={copied === 'svg' ? t('Copied') : t('Copy SVG')} onClick={() => void copy('svg')} testId="mermaid-copy" />
    <IconButton size="sm" icon={Download} label={t('Download SVG')} onClick={download} testId="mermaid-download" />
  </>;
  return (
    <div className="fs-mermaid" data-testid="mermaid-view" data-state={svg ? 'drawn' : error ? 'error' : 'source'} ref={host}>
      <div className="fs-mermaid__actions" role="toolbar" aria-label={t('Diagram')}>
        {svg && <IconButton size="sm" icon={source ? Workflow : Code2} label={source ? t('Show the diagram') : t('Show the code')} onClick={() => setSource((v) => !v)} testId="mermaid-source" />}
        {showSource && <IconButton size="sm" icon={copied === 'code' ? Check : Copy} label={copied === 'code' ? t('Copied') : t('Copy code')} onClick={() => void copy('code')} testId="mermaid-copy-code" />}
        {showSource && !svg && <IconButton size="sm" icon={Download} label={t('Download .mmd')} onClick={download} testId="mermaid-download-code" />}
        {!showSource && exports}
        {svg && <IconButton size="sm" icon={Maximize2} label={t('Full screen')} onClick={() => setFull(true)} testId="mermaid-full" />}
      </div>
      {error && <p className="fs-mermaid__hint" role="status" data-testid="mermaid-error">
        {svg ? t('The last change is not a valid diagram: this is the previous one.') : t('This is not a valid diagram, so here is its code.')} <span>{error.split('\n')[0]}</span>
      </p>}
      {refused && <p className="fs-mermaid__hint" role="alert">{t('The browser refused the clipboard — select the code and copy it by hand.')}</p>}
      {showSource
        ? <pre className="fs-mermaid__code" data-testid="mermaid-code">{code}</pre>
        : <Drawing svg={svg} className="fs-mermaid__canvas" style={{ '--fs-mermaid-w': `${size.width}px` } as CSSProperties} />}
      {svg && <Dialog open={full} onOpenChange={setFull} title={t('Diagram')} className="fs-mermaid__full" testId="mermaid-dialog">
        <Zoomable svg={svg} size={size} actions={exports} />
      </Dialog>}
    </div>
  );
}

/** The engine sanitises what it returns (strict mode), so it goes in as markup. */
function Drawing({ svg, className, style }: { svg: string; className: string; style?: CSSProperties }) {
  return <div className={className} style={style} role="img" aria-label={t('Diagram')} data-testid="mermaid-drawing" dangerouslySetInnerHTML={{ __html: svg }} />;
}

const ZOOM = { min: 0.1, max: 6, step: 1.25 };

function Zoomable({ svg, size, actions }: { svg: string; size: { width: number; height: number }; actions: ReactNode }) {
  const stage = useRef<HTMLDivElement>(null);
  // null: fits the window. On a phone a wide diagram would fit as a thin line
  // nobody can read: it opens at a readable size and scrolls.
  const [zoom, setZoom] = useState<number | null>(() => (window.innerWidth < 640 && size.width * 0.8 > window.innerWidth ? 0.8 : null));
  const [fit, setFit] = useState(1);
  useEffect(() => {
    const el = stage.current;
    if (!el) return;
    const measure = () => setFit(Math.max(ZOOM.min, Math.min(2, (el.clientWidth - 32) / size.width, (el.clientHeight - 32) / size.height)));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [size.width, size.height]);
  const scale = zoom ?? fit;
  const change = (factor: number) => setZoom(Math.min(ZOOM.max, Math.max(ZOOM.min, scale * factor)));
  const onWheel = (event: WheelEvent) => { if (event.ctrlKey || event.metaKey) change(event.deltaY < 0 ? ZOOM.step : 1 / ZOOM.step); };
  // Dragging with the mouse moves the drawing; touch already scrolls it.
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const onPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    if (event.pointerType !== 'mouse' || event.button !== 0) return;
    const el = event.currentTarget;
    drag.current = { x: event.clientX, y: event.clientY, left: el.scrollLeft, top: el.scrollTop };
    el.setPointerCapture(event.pointerId);
  };
  const onPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    if (!drag.current) return;
    event.currentTarget.scrollLeft = drag.current.left - (event.clientX - drag.current.x);
    event.currentTarget.scrollTop = drag.current.top - (event.clientY - drag.current.y);
  };
  const endDrag = () => { drag.current = null; };
  return <>
    <div className="fs-mermaid__actions fs-mermaid__actions--full" role="toolbar" aria-label={t('Zoom')}>
      <IconButton size="sm" icon={Minus} label={t('Zoom out')} onClick={() => change(1 / ZOOM.step)} testId="mermaid-zoom-out" />
      <output aria-live="polite" data-testid="mermaid-zoom">{Math.round(scale * 100)} %</output>
      <IconButton size="sm" icon={Plus} label={t('Zoom in')} onClick={() => change(ZOOM.step)} testId="mermaid-zoom-in" />
      <IconButton size="sm" icon={Scan} label={t('Fit to the window')} onClick={() => setZoom(null)} testId="mermaid-zoom-fit" />
      <span className="fs-mermaid__gap" />
      {actions}
    </div>
    <div ref={stage} className="fs-mermaid__stage" tabIndex={0} role="group" aria-label={t('Diagram')} onWheel={onWheel}
      onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={endDrag} onPointerCancel={endDrag}>
      <Drawing svg={svg} className="fs-mermaid__zoomed" style={{ inlineSize: Math.round(size.width * scale), blockSize: Math.round(size.height * scale) }} />
    </div>
  </>;
}
