import { useEffect, useState } from 'react';
import { listMailCallers, setMailCaller, type MailCaller } from '../../adapters/email';
import { Skeleton } from '../../components';
import { t } from '../../i18n';
import { Toggle } from './fields';

export function MailAppsSection({ say }: { say: (message: string) => void }) {
  const [apps, setApps] = useState<MailCaller[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    listMailCallers(controller.signal).then(setApps).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, []);

  const toggle = async (app: MailCaller, enabled: boolean) => {
    setSaving(true);
    try {
      setApps(await setMailCaller(app.id, enabled));
    } catch {
      say(t('Could not update mail access for {app}.', { app: app.name }));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="fs-set__card" aria-labelledby="mail-apps-heading">
      <h2 id="mail-apps-heading" className="fs-set__card-title">{t('Apps that can read and send')}</h2>
      <p className="fs-prose">{t('Apps use their existing sphere permissions. Changes here take effect immediately.')}</p>
      {failed ? (
        <p className="fs-prose" role="status">{t('Could not load mail apps. Check that the Hub is available.')}</p>
      ) : apps === null ? (
        <Skeleton label={t('Loading the settings')} count={1} height="32px" />
      ) : apps.length === 0 ? (
        <p className="fs-prose">{t('There are no registered apps.')}</p>
      ) : (
        <ul className="fs-set__list">
          {apps.map((app) => (
            <li key={app.id}>
              <Toggle id={`mail-app-${app.id}`} checked={app.enabled} disabled={saving} label={app.name} onChange={(enabled) => void toggle(app, enabled)} />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
