import { useState } from 'react';
import { Button } from '../../components';
import { forgetStalled, tryStalled, useStalled, type StalledItem, type StalledOutcome } from '../../adapters/stalled';
import { locale, t, tn } from '../../i18n';
import { Link } from 'react-router';

const OUTCOME: Record<StalledOutcome, string> = {
  works: 'It works again.',
  running: 'Running it now.',
  next_attempt: 'It will be tried on the next request.',
  still_failing: 'It still fails.',
};

/**
 * Requests of apps, tasks and jobs that stopped because they kept failing the
 * same way: who, why, what to do. Shows nothing while nothing is stopped.
 */
export function StalledSection() {
  const { items, reload } = useStalled(true);
  const [said, setSaid] = useState<string | null>(null);
  if (items.length === 0) return said ? <p className="fs-vt__act fs-vt__muted">{said}</p> : null;
  return (
    <section className="fs-vt__section" data-testid="stalled">
      <h3 className="fs-vt__h">
        {t('Work that stopped')}
        <span className="fs-vt__aside">{items.length}</span>
      </h3>
      {items.map((item) => (
        <StalledRow key={item.id} item={item} onDone={(text) => { setSaid(text); reload(); }} />
      ))}
      {said && <p className="fs-vt__act fs-vt__muted">{said}</p>}
    </section>
  );
}

function StalledRow({ item, onDone }: { item: StalledItem; onDone: (said: string | null) => void }) {
  const [busy, setBusy] = useState(false);
  const act = (work: () => Promise<string | null>) => {
    setBusy(true);
    void work()
      .then(onDone)
      .catch((err: Error) => onDone(err.message))
      .finally(() => setBusy(false));
  };
  const next = item.checksItself
    ? t('Checked every minute')
    : item.retryAt
      ? t('Next try {when}', { when: new Date(item.retryAt * 1000).toLocaleTimeString(locale(), { hour: '2-digit', minute: '2-digit' }) })
      : '';
  const counts = [
    tn(item.failures, '{n} failure in a row', '{n} failures in a row'),
    item.avoided > 0 ? tn(item.avoided, '{n} run avoided', '{n} runs avoided') : '',
    next,
  ].filter(Boolean);
  return (
    <div className="fs-vt__indent" data-stalled={item.id}>
      <p title={item.request}>
        {item.sessionId ? <Link to={'/studio?s=' + encodeURIComponent(item.sessionId)}>{item.who}</Link> : item.who}: {item.reason}
      </p>
      <p className="fs-vt__muted">{item.fix}</p>
      <p className="fs-vt__muted">{counts.join(' · ')}</p>
      <p className="fs-vt__act">
        <Button variant="ghost" size="sm" label={t('Try now')} loading={busy}
          onClick={() => act(async () => t(OUTCOME[await tryStalled(item.id)]))} />
        <Button variant="ghost" size="sm" label={t('Take off the list')} disabled={busy}
          title={t('Start counting again from zero')}
          onClick={() => act(async () => { await forgetStalled(item.id); return null; })} />
      </p>
    </div>
  );
}
