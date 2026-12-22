import { appPurpose } from '../../adapters/appPurpose';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ExternalLink, LayoutGrid, Maximize2, Minimize2, Pin, RotateCw, Undo2, X } from 'lucide-react';
import { Button, IconButton } from '../../components';
import {
  closeApp, dockErrorNotice, iconUrl, listApps, openApp, postDockResult, postDockState, registerFrame,
  setDockNotice, setSel, undoCanvas, useDockNotice, useDockSel,
  type DockApp,
} from '../../adapters/appDock';
import { getLang, t } from '../../i18n';
import './app-dock.css';

/**
 * The App tab: one of the family's Hoards in a frame next to the chat. The person uses it by hand; the agent
 * (app_view / app_act) sees the page and acts on it through the bridge the Hoard page loads. This component
 * is the host of the contract in Hoard Hub docs/APP_DOCK.md: it greets the page on every frame load, relays
 * what the server asks for and what the page answers, and checks that every message comes from the frame it
 * made and from that page's own origin. Without a bridge the app is still a plain embedded app.
 */

type Bridge = 'pending' | 'ready' | 'none';
const HANDSHAKE_MS = 3000;
const CANVAS_HANDSHAKE_MS = 10000;

function canvasText(english: string, spanish: string): string {
  return getLang() === 'es' ? spanish : english;
}

function canvasError(code: string, message: string): string {
  switch (code) {
    case 'vitruvius_not_found': return canvasText('Vitruvius is unavailable. Check the connector and Hoard Hub.', 'Vitruvius no está disponible. Comprueba el conector y Hoard Hub.');
    case 'vitruvius_unavailable': return canvasText('Vitruvius did not answer.', 'Vitruvius no responde.');
    case 'vitruvius_design_off': return canvasText('The Design module is off. Enable it in Vitruvius.', 'El módulo Diseño está apagado. Actívalo en Vitruvius.');
    case 'vitruvius_canvas_unavailable': return canvasText('This version of Vitruvius does not provide the live canvas.', 'Esta versión de Vitruvius no tiene el lienzo en directo.');
    case 'vitruvius_token': return canvasText('Check the Vitruvius connector credentials.', 'Comprueba las credenciales del conector de Vitruvius.');
    case 'vitruvius_no_undo': return canvasText('There is no canvas edit to undo here.', 'No hay ninguna edición del lienzo que deshacer aquí.');
    default: return message;
  }
}

const isVitruvius = (id?: string) => /^vitruvius(?:s?hoard)?$/.test((id || '').toLowerCase().replace(/[^a-z]/g, ''));

function currentTheme(): 'light' | 'dark' {
  const explicit = document.documentElement.getAttribute('data-theme');
  if (explicit === 'light' || explicit === 'dark') return explicit;
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function AppIcon({ app }: { app: Pick<DockApp, 'id' | 'name' | 'icon'> }) {
  const [broken, setBroken] = useState(false);
  if (!app.icon || broken) return <span className="fs-appdock__glyph" aria-hidden="true">{app.name.slice(0, 1).toUpperCase()}</span>;
  return <img className="fs-appdock__img" src={iconUrl(app.id)} alt="" width={28} height={28} loading="lazy" onError={() => setBroken(true)} />;
}

function stateLabel(state: string): string {
  if (state === 'running') return t('Running');
  if (state === 'starting') return t('Starting');
  return state === 'stopped' || state === 'down' ? t('Stopped') : t('Unknown');
}

const PIN_KEY = 'faustus.dock.pins';
function readPins(): string[] {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(PIN_KEY) || '[]');
    return Array.isArray(saved) ? saved.filter(id => typeof id === 'string') : [];
  } catch { return []; }
}

const fold = (text: string) => text.toLowerCase().normalize('NFD').replace(/[^\p{L}\p{N}]/gu, '');

function Picker({ sessionId, current, onPicked, onCancel }: {
  sessionId: string | null; current: string | null; onPicked: () => void; onCancel?: () => void;
}) {
  const [apps, setApps] = useState<DockApp[] | null>(null);
  const [error, setError] = useState('');
  const [filter, setFilter] = useState('');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [failure, setFailure] = useState('');
  const [pins, setPins] = useState(readPins);
  const [group, setGroup] = useState<'all' | 'pins' | 'running'>('all');
  const [stale, setStale] = useState(false);
  const [loading, setLoading] = useState(false);
  const request = useRef(0);

  const togglePin = (id: string) => {
    const next = pins.includes(id) ? pins.filter(p => p !== id) : [...pins, id];
    setPins(next);
    try { localStorage.setItem(PIN_KEY, JSON.stringify(next)); } catch { /* in-memory pins still work */ }
  };

  const load = useCallback(() => {
    const version = ++request.current;
    setLoading(true);
    setError('');
    listApps()
      .then(r => {
        if (version !== request.current) return;
        if (!r.available) throw Error(t('The Hoard Hub did not answer. Start it to open apps beside the chat.'));
        setApps(r.apps);
        setStale(Boolean(r.stale));
      })
      .catch(e => {
        if (version === request.current) { setError((e as Error).message); setStale(true); }
      })
      .finally(() => { if (version === request.current) setLoading(false); });
  }, []);
  useEffect(() => { if (sessionId) load(); }, [load, sessionId]);

  const shown = useMemo(() => {
    const terms = filter.split(/\s+/).map(fold).filter(Boolean);
    const rows = (apps ?? []).filter(a => {
      if (group === 'pins' && !pins.includes(a.id)) return false;
      if (group === 'running' && a.state !== 'running') return false;
      const fields = [a.id, a.name, a.purpose, appPurpose(a.id, a.purpose)].map(fold);
      return terms.every(term => fields.some(value => value.includes(term)));
    });
    return rows.sort((a, b) => Number(pins.includes(b.id)) - Number(pins.includes(a.id))
      || Number(b.state === 'running') - Number(a.state === 'running') || a.name.localeCompare(b.name));
  }, [apps, filter, group, pins]);

  const pick = async (app: DockApp) => {
    if (!sessionId || busyId) return;
    if (app.id === current) { onPicked(); return; }
    setBusyId(app.id);
    setFailure('');
    try {
      const snap = await openApp(sessionId, app.id);
      setSel(sessionId, { appId: snap.app_id || app.id, name: snap.name || app.name, url: snap.url || app.url,
        project: snap.project || undefined, canUndo: snap.can_undo, openId: snap.open_id });
      onPicked();
    } catch (e) {
      if (isVitruvius(app.id)) setDockNotice(sessionId, dockErrorNotice(e));
      else setFailure(t('Could not open {name}: {reason}', { name: app.name, reason: (e as Error).message }));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="fs-appdock__picker" data-testid="app-dock-picker">
      <div className="fs-appdock__pickhead">
        <h3>{t('Open an app beside the chat')}</h3>
        {onCancel && <IconButton icon={X} label={t('Back to the app')} size="sm" onClick={onCancel} />}
      </div>
      {!sessionId ? (
        <p className="fs-appdock__empty">{t('Send a first message to open an app beside this conversation.')}</p>
      ) : error && apps === null ? (
        <div className="fs-appdock__empty" role="alert">
          <p>{error}</p>
          <Button size="sm" label={t('Try again')} onClick={load} />
        </div>
      ) : apps === null ? (
        <ul className="fs-appdock__list" aria-busy="true" aria-label={t('Loading the apps')}>
          {Array.from({ length: 5 }, (_, i) => <li key={i} className="fs-appdock__row fs-appdock__row--skeleton" aria-hidden="true" />)}
        </ul>
      ) : (
        <>
          <div className="fs-appdock__search">
            <input className="fs-appdock__filter" type="search" value={filter} onChange={e => setFilter(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing && fold(filter) && shown.length === 1 && !loading) {
                  e.preventDefault();
                  void pick(shown[0]);
                }
              }}
              placeholder={t('Filter apps')} aria-label={t('Filter apps')} data-testid="app-dock-filter" />
            <IconButton icon={RotateCw} label={t('Refresh apps')} size="sm" onClick={load} disabled={loading || !!busyId} />
          </div>
          <div className="fs-appdock__groups" role="group" aria-label={t('Filter apps')}>
            {([['all', t('All apps')], ['pins', t('Pinned apps')], ['running', t('Running apps')]] as const).map(([id, label]) =>
              <button type="button" key={id} aria-pressed={group === id} onClick={() => setGroup(id)}>{label}</button>)}
          </div>
          {stale && <p className="fs-appdock__note" role="status">{t('Showing the last known list. App states may have changed.')}</p>}
          {failure && <p className="fs-appdock__fail" role="alert">{failure}</p>}
          {shown.length === 0 ? <p className="fs-appdock__empty">{group === 'pins' && !filter.trim()
            ? t('No pinned apps yet. Use the pin beside an app to keep it at the top.') : t('No apps found.')}</p> : (
            <ul className="fs-appdock__list">
              {shown.map(app => (
                <li key={app.id} className="fs-appdock__choice">
                  <button type="button" className="fs-appdock__row" data-state={app.state} data-current={app.id === current || undefined}
                    disabled={Boolean(busyId)} aria-busy={busyId === app.id || undefined}
                    onClick={() => void pick(app)} data-testid={'app-dock-app-' + app.id}>
                    <AppIcon app={app} />
                    <span className="fs-appdock__titles">
                      <span className="fs-appdock__name">{app.name}</span>
                      {app.purpose && <span className="fs-appdock__purpose" title={app.purpose}>{appPurpose(app.id, app.purpose)}</span>}
                    </span>
                    {busyId === app.id
                      ? <span className="fs-appdock__starting" role="status"><span className="fs-appdock__spin" aria-hidden="true" />{t('Starting {name}…', { name: app.name })}</span>
                      : <span className="fs-appdock__chip" data-state={app.state}>{stateLabel(app.state)}</span>}
                  </button>
                  <button type="button" className="fs-appdock__pin" aria-pressed={pins.includes(app.id)}
                    title={pins.includes(app.id) ? t('Unpin {name}', { name: app.name }) : t('Pin {name}', { name: app.name })}
                    aria-label={t('Pin {name}', { name: app.name })} onClick={() => togglePin(app.id)}>
                    <Pin size={15} aria-hidden="true" />
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}

export default function AppDock({ sessionId, hidden, maximized, onToggleMaximize, onMessage }: {
  sessionId: string | null;
  hidden?: boolean;
  /** The app has the whole work area and the chat is a composer strip. */
  maximized?: boolean;
  onToggleMaximize?: () => void;
  /** `dock/message` from the page: put text in the composer, and send it when asked. */
  onMessage: (text: string, send: boolean) => void;
}) {
  const sel = useDockSel(sessionId);
  const notice = useDockNotice(sessionId);
  const canvas = isVitruvius(sel?.appId);
  const connected = !canvas || notice?.code !== 'vitruvius_unavailable';
  const [undoing, setUndoing] = useState(false);
  const [picking, setPicking] = useState(false);
  const [bridge, setBridge] = useState<Bridge>('pending');
  const [loaded, setLoaded] = useState(false);
  const [reloads, setReloads] = useState(0);
  const frameRef = useRef<HTMLIFrameElement>(null);
  const readyRef = useRef(false);
  const waiters = useRef<Array<(ok: boolean) => void>>([]);
  const timer = useRef<number | undefined>(undefined);
  const onMessageRef = useRef(onMessage);
  onMessageRef.current = onMessage;

  const origin = useMemo(() => { try { return sel ? new URL(sel.url).origin : ''; } catch { return ''; } }, [sel]);
  const showPicker = !sel || picking;

  const post = useCallback((message: Record<string, unknown>) => {
    const target = frameRef.current?.contentWindow;
    if (target && origin) target.postMessage({ hoardDock: 1, ...message }, origin);
  }, [origin]);
  const greet = useCallback(() => post({ type: 'dock/hello', host: 'faustus', theme: currentTheme(), locale: getLang(), session: sessionId }), [post, sessionId]);

  const settle = useCallback((ok: boolean) => {
    const pending = waiters.current;
    waiters.current = [];
    pending.forEach(fn => fn(ok));
  }, []);

  // The server (and the tools) reach the frame through this handle.
  useEffect(() => {
    if (!sessionId || !origin) return;
    return registerFrame(sessionId, {
      post,
      greet,
      isReady: () => readyRef.current,
      whenReady: ms => new Promise<boolean>(resolve => {
        if (readyRef.current) { resolve(true); return; }
        const done = (ok: boolean) => { window.clearTimeout(t0); resolve(ok); };
        const t0 = window.setTimeout(() => { waiters.current = waiters.current.filter(fn => fn !== done); resolve(false); }, ms);
        waiters.current.push(done);
      }),
    });
  }, [sessionId, origin, post, greet]);

  // What the page says, only from the frame this tab made and from that page's own origin.
  useEffect(() => {
    if (!sessionId || !origin) return;
    const onWindowMessage = (event: MessageEvent) => {
      const frame = frameRef.current;
      if (!frame || event.source !== frame.contentWindow || event.origin !== origin) return;
      const m = event.data as Record<string, unknown> | null;
      if (!m || typeof m !== 'object' || m.hoardDock !== 1 || typeof m.type !== 'string') return;
      switch (m.type) {
        case 'dock/ready':
          window.clearTimeout(timer.current);
          readyRef.current = true;
          setBridge('ready');
          void postDockState({ session: sessionId, ready: true, tools: m.tools, context: m.context, app: m.app });
          settle(true);
          break;
        case 'dock/context':
          void postDockState({ session: sessionId, context: m.context });
          break;
        case 'dock/result':
          if (typeof m.id === 'string') {
            void postDockResult({ session: sessionId, id: m.id, ok: m.ok === true, result: m.result, error: m.error });
          }
          break;
        case 'dock/message':
          if (typeof m.text === 'string' && m.text.trim()) onMessageRef.current(m.text.slice(0, 20000), m.send === true);
          break;
        default:
      }
    };
    window.addEventListener('message', onWindowMessage);
    return () => window.removeEventListener('message', onWindowMessage);
  }, [sessionId, origin, settle]);

  // Greet the page on every load; if it never answers, the app still works as a plain embedded app.
  const onLoad = () => {
    setLoaded(true);
    readyRef.current = false;
    setBridge('pending');
    window.clearTimeout(timer.current);
    if (sessionId) void postDockState({ session: sessionId, ready: false });
    greet();
    timer.current = window.setTimeout(() => { if (!readyRef.current) { setBridge('none'); settle(false); } },
      canvas ? CANVAS_HANDSHAKE_MS : HANDSHAKE_MS);
  };
  useEffect(() => () => window.clearTimeout(timer.current), []);
  useEffect(() => {
    setLoaded(false);
    setBridge('pending');
    readyRef.current = false;
    if (!canvas) return;
    const loadTimer = window.setTimeout(() => {
      if (!readyRef.current) { setLoaded(true); setBridge('none'); settle(false); }
    }, CANVAS_HANDSHAKE_MS);
    return () => window.clearTimeout(loadTimer);
  }, [canvas, sel?.appId, sel?.url, sel?.openId, reloads, settle]);

  // How much room the page has, so app_view can say when a narrow panel hides parts of the app.
  useEffect(() => {
    const el = frameRef.current;
    if (!el || !sessionId || !sel || typeof ResizeObserver === 'undefined') return;
    let timer2: number | undefined;
    const send = () => {
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) void postDockState({ session: sessionId, viewport: { w: Math.round(r.width), h: Math.round(r.height) } });
    };
    const ro = new ResizeObserver(() => { window.clearTimeout(timer2); timer2 = window.setTimeout(send, 400); });
    ro.observe(el);
    send();
    return () => { ro.disconnect(); window.clearTimeout(timer2); };
  }, [sessionId, sel?.appId, sel?.url, reloads, loaded]);

  // The app follows the theme.
  useEffect(() => {
    const send = () => post({ type: 'dock/theme', theme: currentTheme() });
    const observer = new MutationObserver(send);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] });
    const media = window.matchMedia?.('(prefers-color-scheme: dark)');
    media?.addEventListener?.('change', send);
    return () => { observer.disconnect(); media?.removeEventListener?.('change', send); };
  }, [post]);

  const undo = async () => {
    if (!sessionId || undoing) return;
    setUndoing(true);
    setDockNotice(sessionId, null);
    try {
      await undoCanvas(sessionId);
    } catch (error) {
      setDockNotice(sessionId, dockErrorNotice(error));
    } finally {
      setUndoing(false);
    }
  };

  const close = async () => {
    if (!sessionId) return;
    setSel(sessionId, null);
    setDockNotice(sessionId, null);
    setPicking(false);
    await closeApp(sessionId).catch(() => null);
  };

  return (
    <div className="fs-appdock" hidden={hidden} data-testid="app-dock" data-bridge={sel ? bridge : undefined}>
      {notice && <p className="fs-appdock__note" role="alert">{canvasError(notice.code, notice.message)}</p>}
      {sel && (
        <>
          <div className="fs-appdock__bar" hidden={showPicker}>
            <AppIcon key={sel.appId} app={{ id: sel.appId, name: sel.name, icon: true }} />
            <span className="fs-appdock__bartitle" title={sel.name}>{sel.name}</span>
            {bridge === 'ready' && connected && <span className="fs-appdock__chip" data-state="agent" data-testid="app-dock-agent-chip">{t('Agent connected')}</span>}
            <span className="fs-appdock__grow" />
            {onToggleMaximize && (
              <span className="fs-appdock__max">
                <IconButton icon={maximized ? Minimize2 : Maximize2} label={maximized ? t('Bring the chat back (Esc)') : t('Make the app fill the window')} size="sm"
                  onClick={onToggleMaximize} testId="app-dock-maximize" />
              </span>
            )}
            {canvas && sel.canUndo && (
              <IconButton icon={Undo2} label={canvasText('Undo the canvas edit', 'Deshacer la edición del lienzo')} size="sm" onClick={() => void undo()}
                disabled={undoing} testId="app-dock-canvas-undo" />
            )}
            <IconButton icon={LayoutGrid} label={t('Switch app')} size="sm" onClick={() => setPicking(true)} testId="app-dock-switch" />
            <IconButton icon={RotateCw} label={t('Reload the app')} size="sm" onClick={() => setReloads(n => n + 1)} testId="app-dock-reload" />
            <IconButton icon={ExternalLink} label={t('Open in its own window')} size="sm" onClick={() => window.open(sel.url, '_blank', 'noopener')} testId="app-dock-external" />
            <IconButton icon={X} label={t('Close the app')} size="sm" onClick={() => void close()} testId="app-dock-close" />
          </div>
          {bridge === 'none' && !showPicker && (
            <p className="fs-appdock__note" role="status" data-testid="app-dock-nobridge">{canvas
              ? canvasText('The Vitruvius canvas did not connect. Reload the app to try again.', 'El lienzo de Vitruvius no se ha conectado. Recarga la app para volver a intentarlo.')
              : t('The agent cannot act in this app yet. You can still use it here.')}</p>
          )}
          <div className="fs-appdock__stage" hidden={showPicker}>
            <iframe
              key={sel.appId + ':' + sel.url + ':' + (sel.openId || '') + ':' + reloads}
              ref={frameRef}
              className="fs-appdock__frame"
              src={sel.url}
              title={sel.name}
              allow="clipboard-read; clipboard-write; fullscreen"
              referrerPolicy="origin"
              onLoad={onLoad}
              data-testid="app-dock-frame"
            />
            {!loaded && (
              <div className="fs-appdock__loading" role="status">
                <span className="fs-appdock__spin" aria-hidden="true" />
                {t('Loading {name}…', { name: sel.name })}
              </div>
            )}
          </div>
        </>
      )}
      {showPicker && (
        <Picker sessionId={sessionId} current={sel?.appId ?? null} onPicked={() => setPicking(false)} onCancel={sel ? () => setPicking(false) : undefined} />
      )}
    </div>
  );
}
