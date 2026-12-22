import { useCallback, useEffect, useRef, useState } from 'react';
import { Clock, CornerDownRight, Pencil, X } from 'lucide-react';
import { IconButton } from '../../components';
import { fetchSteerReceipts, withdrawQueuedSend, type SteerReceipt } from '../../adapters/runReport';
import { t } from '../../i18n';
import './queued.css';

/** Asks the list to read the queue again: a message was just put in it. */
export const QUEUE_CHANGED = 'faustus:queue-changed';

/**
 * What waits for this turn to end, one line each, over the message box: send
 * it now instead, write it again, or take it out. Alt+↑ in the box brings the
 * last one back to edit.
 */
export function Queued({ sessionId, busy, onNow, onEdit, onNotice }: {
  sessionId: string | null;
  busy: boolean;
  onNow?: (text: string) => void;
  onEdit: (text: string) => void;
  onNotice: (text: string, tone?: 'info' | 'warning' | 'danger') => void;
}) {
  const [waiting, setWaiting] = useState<SteerReceipt[]>([]);
  const read = useCallback((signal?: AbortSignal) => {
    if (!sessionId) { setWaiting([]); return; }
    fetchSteerReceipts(sessionId, signal)
      .then((all) => setWaiting(all.filter((r) => r.mode === 'send_after' && r.state === 'queued').reverse()))
      .catch(() => undefined);
  }, [sessionId]);

  // A turn starting or ending is what moves the queue; nothing to poll.
  useEffect(() => {
    const controller = new AbortController();
    read(controller.signal);
    const again = () => read();
    window.addEventListener(QUEUE_CHANGED, again);
    return () => { controller.abort(); window.removeEventListener(QUEUE_CHANGED, again); };
  }, [read, busy]);

  const take = useCallback(async (item: SteerReceipt, then: (text: string) => void) => {
    const text = await withdrawQueuedSend(item.receiptId);
    if (text === null) onNotice(t('That message is already on its way.'), 'warning');
    else {
      setWaiting((list) => list.filter((x) => x.receiptId !== item.receiptId));
      then(text);
    }
    read();
  }, [onNotice, read]);

  const last = useRef<(() => void) | null>(null);
  last.current = waiting.length ? () => void take(waiting[waiting.length - 1], onEdit) : null;
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'ArrowUp' || !event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || !last.current) return;
      if (!(event.target as HTMLElement | null)?.matches?.('[data-testid="studio-input"]')) return;
      event.preventDefault();
      event.stopPropagation();
      last.current();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, []);

  if (!waiting.length) return null;
  return (
    <ul className="fs-queued" aria-label={t('Waiting for this turn to end')} data-testid="studio-queued">
      {waiting.map((item) => (
        <li key={item.receiptId} data-testid="studio-queued-item">
          <Clock size={13} aria-hidden="true" />
          <span className="fs-queued__text" title={item.text}>{item.text}</span>
          {busy && onNow && <IconButton icon={CornerDownRight} label={t('Send it now')} size="sm" onClick={() => void take(item, onNow)} testId="studio-queued-now" />}
          <IconButton icon={Pencil} label={t('Edit (Alt+↑)')} size="sm" onClick={() => void take(item, onEdit)} testId="studio-queued-edit" />
          <IconButton icon={X} label={t('Take it out')} size="sm" onClick={() => void take(item, () => undefined)} testId="studio-queued-drop" />
        </li>
      ))}
    </ul>
  );
}
