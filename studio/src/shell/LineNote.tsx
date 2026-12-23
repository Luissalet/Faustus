import { CloudOff } from 'lucide-react';
import { relativeTime } from '../adapters/home';
import { t } from '../i18n';
import { useLine } from './useLine';

/** Said only while there is no line: what is on screen was kept on this device, and when. */
export function LineNote() {
  const { off, kept } = useLine();
  if (!off) return null;
  return (
    <p className="fs-notice fs-line-note" data-tone="warning" role="status" data-testid="line-note">
      <CloudOff size={13} aria-hidden="true" />
      <span>{kept ? t('No line. Kept {when}', { when: relativeTime(new Date(kept).toISOString()) }) : t('No line')}</span>
    </p>
  );
}
