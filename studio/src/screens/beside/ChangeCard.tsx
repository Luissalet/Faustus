import { Check, ChevronLeft, ChevronRight, X } from 'lucide-react';
import { Button, IconButton } from '../../components';
import { t } from '../../i18n';
import './beside.css';

/** One change waiting for a decision: what goes, what comes, why, and its two keys. */
export interface OneChange { id: string; where?: string; reason?: string; note?: string; before: string; after: string }

/** The same card the panel uses for a suggestion on a document, for one change of several. */
export function ChangeCard({ change, index, total, busy, onMove, onKeep, onDiscard, onKeepAll, onDiscardAll, testId }: {
  change: OneChange; index: number; total: number; busy: boolean; onMove: (delta: 1 | -1) => void;
  onKeep: () => void; onDiscard: () => void; onKeepAll: () => void; onDiscardAll: () => void; testId: string;
}) {
  const lines = (text: string) => text.replace(/\n$/, '').split('\n');
  return (
    <div className="fs-panel__suggestion" data-testid={testId} data-change={change.id}>
      <div className="fs-panel__row">
        <p>{t('Change {n} of {total}', { n: index + 1, total })}{change.where ? ` · ${change.where}` : ''}</p>
        <span className="fs-changes__grow" />
        {total > 1 && <>
          <IconButton icon={ChevronLeft} size="sm" label={t('Previous change')} onClick={() => onMove(-1)} testId={`${testId}-previous`} />
          <IconButton icon={ChevronRight} size="sm" label={t('Next change')} onClick={() => onMove(1)} testId={`${testId}-next`} />
        </>}
      </div>
      {(change.note || change.reason) && <p>{[change.note, change.reason].filter(Boolean).join(' ')}</p>}
      <pre className="fs-panel__diff">
        {change.before && lines(change.before).map((line, i) => <span key={`-${i}`} className="fs-diff-del">− {line}</span>)}
        {change.after && lines(change.after).map((line, i) => <span key={`+${i}`} className="fs-diff-add">+ {line}</span>)}
      </pre>
      <div className="fs-panel__row">
        <Button size="sm" variant="primary" icon={Check} label={t('Keep#change')} disabled={busy} onClick={onKeep} testId="change-keep" />
        <Button size="sm" icon={X} label={t('Discard')} disabled={busy} onClick={onDiscard} testId="change-discard" />
        {total > 1 && <>
          <Button size="sm" label={t('Keep all')} disabled={busy} onClick={onKeepAll} testId="change-keep-all" />
          <Button size="sm" label={t('Discard all')} disabled={busy} onClick={onDiscardAll} testId="change-discard-all" />
        </>}
      </div>
    </div>
  );
}
