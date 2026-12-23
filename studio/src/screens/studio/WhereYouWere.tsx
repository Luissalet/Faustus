import { useEffect, useRef, useState } from 'react';
import { t, tn } from '../../i18n';
import { Button } from '../../components';
import { AFTER_DAYS, Stay, TELL_EVERY_MS, askedIn, openBeside, tellPlace, whereItWas, type FoundPlace, type TurnLike } from './chatPlace';

/**
 * Notes where this conversation is left and, when it is opened after days, returns where that was. `off` for what is not
 * to be noted: a new or incognito conversation, a group, the quick window.
 */
export function useChatPlace({ sessionId, title, turns, draft, off }: { sessionId: string | null; title: string; turns: TurnLike[] | null; draft: string; off: boolean }): FoundPlace | null {
  const [found, setFound] = useState<{ id: string; place: FoundPlace; asked: number } | null>(null);
  const now = useRef({ title, turns, draft });
  useEffect(() => { now.current = { title, turns, draft }; });
  const loaded = turns !== null;
  useEffect(() => {
    setFound(null);
    if (!sessionId || off || !loaded) return;
    const asked = askedIn(now.current.turns ?? []);
    const stay = new Stay(asked);
    const away = new AbortController();
    // Asked before anything of this visit is told: that would be the last thing done.
    const known = whereItWas(sessionId, away.signal).then((place) => {
      if (place && place.days >= AFTER_DAYS && !away.signal.aborted) setFound({ id: sessionId, place, asked });
    });
    const tell = () => {
      const { title: name, turns: list, draft: unsent } = now.current;
      const told = stay.tell(name, list ?? [], unsent);
      if (told) void known.finally(() => tellPlace(sessionId, told));
    };
    const touch = () => stay.touch();
    const seen = () => { if (document.hidden) tell(); else stay.back(); };
    const kinds = ['pointerdown', 'keydown', 'wheel', 'touchstart'] as const;
    for (const kind of kinds) window.addEventListener(kind, touch, { passive: true, capture: true });
    document.addEventListener('visibilitychange', seen);
    window.addEventListener('pagehide', tell);
    const timer = window.setInterval(() => { if (!document.hidden) tell(); }, TELL_EVERY_MS);
    return () => {
      tell();
      window.clearInterval(timer);
      for (const kind of kinds) window.removeEventListener(kind, touch, { capture: true });
      document.removeEventListener('visibilitychange', seen);
      window.removeEventListener('pagehide', tell);
      window.setTimeout(() => away.abort(), 5000);
    };
  }, [sessionId, off, loaded]);
  // Once something new is asked, where it was left is no longer the news.
  return found && found.id === sessionId && askedIn(turns ?? []) === found.asked ? found.place : null;
}

/** One line under the conversation: what was asked last and when, what was left, what changed since and what was beside it. */
export function WhereYouWere({ sessionId, place }: { sessionId: string; place: FoundPlace }) {
  const [closed, setClosed] = useState(false);
  const [busy, setBusy] = useState('');
  const [failed, setFailed] = useState(false);
  if (closed) return null;
  const days = Math.round(place.days);
  const lower = (value: string) => value.charAt(0).toLowerCase() + value.slice(1);
  const upper = (value: string) => value.charAt(0).toUpperCase() + value.slice(1);
  const ago = tn(days, '{n} day ago', '{n} days ago');
  const open = async (key: string, uris: string[]) => {
    setBusy(key);
    setFailed(!(await openBeside(sessionId, uris)));
    setBusy('');
  };
  return (
    <aside className="fs-notice fs-ido" aria-label={t('Where you left it')} data-testid="studio-where-you-were">
      <p>
        <strong>{upper(place.last?.idle ? t('You were here {when}.', { when: ago }) : t('{when}: {what}.', { when: ago, what: lower(place.last?.text ?? '') }))}</strong>
        {place.left.length > 0 && ` ${t('Still to do: {what}.', { what: place.left.join('; ') })}`}
        {place.since.length > 0 && ` ${t('Since then: {what}.', { what: place.since.map((row) => (row.by ? `${row.by}, ${lower(row.text)}` : row.text)).join('; ') })}`}
        {failed && <span role="alert"> {t('It could not be opened.')}</span>}
      </p>
      <div className="fs-ido__beside">
        {place.beside.map((item) => (
          <Button key={item.uri} size="sm" variant="ghost" title={item.appName ? t('Open in {app}', { app: item.appName }) : undefined} disabled={Boolean(busy)} loading={busy === item.uri}
            onClick={() => void open(item.uri, [item.uri])} label={item.title} />
        ))}
        {place.beside.length > 1 && <Button size="sm" disabled={Boolean(busy)} loading={busy === 'all'} onClick={() => void open('all', place.beside.map((item) => item.uri))} label={t('Open them all')} />}
        <Button size="sm" variant="ghost" onClick={() => setClosed(true)} label={t('Close')} />
      </div>
    </aside>
  );
}
