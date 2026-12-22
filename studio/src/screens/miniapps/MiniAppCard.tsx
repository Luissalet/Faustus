import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { miniAppOf, type MiniApp } from '../../adapters/miniapps';
import { panelIcon } from '../../adapters/panels';
import { t } from '../../i18n';
import './miniapps.css';

/**
 * A mini app in the conversation: its own window (`/apps/{id}?in=chat`) framed at the height of what it shows.
 * The same app can appear in several turns (made, then changed three times); only the last one runs, the others are a
 * line that says so, and any of them can be opened there again.
 */
const cards = new Map<symbol, { app: string; node: HTMLElement }>();
const watchers = new Set<() => void>();
let stamp = 0;
function told() { stamp += 1; watchers.forEach((fn) => fn()); }
const watch = (fn: () => void) => { watchers.add(fn); return () => { watchers.delete(fn); }; };

function isLast(key: symbol): boolean {
  const me = cards.get(key);
  if (!me) return true;
  return ![...cards].some(([other, c]) => other !== key && c.app === me.app
    && Boolean(me.node.compareDocumentPosition(c.node) & Node.DOCUMENT_POSITION_FOLLOWING));
}

function useTheme(): 'dark' | 'light' {
  const read = () => {
    const chosen = document.documentElement.getAttribute('data-theme');
    return chosen === 'light' || chosen === 'dark' ? chosen : matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  };
  const [theme, setTheme] = useState<'dark' | 'light'>(read);
  useEffect(() => {
    const seen = new MutationObserver(() => setTheme(read()));
    seen.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    return () => seen.disconnect();
  }, []);
  return theme;
}

export function MiniAppFrame({ id, fill = false, onRemoved, onState }: { id: string; fill?: boolean; onRemoved?: () => void; onState?: (app: MiniApp) => void }) {
  const frame = useRef<HTMLIFrameElement>(null);
  const theme = useTheme();
  const [first] = useState(theme);
  const [height, setHeight] = useState(360);
  useEffect(() => {
    const heard = (e: MessageEvent) => {
      if (e.source !== frame.current?.contentWindow || e.data?.miniapphost !== id) return;
      if (e.data.type === 'height') setHeight(Math.max(120, Math.min(Number(e.data.height) || 0, 1400)));
      else if (e.data.type === 'removed') onRemoved?.();
      else if (e.data.type === 'state') onState?.(e.data.app as MiniApp);
    };
    window.addEventListener('message', heard);
    return () => window.removeEventListener('message', heard);
  }, [id, onRemoved, onState]);
  useEffect(() => { frame.current?.contentWindow?.postMessage({ to: 'miniapphost', type: 'theme', theme }, location.origin); }, [theme]);
  return (
    <iframe ref={frame} className="fs-miniapp__frame" data-fill={fill || undefined} data-testid={`miniapp-frame-${id}`} title={id}
      allow="clipboard-write; camera; microphone" style={fill ? undefined : { height }}
      src={`/apps/${encodeURIComponent(id)}?${fill ? '' : 'in=chat&'}theme=${first}`} />
  );
}

function Card({ id, name }: { id: string; name: string }) {
  const node = useRef<HTMLDivElement>(null);
  const key = useMemo(() => Symbol(id), [id]);
  const [here, setHere] = useState(false);
  const [now, setNow] = useState('');
  useSyncExternalStore(watch, () => stamp);
  useEffect(() => {
    if (node.current) cards.set(key, { app: id, node: node.current });
    told();
    return () => { cards.delete(key); told(); };
  }, [key, id]);
  const runs = here || isLast(key);
  return (
    <div ref={node} className="fs-miniapp" data-testid={`miniapp-${id}`} data-runs={runs}>
      {runs ? <MiniAppFrame id={id} onState={(app) => setNow(app.name)} /> : (
        <button type="button" className="fs-miniapp__line" onClick={() => setHere(true)}>
          <span>{now || name}</span><small>{t('It goes on further down')}</small>
        </button>
      )}
    </div>
  );
}

/** The apps the tool calls of a turn made or changed. A call that only wrote data in one tells its open window to look. */
export default function MiniAppCards({ steps }: { steps: { tool: string; output?: string }[] }) {
  const apps = useMemo(() => new Map(steps.map(miniAppOf).filter((a) => a !== null).map((a) => [a.id, a.name])), [steps]);
  const wrote = steps.filter((s) => s.tool.endsWith('miniapp_data') && s.output).length;
  useEffect(() => {
    if (wrote) document.querySelectorAll<HTMLIFrameElement>('.fs-miniapp__frame').forEach((f) => f.contentWindow?.postMessage({ to: 'miniapphost', type: 'sync' }, location.origin));
  }, [wrote]);
  return apps.size ? <>{[...apps].map(([id, name]) => <Card key={id} id={id} name={name} />)}</> : null;
}

export function MiniAppGlyph({ name, size = 16 }: { name: string; size?: number }) {
  const Icon = panelIcon(name);
  return <Icon size={size} aria-hidden="true" />;
}
