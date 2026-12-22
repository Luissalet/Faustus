import { ArrowDown, ArrowUp, ExternalLink } from 'lucide-react';
import { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router';
import { openMiniAppWindow } from '../../adapters/miniapps';
import { refreshPanels, reorderPanels, type Panel } from '../../adapters/panels';
import { IconButton } from '../../components';
import { t } from '../../i18n';
import { MiniAppFrame, MiniAppGlyph } from './MiniAppCard';
import './miniapps.css';

/** The saved mini apps in the screen of panels: one line each, in the order of the sidebar. */
export function MiniAppRows({ panels }: { panels: Panel[] }) {
  const navigate = useNavigate();
  const [error, setError] = useState('');
  const apps = panels.filter((p) => p.app);
  if (!apps.length) return null;
  const move = async (at: number, by: number) => {
    // The order is one for every panel: two neighbours of this list change places in it.
    const ids = panels.map((p) => p.id);
    const [a, b] = [ids.indexOf(apps[at].id), ids.indexOf(apps[at + by].id)];
    [ids[a], ids[b]] = [ids[b], ids[a]];
    try { await reorderPanels(ids); await refreshPanels(); } catch (e) { setError((e as Error).message); }
  };
  return (
    <>
      <ul className="fs-miniapps__list" aria-label={t('Mini apps')}>
        {apps.map((p, i) => (
          <li key={p.id} data-testid={`miniapp-row-${p.id}`}>
            <button type="button" onClick={() => navigate(`/panels/${p.id}`)}>
              <MiniAppGlyph name={p.icon} />
              <b>{p.name}</b>
              <span>{p.app?.summary || p.description}</span>
            </button>
            <IconButton icon={ExternalLink} label={t('Open in a window')} onClick={() => openMiniAppWindow({ id: p.id, size: p.app?.size })} />
            <IconButton icon={ArrowUp} label={t('Up')} disabled={i === 0} onClick={() => { void move(i, -1); }} />
            <IconButton icon={ArrowDown} label={t('Down')} disabled={i === apps.length - 1} onClick={() => { void move(i, 1); }} />
          </li>
        ))}
      </ul>
      {error && <p className="fs-pnl__why" data-tone="bad" role="alert">{error}</p>}
    </>
  );
}

/** One mini app, in the place of the screen: its window carries its own bar. */
export function MiniAppView({ id }: { id: string }) {
  const navigate = useNavigate();
  const gone = useCallback(() => { void refreshPanels().then(() => navigate('/panels')); }, [navigate]);
  const changed = useCallback(() => { void refreshPanels(); }, []);
  useEffect(() => { document.getElementById('fs-main')?.focus({ preventScroll: true }); }, []);
  return (
    <div className="fs-pnl fs-pnl--view fs-miniapp-screen" data-testid="panel-view">
      <MiniAppFrame key={id} id={id} fill onRemoved={gone} onState={changed} />
    </div>
  );
}
