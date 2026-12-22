import { PanelsTopLeft, Plus, Search, Settings2 } from 'lucide-react';
import type { ReactNode } from 'react';
import { Link, NavLink, useNavigate } from 'react-router';
import { newPanelDraftHref, panelIcon, usePanels } from '../adapters/panels';
import { Menu } from '../components';
import { t } from '../i18n';
import { AgoraNavLink } from '../screens/agora/AgoraNavLink';
import { ApprovalBell } from './ApprovalInbox';
import { BrandMark } from './BrandMark';
import { NotificationTray } from './notifications-tray';
import { DESTINATIONS } from './routes';
import { useShell } from './store';
import { TalkButton } from './talk';
import { ThemeToggle } from './ThemeToggle';
import { toolsIn } from './toolPlacement';

/** A panel of the person's own gets its icon on the bar up to this many; the rest stay in the menu. */
const PINNED_PANELS = 4;

/**
 * The window's bar: where you can go, one field to find or do anything, and
 * the things used every day. With the sidebar out, the destinations and the
 * daily tools live there and the bar keeps the rest.
 */
export function TopBar({ gutter, sidebar }: { gutter: ReactNode; sidebar: boolean }) {
  const setPaletteOpen = useShell((state) => state.setPaletteOpen);
  return (
    <header className="fs-bar" data-sidebar={sidebar || undefined} data-testid="top-bar">
      {gutter}
      {!sidebar && <Link to="/studio" className="fs-bar__brand" aria-label="Faustus" title="Faustus"><BrandMark size={18} /></Link>}
      {!sidebar && (
        <nav className="fs-bar__places" aria-label={t('Main navigation')}>
          {DESTINATIONS.map((destination) => (
            <NavLink key={destination.path} to={destination.path} className="fs-bar__place" title={t(destination.label)}
              data-testid={`nav-${destination.label.toLowerCase()}`}>
              <destination.icon size={15} aria-hidden="true" />
              <span>{t(destination.label)}</span>
            </NavLink>
          ))}
        </nav>
      )}
      <button type="button" className="fs-bar__find" onClick={() => setPaletteOpen(true)} data-testid="nav-search" aria-label={t('Search or do')} title={t('Search or do')}>
        <Search size={14} aria-hidden="true" /><span>{t('Search or do')}</span><kbd>Ctrl K</kbd>
      </button>
      <div className="fs-bar__end">
        <TalkButton />
        {!sidebar && (
          <nav className="fs-bar__daily" aria-label={t('Personal')} data-testid="nav-personal">
            <AgoraNavLink />
            {toolsIn('personal').map((tool) => (
              <NavLink key={tool.path} to={tool.path} className="fs-nav__tool" title={t(tool.label)} data-testid={`nav-tool-${tool.path.slice(1)}`}>
                <tool.icon size={15} aria-hidden="true" />
                <span>{t(tool.label)}</span>
              </NavLink>
            ))}
          </nav>
        )}
        {!sidebar && <PanelsMenu />}
        <ThemeToggle />
        {!sidebar && <ApprovalBell />}
        {!sidebar && <NotificationTray side="bottom" align="end" />}
        {!sidebar && (
          <NavLink to="/settings" className="fs-nav__tool fs-bar__settings" title={t('Settings')} aria-label={t('Settings')} data-testid="nav-settings">
            <Settings2 size={15} aria-hidden="true" />
          </NavLink>
        )}
      </div>
    </header>
  );
}

/** The person's own pages: their icons on the bar, and a menu with all of them, the way to add one and to manage them. */
function PanelsMenu() {
  const panels = usePanels() ?? [];
  const navigate = useNavigate();
  return (
    <nav className="fs-bar__panels" aria-label={t('Panels')} data-testid="nav-panels">
      {panels.slice(0, PINNED_PANELS).map((panel) => {
        const Icon = panelIcon(panel.icon);
        return (
          <NavLink key={panel.id} to={`/panels/${panel.id}`} className="fs-nav__tool" title={panel.name} aria-label={panel.name} data-testid={`nav-panel-${panel.id}`}>
            <Icon size={15} aria-hidden="true" />
          </NavLink>
        );
      })}
      <Menu align="end" testId="nav-panels-menu"
        trigger={<button type="button" className="fs-nav__tool" title={t('Panels')} aria-label={t('Panels')} data-testid="nav-panels-open"><PanelsTopLeft size={15} aria-hidden="true" /></button>}
        items={[
          ...panels.map((panel) => ({ label: panel.name, icon: panelIcon(panel.icon), onSelect: () => navigate(`/panels/${panel.id}`) })),
          ...(panels.length ? [null] : []),
          { label: t('New panel'), icon: Plus, onSelect: () => navigate(newPanelDraftHref()) },
          { label: t('Manage panels'), icon: PanelsTopLeft, onSelect: () => navigate('/panels') },
        ]} />
    </nav>
  );
}
