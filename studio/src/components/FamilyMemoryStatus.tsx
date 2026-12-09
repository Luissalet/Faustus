import { useEffect, useState } from 'react';
import { t } from '../i18n';
import { getFamilyMemoryStatus, type FamilyMemoryStatus as Status } from '../adapters/family';

const REASONS: Record<string, string> = {
  hub_down: 'the Hub cannot be reached',
  app_down: 'the memory app is not running',
  app_missing: 'the memory app is not installed',
  timeout: 'no answer in time',
  auth: 'the Hub refused the request',
};

/** Settings → Agent → Family memory: whether the agent can see `family_memory_search` right now, and why not. */
export function FamilyMemoryStatus({ savedKey }: { savedKey: string }) {
  const [status, setStatus] = useState<Status | null | undefined>(undefined);
  const check = (refresh: boolean) => {
    setStatus(undefined);
    void getFamilyMemoryStatus(refresh).then(setStatus);
  };
  useEffect(() => check(true), [savedKey]);

  let line: string;
  if (status === undefined) line = t('Checking the family memory…');
  else if (status === null) line = t('Could not read the family memory status.');
  else if (!status.enabled) line = t('Turned off: the agent does not see the tool.');
  else if (status.available) line = t('The Hub and the family memory answer: the agent can search it.');
  else line = t('The family memory is not answering ({reason}): the agent does not see the tool until it does.',
    { reason: t(REASONS[status.reason ?? ''] ?? status.reason ?? 'unknown') });
  return (
    <div className="fs-set__help" data-testid="family-memory-status" data-available={status?.available ? 'true' : 'false'}>
      <span>{line}</span>{' '}
      <button type="button" className="fs-btn" data-size="sm" data-variant="ghost" onClick={() => check(true)} disabled={status === undefined}>
        {t('Check again')}
      </button>
    </div>
  );
}
