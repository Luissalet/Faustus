import { syncLangFromServer, t, useLang } from '../i18n';
import { clearThemeAttribute, syncThemeFromServer } from './theme';
import { applyTheme, getTheme, syncAppearanceFromServer, useAppearance } from './appearance';
import { useNavPeek, useNavSize } from './navSize';
import { flipNav, NavPeek, NavToggle, useNavCombo } from './navToggle';
import { matchesCombo } from '../adapters/settings';
import { PanelsTopLeft, Plus, Search, Settings2 } from 'lucide-react';
import { newPanelDraftHref, panelIcon, usePanels } from '../adapters/panels';
import { Suspense, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { lazyChunk, RouteErrorBoundary } from './lazyChunk';
import { BrowserRouter, Link, Navigate, NavLink, Route, Routes, useLocation } from 'react-router';
import { Skeleton } from '../components';
import { NotFound } from '../screens/NotFound';

import { StatusPulse } from './StatusPulse';
import { BrandMark } from './BrandMark';
import { NotificationTray } from './notifications-tray';
import { ApprovalBell, ApprovalInbox } from './ApprovalInbox';
import { SphereChip } from '../screens/studio/SphereChip';
import { DESTINATIONS, MOBILE_DESTINATIONS } from './routes';
import { ContextualTools } from './contextualTools';
import { toolsIn } from './toolPlacement';
import { AgoraNavLink } from '../screens/agora/AgoraNavLink';
import { ensureOverlayRoot, removeOverlayRoot } from './overlayRoot';
import { useShell } from './store';
import { usePlatform } from './platform';
import { LineNote } from './LineNote';

/* Studio is the single entry. Other destinations stay lazy route chunks. */
const loadStudio = () => import('../screens/Studio');
const StudioScreen = lazyChunk(() => loadStudio().then((m) => ({ default: m.StudioScreen })));
const ActivityScreen = lazyChunk(() => import('../screens/Activity').then((m) => ({ default: m.ActivityScreen })));
const TestUsersScreen = lazyChunk(() => import('../screens/test-users/TestUsers').then((m) => ({ default: m.TestUsersScreen })));
const DojoScreen = lazyChunk(() => import('../screens/dojo/Dojo').then((m) => ({ default: m.DojoScreen })));
const AutomationsScreen = lazyChunk(() => import('../screens/Automations').then((m) => ({ default: m.AutomationsScreen })));
const LibraryScreen = lazyChunk(() => import('../screens/Library').then((m) => ({ default: m.LibraryScreen })));
const EditorScreen = lazyChunk(() => import('../screens/library/editor/Editor').then((m) => ({ default: m.EditorScreen })));
const DocumentScreen = lazyChunk(() => import('../screens/documents/Editor').then((m) => ({ default: m.DocumentScreen })));
const ProjectScreen = lazyChunk(() => import('../screens/Project').then((m) => ({ default: m.ProjectScreen })));
const ProjectsScreen = lazyChunk(() => import('../screens/Projects').then((m) => ({ default: m.ProjectsScreen })));
const NotesScreen = lazyChunk(() => import('../screens/Notes').then((m) => ({ default: m.NotesScreen })));
const KnowledgeScreen = lazyChunk(() => import('../screens/library/Knowledge').then((m) => ({ default: m.KnowledgeScreen })));
const CalendarScreen = lazyChunk(() => import('../screens/Calendar').then((m) => ({ default: m.CalendarScreen })));
const EmailScreen = lazyChunk(() => import('../screens/email/Email').then((m) => ({ default: m.EmailScreen })));
const ResearchScreen = lazyChunk(() => import('../screens/research/Research').then((m) => ({ default: m.ResearchScreen })));
const CookbookScreen = lazyChunk(() => import('../screens/cookbook/Cookbook').then((m) => ({ default: m.CookbookScreen })));
const CompareScreen = lazyChunk(() => import('../screens/compare/Compare').then((m) => ({ default: m.CompareScreen })));
const ContextScreen = lazyChunk(() => import('../screens/Context').then((m) => ({ default: m.ContextScreen })));
const AgoraScreen = lazyChunk(() => import('../screens/Agora').then((m) => ({default: m.AgoraScreen})));
const StateMirrorScreen = lazyChunk(() => import('../screens/StateMirror').then((m) => ({ default: m.StateMirrorScreen })));
const ProceduresScreen = lazyChunk(() => import('../screens/procedures/Procedures').then((m) => ({ default: m.ProceduresScreen })));
const RecipesScreen = lazyChunk(() => import('../screens/Recipes').then((m) => ({ default: m.RecipesScreen })));
const TeachScreen = lazyChunk(() => import('../screens/Teach').then((m) => ({ default: m.TeachScreen })));
const DeliveryScreen = lazyChunk(() => import('../screens/Delivery').then((m) => ({ default: m.DeliveryScreen })));
const LoopCardsScreen = lazyChunk(() => import('../screens/LoopCards').then((m) => ({ default: m.LoopCardsScreen })));
const GoldfishScreen = lazyChunk(() => import('../screens/Goldfish').then((m) => ({ default: m.GoldfishScreen })));
const PanelsScreen = lazyChunk(() => import('../screens/Panels').then((m) => ({ default: m.PanelsScreen })));
const PanelViewScreen = lazyChunk(() => import('../screens/Panels').then((m) => ({ default: m.PanelViewScreen })));
const DeltasScreen = lazyChunk(() => import('../screens/Deltas').then((m) => ({ default: m.DeltasScreen })));
const CompletionScreen = lazyChunk(() => import('../screens/Completion').then((m) => ({ default: m.CompletionScreen })));
const SettingsScreen = lazyChunk(() => import('../screens/Settings').then((m) => ({ default: m.SettingsScreen })));
const AgentsScreen = lazyChunk(() => import('../screens/Agents').then((m) => ({ default: m.AgentsScreen })));
const SkillsScreen = lazyChunk(() => import('../screens/Skills').then((m) => ({ default: m.SkillsScreen })));
const ExtractionScreen = lazyChunk(() => import('../screens/extraction/Extraction').then((m) => ({ default: m.ExtractionScreen })));
const VisualIndexScreen = lazyChunk(() => import('../screens/visual/VisualIndex').then((m) => ({ default: m.VisualIndexScreen })));
const SourceControlScreen = lazyChunk(() => import('../screens/SourceControl').then((m) => ({ default: m.SourceControlScreen })));
const ConnectorsScreen = lazyChunk(() => import('../screens/connectors/Connectors').then((m) => ({ default: m.ConnectorsScreen })));
const WhatsAppScreen = lazyChunk(() => import('../screens/whatsapp/WhatsApp').then((m) => ({ default: m.WhatsAppScreen })));
const ProcessesScreen = lazyChunk(() => import('../screens/processes/Processes').then((m) => ({ default: m.ProcessesScreen })));
const AlternativesScreen = lazyChunk(() => import('../screens/alternatives/AlternativesScreen').then((m) => ({ default: m.AlternativesScreen })));
const WorkflowsScreen = lazyChunk(() => import('../screens/workflows/WorkflowsScreen').then((m) => ({ default: m.WorkflowsScreen })));
const CreatorScreen = lazyChunk(() => import('../screens/creator/CreatorScreen').then((m) => ({ default: m.CreatorScreen })));
const OnboardingScreen = lazyChunk(() => import('../screens/Onboarding'));
/* cmdk rides in with the first Ctrl+K, not with the page. */
const FamilyTalk = lazyChunk(() => import('./FamilyTalk'));
const CommandPalette = lazyChunk(() => import('./CommandPalette').then((m) => ({ default: m.CommandPalette })));
const Tour = lazyChunk(() => import('./Tour').then((m) => ({ default: m.Tour })));

/**
 * The rail.
 *
 * The signature motif — a line with nodes on it — carries the navigation.
 * The coral indicator is one element that slides to whichever node is
 * active, measured from the DOM rather than guessed, so it lands exactly on
 * the node in every layout: the full sidebar, the collapsed rail, and the
 * horizontal bottom bar on a phone.
 */
function Rail() {
  const setPaletteOpen = useShell(state => state.setPaletteOpen);
  const { pathname } = useLocation();
  const navRef = useRef<HTMLElement>(null);
  // Lot P-B: below 767px (or an installed PWA that narrow) the rail
  // becomes the phone's five-tab bottom bar (MOBILE_DESTINATIONS) instead
  // of the desktop's six destinations plus a separate tools/settings foot.
  const platform = usePlatform();
  const destinations = platform === 'mobile' ? MOBILE_DESTINATIONS : DESTINATIONS;
  // WP05: `/creator`'s entry only shows once the one-shot capability probe
  // confirms `creator_enabled` is on (CONTRATO.md rule 5) -- `null` while
  // that check is in flight is treated as "not yet", same as `false`, so
  // the rail never flashes the entry on and then off.
  const [indicator, setIndicator] = useState<{ x: number; y: number } | null>(null);
  const [rail, setRail] = useState<{ x: number; y: number; w: number; h: number } | null>(null);

  useLayoutEffect(() => {
    const nav = navRef.current;
    if (!nav) return;
    // The bottom tab bar (mobile) hides the rail line and the sliding
    // indicator outright (shell.css), so measuring and positioning them
    // here would be wasted work on every route change.
    if (platform === 'mobile') {
      setRail(null);
      setIndicator(null);
      return;
    }

    function centre(el: Element, navRect: DOMRect) {
      const rect = el.getBoundingClientRect();
      return {
        x: rect.left - navRect.left + rect.width / 2 + (nav?.scrollLeft ?? 0),
        y: rect.top - navRect.top + rect.height / 2 + (nav?.scrollTop ?? 0),
      };
    }

    function place() {
      if (!nav) return;
      const navRect = nav.getBoundingClientRect();
      const nodes = nav.querySelectorAll<HTMLElement>('.fs-nav__node');

      // The line runs from the first node to the last, in whichever direction
      // the layout laid them out — a column on desktop, a row on a phone.
      if (nodes.length >= 2) {
        const first = centre(nodes[0], navRect);
        const last = centre(nodes[nodes.length - 1], navRect);
        const horizontal = Math.abs(last.x - first.x) > Math.abs(last.y - first.y);
        setRail(
          horizontal
            ? { x: first.x, y: first.y - 1, w: last.x - first.x, h: 2 }
            : { x: first.x - 1, y: first.y, w: 2, h: last.y - first.y },
        );
      }

      const active = nav.querySelector<HTMLElement>('.fs-nav__item[aria-current="page"] .fs-nav__node');
      if (!active) {
        setIndicator(null);
        return;
      }
      const c = centre(active, navRect);
      setIndicator({ x: c.x - 6, y: c.y - 6 });
    }

    place();
    const observer = new ResizeObserver(place);
    observer.observe(nav);
    window.addEventListener('resize', place);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', place);
    };
  }, [pathname, platform]);

  return (
    <nav className="fs-nav" aria-label={t('Main navigation')} ref={navRef}>
      <div className="fs-nav__brand">
        <BrandMark />
        <span className="fs-nav__name"><span>Faustus</span></span>
        {platform !== 'mobile' && <NavToggle />}
      </div>

      {rail && (
        <span
          className="fs-nav__rail"
          aria-hidden="true"
          style={{ translate: `${rail.x}px ${rail.y}px`, inlineSize: rail.w, blockSize: rail.h }}
        />
      )}
      {indicator && (
        <span
          className="fs-nav__indicator"
          aria-hidden="true"
          style={{ translate: `${indicator.x}px ${indicator.y}px` }}
        />
      )}

      {destinations.map((destination) => (
        <NavLink
          key={destination.path}
          to={destination.path}
          end={destination.path === '/'}
          className="fs-nav__item"
          data-testid={`nav-${destination.label.toLowerCase()}`}
        >
          <span className="fs-nav__node">
            <destination.icon size={14} aria-hidden="true" />
          </span>
          <span className="fs-nav__label">{t(destination.label)}</span>
        </NavLink>
      ))}

      {platform === 'mobile' && <AgoraNavLink tab />}
      {platform === 'mobile' && <ApprovalBell tab />}
      {platform === 'mobile' && <button type="button" className="fs-nav__item" onClick={() => setPaletteOpen(true)} data-testid="nav-more" aria-label={t('Search and navigate')}>
        <span className="fs-nav__node"><Search size={14} aria-hidden="true" /></span><span className="fs-nav__label">{t('More')}</span>
      </button>}

      {platform !== 'mobile' && (
        // Personal tools (messages, mail, calendar, notes) are used daily, so
        // they sit in the sidebar instead of only behind Studio's menu.
        <div className="fs-nav__tools" data-testid="nav-personal">
          <div className="fs-nav__tools-head">{t('Personal')}</div>
          <AgoraNavLink />
          {toolsIn('personal').map((tool) => (
            <NavLink key={tool.path} to={tool.path} className="fs-nav__tool" title={t(tool.label)}
              data-testid={`nav-tool-${tool.path.slice(1)}`}>
              <tool.icon size={13} aria-hidden="true" />
              <span>{t(tool.label)}</span>
            </NavLink>
          ))}
        </div>
      )}

      {platform !== 'mobile' && <PanelsGroup />}

      <div className="fs-nav__spacer" />

      {platform !== 'mobile' && (
        <div className="fs-nav__foot">
          <div className="fs-nav__account"><SphereChip /></div>
          <div className="fs-nav__foot-row">
            <NavLink to="/settings" className="fs-nav__tool fs-nav__settings" data-testid="nav-settings">
              <Settings2 size={13} aria-hidden="true" />
              <span>{t('Settings')}</span>
            </NavLink>
            <ApprovalBell />
            <NotificationTray side="top" align="start" />
          </div>
          <button type="button" className="fs-nav__hint fs-nav__search" onClick={() => setPaletteOpen(true)} data-testid="nav-search" aria-label={t('Search and navigate')} title={t('Search and navigate')}><Search size={13} aria-hidden="true" /><span>{t('Search')}</span><kbd>Ctrl K</kbd></button>
        </div>
      )}
    </nav>
  );
}

/**
 * The user's own panels: icon and name, one click to open, and a "New panel" entry that
 * starts a chat with the request half written. Hidden entirely until there is something
 * to show or the list has loaded (the entry to create one is always there).
 */
function PanelsGroup() {
  const panels = usePanels();
  return (
    <div className="fs-nav__tools fs-nav__panels" data-testid="nav-panels">
      <div className="fs-nav__tools-head">{t('Panels')}</div>
      {(panels ?? []).map((panel) => {
        const Icon = panelIcon(panel.icon);
        return (
          <NavLink key={panel.id} to={`/panels/${panel.id}`} className="fs-nav__tool" title={panel.description || panel.name}
            data-testid={`nav-panel-${panel.id}`}>
            <Icon size={13} aria-hidden="true" />
            <span>{panel.name}</span>
          </NavLink>
        );
      })}
      <Link to={newPanelDraftHref()} className="fs-nav__tool" data-testid="nav-panel-new" title={t('New panel')}>
        <Plus size={13} aria-hidden="true" />
        <span>{t('New panel')}</span>
      </Link>
      <NavLink to="/panels" end className="fs-nav__tool" data-testid="nav-panels-manage" title={t('Manage panels')}>
        <PanelsTopLeft size={13} aria-hidden="true" />
        <span>{t('Manage panels')}</span>
      </NavLink>
    </div>
  );
}

/**
 * Re-mounts its child on every path change so the entrance animation runs.
 * Studio owns its own scrolling (transcript up, composer pinned), so main
 * is told which screen it holds and hands over the height.
 */
function RouteStage() {
  const { pathname, search } = useLocation();
  const editing = (pathname.startsWith('/library/edit') && /[?&](img|draft|new)=/.test(search)) || /^\/documents\/[^/]+/.test(pathname)
    // The Agora is a chat app: it owns the whole area, like Studio.
    || pathname === '/agora';
  // A project's Agora (group chat) and its board use the full width.
  const projectFull = /^\/projects\/[^/]+$/.test(pathname) && /[?&](tab=(agora|objetivos|tasks|board|requisitos)|view=agora)(&|$)/.test(search);
  const screen = pathname.startsWith('/studio') ? 'studio' : editing ? 'editor' : projectFull ? 'full' : pathname.startsWith('/activity') || pathname.startsWith('/dojo') || pathname.startsWith('/test-users') || pathname.startsWith('/email') || pathname.startsWith('/compare') || pathname.startsWith('/council') || (pathname.startsWith('/memory') && /[?&]t=provenance/.test(search)) || (pathname.startsWith('/agents') && /[?&]t=tournament/.test(search)) || pathname.startsWith('/cookbook') || pathname.startsWith('/source-control') || pathname.startsWith('/workflows') || pathname.startsWith('/creator') || pathname.startsWith('/whatsapp') || pathname.startsWith('/brain') || pathname.startsWith('/panels') ? 'wide' : undefined;
  return (
    <main className="fs-main" id="fs-main" tabIndex={-1} data-screen={screen}>
      <div className="fs-main__inner">
        {!['/studio', '/settings', '/agora'].includes(pathname) && !/^\/projects\/[^/]+$/.test(pathname) && !pathname.startsWith('/documents/') && pathname !== '/library/edit' && <ContextualTools />}
        <RouteBody key={pathname} />
      </div>
    </main>
  );
}

function LegacyAgora({mode}: {mode: string}) {
  const {search, hash} = useLocation();
  const params = new URLSearchParams(search);
  params.set('mode', mode);
  return <Navigate replace to={'/agora?' + params.toString() + hash} />;
}

export function StudioEntry() {
  const {search, hash} = useLocation();
  return <Navigate replace to={{pathname: '/studio', search, hash}} />;
}

function RouteBody() {
  return (
    <div className="fs-route">
      <RouteErrorBoundary>
      <Suspense fallback={<Skeleton label={t('Loading the screen')} count={4} height="56px" />}>
      <Routes>
        <Route path="/" element={<StudioEntry />} />
        <Route path="/studio" element={<StudioScreen />} />
        <Route path="/projects" element={<ProjectsScreen />} />
        <Route path="/projects/:projectId" element={<ProjectScreen />} />
        <Route path="/library" element={<LibraryScreen />} />
        <Route path="/library/edit" element={<EditorScreen />} />
        <Route path="/documents/:id" element={<DocumentScreen />} />
        <Route path="/activity" element={<ActivityScreen />} />
        <Route path="/dojo" element={<DojoScreen />} />
        <Route path="/test-users" element={<TestUsersScreen />} />
        <Route path="/approvals" element={<ApprovalInbox />} />
        <Route path="/automations" element={<AutomationsScreen />} />
        <Route path="/notes" element={<NotesScreen />} />
        <Route path="/brain" element={<KnowledgeScreen />} />
        <Route path="/memory" element={<KnowledgeScreen />} />
        <Route path="/calendar" element={<CalendarScreen />} />
        <Route path="/email" element={<EmailScreen />} />
        <Route path="/research" element={<ResearchScreen />} />
        <Route path="/compare" element={<CompareScreen />} />
        <Route path="/group" element={<LegacyAgora mode="groups" />} />
        <Route path="/council" element={<LegacyAgora mode="council" />} />
        <Route path="/agora" element={<AgoraScreen />} />
        <Route path="/state" element={<StateMirrorScreen />} />
        <Route path="/deltas" element={<DeltasScreen />} />
        <Route path="/procedures" element={<ProceduresScreen />} />
        <Route path="/recipes" element={<RecipesScreen />} />
        <Route path="/teach" element={<TeachScreen />} />
        <Route path="/delivery" element={<DeliveryScreen />} />
        <Route path="/loops" element={<LoopCardsScreen />} />
        <Route path="/goldfish" element={<GoldfishScreen />} />
        <Route path="/panels" element={<PanelsScreen />} />
        <Route path="/panels/:panelId" element={<PanelViewScreen />} />
        <Route path="/completion" element={<CompletionScreen />} />
        <Route path="/cookbook" element={<CookbookScreen />} />
        <Route path="/context" element={<ContextScreen />} />
        <Route path="/settings" element={<SettingsScreen />} />
        <Route path="/agents" element={<AgentsScreen />} />
        <Route path="/skills" element={<SkillsScreen />} />
        <Route path="/extraction" element={<ExtractionScreen />} />
        <Route path="/visual-index" element={<VisualIndexScreen />} />
        <Route path="/source-control" element={<SourceControlScreen />} />
        <Route path="/connectors" element={<ConnectorsScreen />} />
        <Route path="/whatsapp" element={<WhatsAppScreen />} />
        <Route path="/processes" element={<ProcessesScreen />} />
        <Route path="/alternatives" element={<AlternativesScreen />} />
        <Route path="/workflows" element={<WorkflowsScreen />} />
        <Route path="/creator" element={<CreatorScreen />} />
        <Route path="/setup" element={<OnboardingScreen />} />
        {/*
          Two paths the interface Studio replaced used to own, and that are
          sitting in people's bookmarks and in the server's route whitelist.
          They keep working, as the screen that took the job over.
        */}
        <Route path="/tasks" element={<Navigate to="/automations" replace />} />
        <Route path="/gallery" element={<Navigate to="/library?type=imagen" replace />} />
        <Route path="*" element={<NotFound />} />
      </Routes>
      </Suspense>
      </RouteErrorBoundary>
    </div>
  );
}

export function AppShell() {
  const setPaletteOpen = useShell((state) => state.setPaletteOpen);
  const paletteOpen = useShell((state) => state.paletteOpen);
  const talkOpen = useShell((state) => state.talkOpen);
  const setTalkOpen = useShell((state) => state.setTalkOpen);
  const talkCombo = useNavCombo('talk_apps');
  const [paletteLoaded, setPaletteLoaded] = useState(false);
  useEffect(() => {
    if (paletteOpen) setPaletteLoaded(true);
  }, [paletteOpen]);

  useEffect(() => {
    // Warm the Studio chunk once the shell has painted (it is the screen
    // almost every visit ends up in); a route hit before that just awaits
    // the same import.
    const idle = (window as Window & { requestIdleCallback?: (cb: () => void) => number }).requestIdleCallback;
    if (idle) idle(() => void loadStudio());
    else window.setTimeout(() => void loadStudio(), 300);
  }, []);

  // Re-key the whole tree when the language changes: static labels are read
  // at render, so a fresh mount is the honest way to refresh every one.
  const lang = useLang();
  const nav = useNavSize();
  const { theme } = useAppearance();
  const platform = usePlatform();
  // The phone's tab bar is the only way around there; it is never put away.
  const navMode = platform === 'mobile' && nav.mode === 'hidden' ? 'rail' : nav.mode;
  const navCombo = useNavCombo();
  const peek = useNavPeek();
  useEffect(() => {
    void syncLangFromServer();
    void syncThemeFromServer();
    void syncAppearanceFromServer();
    return () => clearThemeAttribute();
  }, []);
  // The root and the overlay root carry the palette source; the effect
  // canvas lives inside the root. Both are recreated when the tree re-keys.
  useEffect(() => {
    applyTheme(getTheme());
  }, [lang, theme]);

  useEffect(() => {
    document.documentElement.setAttribute('data-studio-shell', 'on');
    ensureOverlayRoot();
    return () => {
      document.documentElement.removeAttribute('data-studio-shell');
      removeOverlayRoot();
    };
  }, []);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setPaletteOpen(true);
      }
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [setPaletteOpen]);

  // So does talking to the apps.
  useEffect(() => {
    if (!talkCombo) return;
    function onKey(event: KeyboardEvent) {
      if (event.defaultPrevented || !matchesCombo(event, talkCombo)) return;
      event.preventDefault();
      setTalkOpen(true);
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [talkCombo, setTalkOpen]);

  // The sidebar's shortcut works on every screen. Studio's own listener takes
  // the key first while a conversation is open (it stops what it knows at the
  // window), so the sidebar never moves twice for one press.
  useEffect(() => {
    if (platform === 'mobile' || !navCombo) return;
    function onKey(event: KeyboardEvent) {
      if (event.defaultPrevented || !matchesCombo(event, navCombo)) return;
      event.preventDefault();
      flipNav();
    }
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [navCombo, platform]);

  return (
    <BrowserRouter>
      <div className="fs-app fs-shell" data-testid="studio-shell" key={lang} data-nav={navMode} data-peek={(navMode === 'hidden' && peek) || undefined} data-theme-source={theme.name !== 'studio' && theme.colors ? 'faustus' : undefined} data-resizing={nav.resizing || undefined} style={nav.style}>
        <StatusPulse />
        <a className="fs-skip-link" href="#fs-main">
          {t('Skip to content')}
        </a>
        <div className="fs-aurora" aria-hidden="true">
          <span />
          <span />
          <span />
        </div>
        <Rail />
        {/* Outside the nav on purpose: the nav clips its overflow, and the
            handle straddles its edge. */}
        <div
          className="fs-nav__resize"
          role="separator"
          aria-orientation="vertical"
          aria-label={t('Sidebar width')}
          aria-valuenow={nav.mode === 'rail' ? 0 : 1}
          title={t('Drag to resize; squeeze to collapse; double-click to reset')}
          tabIndex={0}
          {...nav.handle}
        />
        {/* Where the sidebar was: just the way back to it. */}
        {navMode === 'hidden' && (
          <div className="fs-nav-gutter" data-testid="nav-gutter">
            <NavToggle />
          </div>
        )}
        {navMode === 'hidden' && <NavPeek />}
        <RouteStage />
        <LineNote />
        {talkOpen && <Suspense fallback={null}><FamilyTalk /></Suspense>}
        {paletteLoaded && (
          <Suspense fallback={null}>
            <CommandPalette />
          </Suspense>
        )}
        {platform !== 'mobile' && (
          <Suspense fallback={null}>
            <Tour />
          </Suspense>
        )}
      </div>
    </BrowserRouter>
  );
}
