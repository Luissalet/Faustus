import { useEffect, useRef, type KeyboardEvent, type ReactNode } from 'react';

/**
 * The keys of a change that waits: J and K move, A keeps, X discards, Z undoes. They answer only while the keyboard is on
 * the change itself, never in a field, and stay there when one is decided and the next takes its place.
 */
export function ChangeKeys({ children, busy, onMove, onKeep, onDiscard, onUndo }: {
  children: ReactNode; busy: boolean; onMove?: (delta: 1 | -1) => void; onKeep?: () => void; onDiscard?: () => void; onUndo?: () => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const here = useRef(false);
  // The button that had the keyboard may leave with its change.
  useEffect(() => { if (here.current && document.activeElement === document.body) box.current?.focus({ preventScroll: true }); });
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    if ((event.target as HTMLElement).closest('input, textarea, select, [contenteditable="true"]')) return;
    const act = { j: onMove && (() => onMove(1)), k: onMove && (() => onMove(-1)), a: onKeep, x: onDiscard, z: onUndo }[event.key.toLowerCase()];
    if (!act) return;
    event.preventDefault();
    event.stopPropagation();
    if (!busy && !event.repeat) act();
  };
  return (
    <div ref={box} className="fs-changes" tabIndex={-1} data-testid="change-keys" onKeyDown={onKeyDown}
      onFocus={() => { here.current = true; }} onBlur={(event) => { if (event.relatedTarget && !box.current?.contains(event.relatedTarget)) here.current = false; }}>
      {children}
    </div>
  );
}
