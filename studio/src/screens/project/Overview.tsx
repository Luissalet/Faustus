import { useEffect, useState } from 'react';
import { Link } from 'react-router';
import { Plus } from 'lucide-react';
import { ActivityDot, Button, Skeleton } from '../../components';
import { rooms, type CoordinationRoom } from '../../adapters/coordination';
import { getObjectives, OBJECTIVE_STATUSES, objectiveClosed, projectAudit, sortObjectives, type AuditEntry, type Objectives, type Project } from '../../adapters/projects';
import type { ChatActivity, ChatSession } from '../../adapters/chat';
import { sessionActivity } from '../../shell/activity';
import { relativeTime } from '../../adapters/home';
import { useProjectSpace } from './ProjectAgora';
import { t, tn } from '../../i18n';


export function ProjectOverviewActivity({ projectId, liveChats, onOpen }: { projectId: string; liveChats: number; onOpen: () => void }) {
  const [entries, setEntries] = useState<AuditEntry[] | null>(null);
  const [error, setError] = useState('');
  useEffect(() => { let live = true; projectAudit(projectId).then((data) => { if (live) setEntries(data.slice(0, 3)); }).catch((e: Error) => { if (live) setError(e.message); }); return () => { live = false; }; }, [projectId]);
  return <section className="fs-panel" data-testid="project-overview-activity"><div className="fs-pj__card-head"><h2>{t('Recent activity')}</h2><Button size="sm" variant="ghost" label={t('Agent activity')} onClick={onOpen} /></div>
    {liveChats > 0 && <p>{t('{n} active chats', { n: liveChats })}</p>}
    {error ? <p role="alert">{error}</p> : !entries ? <Skeleton label={t('Loading the activity')} count={2} /> : !entries.length ? <p className="fs-pj__muted">{t('No agent turn has changed files in this project yet.')}</p> : <ul className="fs-project-workspace__list">{entries.map((entry, i) => <li key={i}><div><strong>{entry.request || t('Agent activity')}</strong><p>{entry.ts ? relativeTime(entry.ts) : ''}</p></div></li>)}</ul>}
  </section>;
}

export function ProjectOverviewAgora({ project, onOpen }: { project: Project; onOpen: (room?: string) => void }) {
  const { space, loading, error } = useProjectSpace(project);
  const [items, setItems] = useState<CoordinationRoom[] | null>(null);
  const [roomError, setRoomError] = useState('');
  useEffect(() => { const controller = new AbortController(); if (space) void rooms(space.id, controller.signal).then(setItems).catch((e: Error) => { if (!controller.signal.aborted) setRoomError(e.message); }); return () => controller.abort(); }, [space]);
  return <section className="fs-panel" data-testid="project-overview-agora"><div className="fs-pj__card-head"><h2>{t('Agora')}</h2><Button size="sm" variant="secondary" label={t('Open Agora')} onClick={() => onOpen()} /></div>
    {loading ? <Skeleton label={t('Loading the agora')} count={2} /> : error || roomError ? <p className="fs-pj__muted" role="alert">{error || roomError}</p> : !space ? <p className="fs-prose">{t('Open Agora to create the project space and work with its agents.')}</p> : !items ? <Skeleton label={t('Loading')} count={2} /> : <ul className="fs-project-workspace__list">{items.map((room) => <li key={room.id}>{room.kind === 'council' ? <Link className="fs-link" to={`/agora?space_id=${encodeURIComponent(space.id)}&mode=council&room=${encodeURIComponent(room.id)}`}>{room.title}</Link> : <Button variant="ghost" size="sm" label={room.title} onClick={() => onOpen(room.id)} />}</li>)}{!items.length && <li>{t('No rooms yet. Open Agora to start one.')}</li>}</ul>}
  </section>;
}

/** The latest chats of the project and the key to start another. */
export function ProjectOverviewChats({ chats, activity, archived, starting, onStart, onAll }: {
  chats: ChatSession[] | null; activity: ChatActivity; archived: boolean; starting: boolean; onStart: () => void; onAll: () => void;
}) {
  const latest = [...(chats ?? [])].sort((a, b) => String(b.lastMessageAt ?? b.createdAt ?? '').localeCompare(String(a.lastMessageAt ?? a.createdAt ?? ''))).slice(0, 6);
  return <section className="fs-panel fs-pj__card" data-testid="project-overview-chats">
    <div className="fs-pj__card-head">
      <h2>{t('Conversations')}</h2>
      <span className="fs-inline">
        {(chats?.length ?? 0) > latest.length && <Button variant="ghost" size="sm" label={t('All ({n})', { n: chats?.length ?? 0 })} onClick={onAll} />}
        <Button variant="primary" size="sm" icon={Plus} label={t('New chat')} loading={starting} disabled={archived} onClick={onStart} testId="project-start" />
      </span>
    </div>
    {!chats ? <Skeleton label={t('Loading the conversations')} count={3} height="28px" />
      : !latest.length ? <p className="fs-pj__muted">{t('No chats yet. Start one and it will stay grouped here.')}</p>
      : <div className="fs-list">{latest.map((c) => {
        const live = sessionActivity(activity, c.id);
        return <Link key={c.id} to={`/studio?s=${encodeURIComponent(c.id)}`} className="fs-row" data-testid="project-overview-chat">
          <span className="fs-row__main"><span className="fs-row__name">
            {live && <ActivityDot state={live} position={activity.queued[c.id]} detail={activity.details[c.id]} withLabel />}
            {c.name || t('Untitled')}
          </span></span>
          <span className="fs-row__end">{[tn(c.messageCount, '{n} message', '{n} messages'), relativeTime(c.lastMessageAt ?? c.createdAt)].filter(Boolean).join(' · ')}</span>
        </Link>;
      })}</div>}
  </section>;
}

/** What is left to do, the most pressing first. */
export function ProjectOverviewGoals({ projectId, onOpen }: { projectId: string; onOpen: () => void }) {
  const [data, setData] = useState<Objectives | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    getObjectives(projectId, controller.signal).then(setData)
      .catch(() => { if (!controller.signal.aborted) setData({ objectives: [], edges: [], hints: {}, log: [] }); });
    return () => controller.abort();
  }, [projectId]);
  const goals = data?.objectives.filter((o) => o.status !== 'dropped');
  const open = sortObjectives((goals ?? []).filter((o) => !objectiveClosed(o)));
  const done = (goals?.length ?? 0) - open.length;
  return <section className="fs-panel fs-pj__card" data-testid="project-overview-goals">
    <div className="fs-pj__card-head"><h2>{t('Objectives')}</h2>
      <Button variant="ghost" size="sm" label={goals?.length ? t('{done} of {n} done', { done, n: goals.length }) : t('Add one')} onClick={onOpen} testId="project-overview-goals-open" />
    </div>
    {!goals ? <Skeleton label={t('Loading')} count={2} height="28px" /> : !open.length
      ? <p className="fs-pj__muted">{goals.length ? t('Everything is done.') : t('No objectives yet.')}</p>
      : <div className="fs-list">{open.slice(0, 6).map((o) => <div key={o.id} className="fs-row fs-pj__goal" data-status={o.status}>
          <span className="fs-row__main"><span className="fs-row__name">{o.title}</span></span>
          <span className="fs-row__end">{t(OBJECTIVE_STATUSES.find((x) => x.value === o.status)?.label ?? o.status)}</span>
        </div>)}</div>}
  </section>;
}
