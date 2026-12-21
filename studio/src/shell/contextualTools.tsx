import { Link, NavLink, useLocation, useParams } from 'react-router';
import { useCreatorAvailable } from '../adapters/creator';
import { t } from '../i18n';
import { CONTEXT_LABELS, toolContext, toolHref, toolsIn, type ToolContext } from './toolPlacement';

const PARENTS: Record<ToolContext, { path: string; label: string }> = {
  chat: { path: '/studio', label: 'Studio' }, project: { path: '/projects', label: 'Projects' },
  library: { path: '/library', label: 'Library' }, automations: { path: '/automations', label: 'Automations' },
  activity: { path: '/activity', label: 'Activity' }, connections: { path: '/connectors', label: 'Hoards' },
  personal: { path: '/studio', label: 'Studio' },
};

/**
 * Everything that belongs to the place you are in, in sight: the place and
 * its tools as one strip of tabs, the same on the parent and on each tool,
 * so none of them hides behind a menu and coming back is one press.
 */
export function ContextualTools({ context: explicitContext, projectId: explicitProject, sessionId }: {
  context?: ToolContext; projectId?: string | null; sessionId?: string | null;
}) {
  const { pathname, search } = useLocation();
  const params = useParams();
  const creatorAvailable = useCreatorAvailable();
  const context = explicitContext ?? toolContext(pathname);
  const projectId = explicitProject ?? params.projectId ?? new URLSearchParams(search).get('project');
  // Memory and Brain are the two halves of Knowledge, so from them one goes back to it and not to the shelves.
  const parent = context === 'project' && projectId ? { path: `/projects/${encodeURIComponent(projectId)}`, label: 'Project' }
    : pathname === '/brain' || pathname === '/memory' ? { path: '/library?type=knowledge', label: 'Library' } : PARENTS[context];
  const tools = toolsIn(context, creatorAvailable === true).filter((tool) => tool.path !== parent.path);
  // Mail, calendar, notes and messages are already on the bar, one press away from anywhere.
  if (context === 'personal' && !explicitContext) return null;
  return (
    <nav className="fs-context-tools" aria-label={t(CONTEXT_LABELS[context])} data-testid={`context-tools-${context}`}>
      <Link to={parent.path} aria-current={pathname === parent.path ? 'page' : undefined} className="fs-context-tools__tab">{t(parent.label)}</Link>
      {tools.map((tool) => (
        <NavLink key={tool.path} to={toolHref(tool.path, projectId, sessionId)} className="fs-context-tools__tab"
          data-testid={`context-tool-${tool.path.slice(1)}`}>
          {t(tool.path === '/research' ? 'Research reports' : tool.path === '/brain' ? 'Knowledge' : tool.label)}
        </NavLink>
      ))}
    </nav>
  );
}
