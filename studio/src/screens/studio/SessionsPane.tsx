import { Archive, ArchiveRestore, CheckSquare, ChevronRight, Download, ListFilter, MoreHorizontal, Plus, Sparkles, Star, Trash2, Users, X } from 'lucide-react';
import { Suspense, memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { lazyChunk } from '../../shell/lazyChunk';
import { Link } from 'react-router';
import { ActivityDot, Button, IconButton, QuickMenu, Skeleton } from '../../components';
import { sessionActivity, useChatActivity, type SessionActivity } from '../../shell/activity';
import type { ChatActivity, ChatSession, SessionOrigins } from '../../adapters/chat';
import { listSessions, mergeForkParents, sessionOrigins } from '../../adapters/chat';
import { parseStamp, relativeTime } from '../../adapters/home';
import { isGroupSessionName, stripGroupPrefix } from '../../adapters/group';
import {
  archiveSession,
  autoSortSessions,
  bulkDeleteSessions,
  downloadExportZip,
  listArchivedSessions,
  unarchiveSession,
  type ArchivedSession,
} from '../../adapters/sessions';
import { getParentsMap, indentSessions } from '../../adapters/sideThreads';
import { t, tn } from '../../i18n';
import { byDay, shortWhen } from '../../lib/days';
import { columnEdge } from '../../lib/edge';
import { appName, appTone } from './steps';

const SessionDialog = lazyChunk(() => import('./SessionDialog'));

export type SortMode = 'active' | 'created' | 'name' | 'group' | 'hoard';
const SORT_KEY = 'odysseus-session-sort'; // shared with the previous interface

export function readSortMode(): SortMode {
  try {
    const v = localStorage.getItem(SORT_KEY)?.replace(/^"|"$/g, '');
    return v === 'created' || v === 'name' || v === 'group' || v === 'hoard' ? v : 'active';
  } catch {
    return 'active';
  }
}

const SORT_LABELS: Record<SortMode, string> = {
  active: 'Last activity',
  created: 'Creation date',
  name: 'Name',
  group: 'By folder',
  hoard: 'By Hoard',
};

export interface SessionsPaneProps {
  sessions: ChatSession[] | null;
  currentId: string | null;
  filter: string;
  setFilter: (value: string) => void;
  searchRef: React.RefObject<HTMLInputElement | null>;
  onOpen: (id: string | null) => void;
  /** After any change, so the list re-reads from the server. */
  onChanged: () => void;
  onNotice: (text: string, tone?: 'info' | 'warning' | 'danger') => void;
}

function sortSessions(list: ChatSession[], mode: SortMode): ChatSession[] {
  const out = list.slice();
  if (mode === 'name') out.sort((a, b) => a.name.localeCompare(b.name, 'es'));
  else if (mode === 'created') out.sort((a, b) => (b.createdAt ?? '').localeCompare(a.createdAt ?? ''));
  else out.sort((a, b) => (b.lastMessageAt ?? b.createdAt ?? '').localeCompare(a.lastMessageAt ?? a.createdAt ?? ''));
  // Favourites float, like the previous sidebar.
  return out.sort((a, b) => Number(b.isImportant) - Number(a.isImportant));
}

const stampOf = (s: ChatSession, sort: SortMode) => parseStamp((sort === 'created' ? s.createdAt : s.lastMessageAt ?? s.createdAt) ?? '');

interface RowProps {
  s: ChatSession; depth: number; current: boolean; selecting: boolean; selected: boolean; when: string;
  live: SessionActivity | null; queuePos?: number; liveDetail?: ChatActivity['details'][string];
  onToggle: (id: string) => void; onOpen: (id: string) => void; onMenu: (s: ChatSession) => void;
}

/** One line: its name and when. The model, the folder and the exact time are in the tooltip. */
function Row({ s, depth, current, selecting, selected, when, live, queuePos, liveDetail, onToggle, onOpen, onMenu }: RowProps) {
  const name = isGroupSessionName(s.name) ? stripGroupPrefix(s.name) : s.name;
  const about = [name, s.folder, s.model.split('/').pop(), relativeTime(s.lastMessageAt)].filter(Boolean).join('\n');
  return (
    <div className="fs-studio__session-row" role="listitem" data-selected={selected || undefined} data-selecting={selecting || undefined}>
      {selecting && (
        <input type="checkbox" className="fs-studio__session-check" checked={selected} onChange={() => onToggle(s.id)} aria-label={t('Select {name}', { name: s.name })} />
      )}
      <Link
        to={`/studio?s=${encodeURIComponent(s.id)}`}
        className="fs-studio__session"
        style={depth ? { ['--depth' as string]: depth } : undefined}
        aria-current={current ? 'page' : undefined}
        title={about}
        data-testid="studio-session"
        onClick={(event) => {
          event.preventDefault();
          if (selecting) onToggle(s.id);
          else onOpen(s.id);
        }}
      >
        {s.hoardOrigin && <img className="fs-studio__hoard-icon" src={`/api/hoard-copilot/apps/${encodeURIComponent(s.hoardOrigin.app_id)}/icon`} alt={s.hoardOrigin.app_name || s.hoardOrigin.app_id} width="14" height="14" onError={(event) => { event.currentTarget.hidden = true; }} />}
        {live && <ActivityDot state={live} position={queuePos} detail={liveDetail} />}
        {s.isImportant && <Star size={11} aria-label={t('Favourite')} className="fs-studio__star" />}
        {isGroupSessionName(s.name) && <Users size={12} aria-label={t('Group chat')} />}
        <span className="fs-studio__session-name">{name}</span>
        <span className="fs-studio__when">{when}</span>
      </Link>
      {!selecting && <IconButton icon={MoreHorizontal} label={t('Actions for {name}', { name: s.name })} size="sm" onClick={() => onMenu(s)} testId="session-menu" />}
    </div>
  );
}

function ArchivedList({ onOpen, onChanged, onNotice, onBack }: { onOpen: (id: string) => void; onChanged: () => void; onNotice: SessionsPaneProps['onNotice']; onBack: () => void }) {
  const [items, setItems] = useState<ArchivedSession[] | null>(null);
  const [q, setQ] = useState('');
  useEffect(() => {
    const timer = window.setTimeout(() => {
      listArchivedSessions(q)
        .then((r) => setItems(r.sessions))
        .catch(() => onNotice(t('Could not read the archived ones.'), 'danger'));
    }, 150);
    return () => window.clearTimeout(timer);
  }, [q, onNotice]);
  return (
    <>
      <div className="fs-studio__sessions-head">
        <input className="fs-field" type="search" value={q} placeholder={t('Search archived…')} aria-label={t('Search archived')} onChange={(e) => setQ(e.target.value)} />
        <IconButton icon={X} label={t('Back to the conversations')} size="sm" onClick={onBack} />
      </div>
      <div className="fs-studio__list" role="list">
        {!items && <Skeleton label={t('Loading archived')} count={5} height="44px" />}
        {items?.map((s) => (
          <div key={s.id} className="fs-studio__session-row" role="listitem">
            <button type="button" className="fs-studio__session" onClick={() => onOpen(s.id)}
              title={[s.name, s.model || t('no model'), tn(s.messageCount, '{n} message', '{n} messages')].join('\n')}>
              <span className="fs-studio__session-name">{s.name}</span>
              <span className="fs-studio__when">{shortWhen(parseStamp(s.lastMessageAt ?? ''))}</span>
            </button>
            <IconButton
              icon={ArchiveRestore}
              label={t('Recover {name}', { name: s.name })}
              size="sm"
              onClick={() => {
                unarchiveSession(s.id)
                  .then(() => {
                    setItems((list) => list?.filter((x) => x.id !== s.id) ?? null);
                    onChanged();
                    onNotice(t('Conversation recovered.'));
                  })
                  .catch(() => onNotice(t('Could not recover it.'), 'danger'));
              }}
            />
          </div>
        ))}
        {items && items.length === 0 && <p className="fs-studio__hint">{q ? t('No archived conversations with that name.') : t('No archived conversations.')}</p>}
      </div>
    </>
  );
}

/** The app's own name for a group: «Hermes», or what a scheduled task or a job is called here. */
function originName(kind: string, name: string): string {
  if (kind === 'app' || (name && kind !== 'schedule')) return appName(name);
  return kind === 'schedule' ? t('Scheduled tasks') : kind === 'workflow' ? t('Workflows') : t('Background work');
}

const APPS_KEY = 'faustus_studio_app_chats';

/**
 * What apps, scheduled tasks and jobs opened by themselves: one folded line
 * with how many, then one per app, and only then their conversations, asked
 * for when somebody looks. They never mix with the person's.
 */
function MachineChats({ needle, drawRows, version }: { needle: string; drawRows: (list: ChatSession[]) => React.ReactNode; version: unknown }) {
  const [origins, setOrigins] = useState<SessionOrigins | null>(null);
  const [open, setOpen] = useState(() => { try { return localStorage.getItem(APPS_KEY) === '1'; } catch { return false; } });
  const [app, setApp] = useState<string | null>(null);
  const [rows, setRows] = useState<Record<string, ChatSession[]>>({});
  useEffect(() => {
    const controller = new AbortController();
    sessionOrigins(controller.signal).then(setOrigins).catch(() => undefined);
    return () => controller.abort();
  }, [version]);
  const keyOf = (g: { kind: string; name: string }) => `${g.kind}:${g.name}`;
  const load = useCallback((key: string, name: string) => {
    listSessions(undefined, { origin: 'apps', app: name || undefined }).then((list) => {
      const [kind] = key.split(':');
      setRows((all) => ({ ...all, [key]: list.filter((s) => s.origin?.kind === kind) }));
    }).catch(() => undefined);
  }, []);
  const group = origins?.by_app.find((g) => keyOf(g) === app);
  useEffect(() => { if (app && group) load(app, group.name); }, [app, group, load]);
  // A search looks here too: every machine's list, once, while there is something typed.
  useEffect(() => {
    if (!needle || !origins?.apps || rows.all) return;
    listSessions(undefined, { origin: 'apps' }).then((list) => setRows((all) => ({ ...all, all: list }))).catch(() => undefined);
  }, [needle, origins?.apps, rows.all]);
  const found = useMemo(() => needle ? (rows.all ?? []).filter((s) => `${s.name} ${s.origin?.name ?? ''} ${s.origin?.label ?? ''}`.toLowerCase().includes(needle)) : [], [rows.all, needle]);
  if (!origins?.apps) return null;
  const toggle = () => { setOpen(!open); try { localStorage.setItem(APPS_KEY, open ? '0' : '1'); } catch { /* private mode */ } };
  if (needle) return found.length ? (
    <section className="fs-studio__day" data-testid="sessions-machine-found">
      <h3><span className="fs-crece">{t('Opened by apps')}</span>{found.length}</h3>
      {drawRows(found.slice(0, 60))}
    </section>
  ) : null;
  return (
    <section className="fs-studio__day" data-testid="sessions-machine">
      <button type="button" className="fs-studio__fold" aria-expanded={open} onClick={toggle} data-testid="sessions-machine-toggle">
        <ChevronRight size={13} aria-hidden="true" />
        <span>{t('Opened by apps')}</span>
        <small>{origins.apps}</small>
      </button>
      {open && origins.by_app.map((g) => {
        const key = keyOf(g);
        const shown = app === key;
        return (
          <div key={key} className="fs-studio__app">
            <button type="button" className="fs-studio__fold" aria-expanded={shown} onClick={() => setApp(shown ? null : key)}>
              <ChevronRight size={13} aria-hidden="true" />
              {g.kind === 'app' && <i className="fs-canal" style={{ background: appTone(g.name) }} aria-hidden="true" />}
              <span>{originName(g.kind, g.name)}</span>
              <small>{g.count}</small>
            </button>
            {shown && (rows[key] ? drawRows(rows[key].slice(0, 80)) : <Skeleton label={t('Loading conversations')} count={3} height="20px" />)}
            {shown && (rows[key]?.length ?? 0) > 80 && <Link className="fs-studio__fold" to={`/library?type=chats&origin=${encodeURIComponent(g.name || g.kind)}`}><span>{t('See all in the library')}</span></Link>}
          </div>
        );
      })}
          </section>
  );
}

/** How many rows are drawn at first and each time the end comes into view. */
const PAGE = 120;

/** The conversations column: search, sort, folders, bulk selection, the
 *  archive, and a "…" per row. */
export const SessionsPane = memo(function SessionsPane({ sessions, currentId, filter, setFilter, searchRef, onOpen, onChanged, onNotice }: SessionsPaneProps) {
  const [target, setTarget] = useState<ChatSession | null>(null);
  const [sort, setSort] = useState<SortMode>(readSortMode);
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [archive, setArchive] = useState(false);
  const [openFolders, setOpenFolders] = useState<Record<string, boolean>>({});
  const [limit, setLimit] = useState(PAGE);
  const edge = useMemo(() => columnEdge('--fs-list-w', 'faustus_studio_list_w', { min: 188, max: 420, normal: 232 }), []);
  useEffect(() => edge.restore(), [edge]);
  const [confirmBulk, setConfirmBulk] = useState(false);
  const [tidying, setTidying] = useState(false);
  const [hoardFilter, setHoardFilter] = useState('');
  const hoards = useMemo(() => {
    const names = new Map<string, string>();
    for (const session of sessions || []) {
      const origin = session.hoardOrigin;
      if (origin && (!names.has(origin.app_id) || names.get(origin.app_id) === origin.app_id)) names.set(origin.app_id, origin.app_name || origin.app_id);
    }
    return Array.from(names.entries()).sort((a, b) => a[1].localeCompare(b[1]));
  }, [sessions]);
  // What is running right now, so a conversation you walked away from still
  // says so from the list (src/agent_runs.py keeps the turn going).
  const activity: ChatActivity = useChatActivity();
  // B5 (CONTRATO_EXCURSOS.md): "pide getParentsMap() una vez" — fetched once
  // per mount of this pane, never blocking the list itself (a failed fetch
  // just leaves every row at depth 0, "la lista se pinta como hoy").
  const [parents, setParents] = useState<Record<string, string>>({});
  useEffect(() => {
    let alive = true;
    getParentsMap()
      .then((r) => {
        if (alive) setParents(r.parents);
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    try {
      localStorage.setItem(SORT_KEY, sort);
    } catch {
      /* private mode */
    }
  }, [sort]);

  useEffect(() => {
    if (!selecting) {
      setSelected(new Set());
      setConfirmBulk(false);
    }
  }, [selecting]);

  const needle = filter.trim().toLowerCase();
  const visible = useMemo(() => {
    // What a machine opened has its own list below; the one on screen is shown there, open or not.
    const own = (sessions || []).filter((s) => !s.origin);
    const originFiltered = hoardFilter ? own.filter(s => s.hoardOrigin?.app_id === hoardFilter) : own;
    const base = needle ? originFiltered.filter((s) => `${s.name} ${s.model} ${s.folder ?? ''} ${s.hoardOrigin?.app_name || s.hoardOrigin?.app_id || ''}`.toLowerCase().includes(needle)) : originFiltered;
    return sortSessions(base, sort);
  }, [sessions, needle, sort, hoardFilter]);

  const groups = useMemo(() => {
    if (sort !== 'group' && sort !== 'hoard') return null;
    const map = new Map<string, ChatSession[]>();
    for (const s of visible) {
      const key = sort === 'hoard' ? (s.hoardOrigin?.app_id || '') : (s.folder || '');
      if (!map.has(key)) map.set(key, []);
      map.get(key)?.push(s);
    }
    const names = Array.from(map.keys()).sort((a, b) => (a === '' ? 1 : b === '' ? -1 : a.localeCompare(b, 'es')));
    return names.map((key) => ({ key, name: sort === 'hoard' ? (hoards.find(([id]) => id === key)?.[1] || key) : key, items: map.get(key) ?? [] }));
  }, [visible, sort, hoards]);

  // Yours by day, with the favourites on top; by name there are no days.
  const days = useMemo(() => {
    if (groups || sort === 'name') return null;
    const starred = visible.filter((s) => s.isImportant);
    const rest = byDay(visible.filter((s) => !s.isImportant), (s) => stampOf(s, sort));
    return starred.length ? [{ key: 'starred', label: t('Favourites'), items: starred }, ...rest] : rest;
  }, [visible, groups, sort]);
  useEffect(() => setLimit(PAGE), [needle, sort, hoardFilter]);
  const more = useRef<HTMLDivElement>(null);
  const total = visible.length;
  useEffect(() => {
    const el = more.current;
    if (!el || typeof IntersectionObserver === 'undefined') return;
    const seen = new IntersectionObserver((entries) => { if (entries.some((e) => e.isIntersecting)) setLimit((n) => n + PAGE); }, { rootMargin: '400px' });
    seen.observe(el);
    return () => seen.disconnect();
  }, [limit, total, groups]);

  const toggle = (id: string) =>
    setSelected((set) => {
      const next = new Set(set);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const bulk = async (what: 'archive' | 'delete') => {
    const ids = Array.from(selected);
    if (!ids.length) return;
    try {
      if (what === 'archive') {
        await Promise.all(ids.map((id) => archiveSession(id)));
        onNotice(tn(ids.length, '{n} conversation archived.', '{n} conversations archived.'));
      } else {
        const n = await bulkDeleteSessions(ids);
        onNotice(tn(n, '{n} conversation deleted.', '{n} conversations deleted.'));
        if (currentId && ids.includes(currentId)) onOpen(null);
      }
      setSelecting(false);
      onChanged();
    } catch (e) {
      onNotice(t('It could not be done: {why}', { why: (e as Error).message }), 'danger');
    }
  };

  const tidy = async (withAi: boolean) => {
    setTidying(true);
    try {
      const r = await autoSortSessions(!withAi);
      const bits = [
        r.deletedEmpty ? t('{n} empty deleted', { n: r.deletedEmpty }) : '',
        r.deletedThrowaway ? t('{n} throwaway deleted', { n: r.deletedThrowaway }) : '',
        r.updated ? t('{n} filed into {f} folders', { n: r.updated, f: r.folders.length }) : '',
      ].filter(Boolean);
      onNotice(r.status === 'skipped' ? (r.reason ?? t('There was nothing to tidy.')) : bits.length ? bits.join(' · ') : t('Nothing to tidy.'));
      if (withAi && r.updated) setSort('group');
      onChanged();
    } catch (e) {
      onNotice(`${t('Could not tidy')}: ${(e as Error).message}`, 'danger');
    } finally {
      setTidying(false);
    }
  };

  if (archive) {
    return (
      <aside className="fs-studio__sessions" aria-label={t('Archived conversations')}>
        <ArchivedList onOpen={(id) => onOpen(id)} onChanged={onChanged} onNotice={onNotice} onBack={() => setArchive(false)} />
      </aside>
    );
  }

  const renderRows = (list: ChatSession[]) =>
    indentSessions(list, mergeForkParents(list, parents)).map(({ item: s, depth }) => (
      <Row key={s.id} s={s} depth={depth} current={s.id === currentId} selecting={selecting} selected={selected.has(s.id)} when={shortWhen(stampOf(s, sort))} live={sessionActivity(activity, s.id)} queuePos={activity.queued[s.id]} liveDetail={activity.details[s.id]} onToggle={toggle} onOpen={onOpen} onMenu={setTarget} />
    ));

  // Up and down walk the list without leaving the keyboard.
  const walk = (event: React.KeyboardEvent<HTMLElement>) => {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const rows = [...event.currentTarget.querySelectorAll<HTMLElement>('.fs-studio__session, .fs-studio__fold')];
    const at = rows.indexOf(document.activeElement as HTMLElement);
    const next = rows[at + (event.key === 'ArrowDown' ? 1 : -1)];
    if (!next) return;
    event.preventDefault();
    next.focus();
  };

  let drawn = 0;
  const upTo = (items: ChatSession[]) => {
    const part = items.slice(0, Math.max(0, limit - drawn));
    drawn += part.length;
    return part;
  };

  return (
    <aside className="fs-studio__sessions" aria-label={t('Conversations')}>
      <div className="fs-studio__sessions-head">
        <input
          ref={searchRef}
          className="fs-field"
          type="search"
          value={filter}
          placeholder={t('Filter#verb')}
          aria-label={t('Search conversations')}
          onChange={(event) => setFilter(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Escape' && filter) { event.preventDefault(); event.stopPropagation(); setFilter(''); }
            if (event.key === 'ArrowDown') { event.preventDefault(); event.currentTarget.closest('aside')?.querySelector<HTMLElement>('.fs-studio__session')?.focus(); }
          }}
          data-testid="studio-search"
        />
        <span className="fs-studio__sessions-tools">
          <QuickMenu
            label={t('Sort and organise')}
            icon={ListFilter}
            testId="sessions-menu"
            items={[
              ...(Object.keys(SORT_LABELS) as SortMode[]).map((m) => ({ label: `${m === sort ? '✓ ' : ''}${t(SORT_LABELS[m])}`, onSelect: () => setSort(m) })),
              null,
              { label: selecting ? t('Leave selection') : t('Select several'), icon: CheckSquare, onSelect: () => setSelecting((v) => !v) },
              { label: t('Archived…'), icon: Archive, onSelect: () => setArchive(true) },
              { label: t('Sort into folders with AI'), icon: Sparkles, onSelect: () => void tidy(true) },
              { label: t('Clean up empty ones (no AI)'), icon: Trash2, onSelect: () => void tidy(false) },
            ]}
          />
          <IconButton icon={Plus} variant="secondary" label={t('New conversation')} size="sm" onClick={() => onOpen(null)} />
        </span>
      </div>

      {hoards.length > 0 && <label className="fs-studio__hoard-filter">
        <span>{t('Hoard')}</span>
        <select aria-label={t('Filter by Hoard')} value={hoardFilter} onChange={event => setHoardFilter(event.target.value)}>
          <option value="">{t('All Hoards')}</option>
          {hoards.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select>
      </label>}

      {selecting && (
        <div className="fs-studio__bulk" data-testid="session-bulk">
          <span>{tn(selected.size, '{n} selected', '{n} selected#')}</span>
          <button type="button" className="fs-link" onClick={() => setSelected(new Set(visible.map((s) => s.id)))}>
            {t('all')}
          </button>
          <span className="fs-studio__bulk-actions">
            <Button
              size="sm"
              icon={Download}
              label="Zip"
              disabled={selected.size === 0}
              title={t('Export the selected ones as a zip (markdown)')}
              onClick={() => {
                // A link cannot see "too many at once": fetch it so the
                // server's refusal is a message and not a blank tab.
                void downloadExportZip('md', { ids: Array.from(selected) }).catch((e: Error) =>
                  onNotice(`${t('Could not export')}: ${e.message}`, 'danger'),
                );
              }}
            />
            <Button size="sm" icon={Archive} label={t('Archive')} disabled={selected.size === 0} onClick={() => void bulk('archive')} />
            {confirmBulk ? (
              <Button size="sm" variant="danger-solid" icon={Trash2} label={t('Delete {n}', { n: selected.size })} onClick={() => void bulk('delete')} />
            ) : (
              <Button size="sm" variant="danger" icon={Trash2} label={t('Delete')} disabled={selected.size === 0} onClick={() => setConfirmBulk(true)} />
            )}
            <IconButton icon={X} label={t('Leave selection')} size="sm" onClick={() => setSelecting(false)} />
          </span>
        </div>
      )}
      {tidying && <p className="fs-studio__hint">{t('Tidying…')}</p>}

      <div className="fs-studio__list" role="list" onKeyDown={walk}>
        {!sessions && <Skeleton label={t('Loading conversations')} count={6} height="20px" />}
        {groups
          ? groups.map((g) => {
              const open = openFolders[g.name] ?? true;
              return (
                <section key={g.key || '__none'} className="fs-studio__day" data-open={open || undefined}>
                  <button type="button" className="fs-studio__fold" onClick={() => setOpenFolders((o) => ({ ...o, [g.name]: !open }))} aria-expanded={open}>
                    <ChevronRight size={13} aria-hidden="true" />
                    <span>{g.name || t(sort === 'hoard' ? 'Faustus conversations' : 'No folder')}</span>
                    <small>{g.items.length}</small>
                  </button>
                  {open && renderRows(upTo(g.items))}
                </section>
              );
            })
          : days
            ? days.map((day) => {
                const part = upTo(day.items);
                return part.length > 0 && (
                  <section key={day.key} className="fs-studio__day">
                    <h3>{day.label}</h3>
                    {renderRows(part)}
                  </section>
                );
              })
            : <section className="fs-studio__day">{renderRows(upTo(visible))}</section>}
        {total > limit && <div ref={more} className="fs-studio__hint">{t('{n} more', { n: total - limit })}</div>}
        {sessions && !needle && total === 0 && <p className="fs-studio__hint">{t('No conversations yet. You start the first one below.')}</p>}
        {sessions && needle && total === 0 && <p className="fs-studio__hint">{t('No conversation has that name.')}</p>}
        {!hoardFilter && !selecting && <MachineChats needle={needle} drawRows={renderRows} version={sessions} />}
      </div>
      <div className="fs-studio__list-grip" role="separator" aria-orientation="vertical" aria-label={t('Conversation list width')} tabIndex={0}
        onPointerDown={edge.onPointerDown} onDoubleClick={edge.onDoubleClick} onKeyDown={edge.onKeyDown} />

      {target && (
        <Suspense fallback={null}>
          <SessionDialog
            target={target}
            currentId={currentId}
            folders={Array.from(new Set((sessions ?? []).map((s) => s.folder).filter((f): f is string => Boolean(f)))).sort()}
            onClose={() => setTarget(null)}
            onOpen={onOpen}
            onChanged={onChanged}
            onNotice={onNotice}
          />
        </Suspense>
      )}
    </aside>
  );
});
