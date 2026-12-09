import { useEffect, useState } from 'react';
import { getJson } from '../adapters/api';
import { toWebSource } from '../adapters/chat';
import { t } from '../i18n';
import type { ResponseSource } from '../lib/responsePresentation';
import { FamilyLink } from './FamilyLink';

/** Ask for explicit neighbors only when this item's disclosure is opened. */
export function RelatedSources({ uri }: { uri: string }) {
  const [open, setOpen] = useState(false);
  const [rows, setRows] = useState<ResponseSource[]>();
  const [error, setError] = useState(false);
  const [revision, retry] = useState(0);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setRows(undefined);
    setError(false);
    void getJson<{ ok: boolean; sources?: Record<string, unknown>[] }>(
      '/api/family/library/related?' + new URLSearchParams({ uri }), controller.signal).then(result => {
      if (!result.ok || !Array.isArray(result.sources)) throw Error('unavailable');
      if (!controller.signal.aborted) setRows(result.sources.map(toWebSource));
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [open, uri, revision]);

  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary data-testid="family-related">{t('Related across the family')}</summary>
    {open && (error ? <div role="alert">{t('The Hub could not read this item\'s links.')}{' '}
      <button type="button" className="fs-btn" onClick={() => retry(n => n + 1)}>{t('Retry')}</button></div>
      : !rows ? <p role="status">{t('Looking for linked items…')}</p>
      : !rows.length ? <p role="status">{t('No linked items in the family.')}</p>
      : <ul>{rows.map(row => <li key={row.url}><FamilyLink uri={row.family!.uri} locator={row.family!.locator}>
        {row.title}</FamilyLink></li>)}</ul>)}
  </details>;
}

