import { useEffect, useRef } from 'react';

export interface ChangeKeys {
  move: (delta: 1 | -1) => void;
  keep: () => void;
  discard: () => void;
  undo?: () => void;
}

const TYPING = /^(INPUT|TEXTAREA|SELECT)$/;

/**
 * J and K walk the changes, A keeps, X discards, Z undoes: the family's own
 * keys. They answer while nobody is typing; with Alt they answer always, so
 * a decision never costs leaving the message half written.
 */
export function useChangeKeys(active: boolean, keys: ChangeKeys): void {
  const latest = useRef(keys);
  latest.current = keys;
  useEffect(() => {
    if (!active) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.ctrlKey || event.metaKey) return;
      const el = event.target as HTMLElement | null;
      const typing = Boolean(el && (TYPING.test(el.tagName) || el.isContentEditable));
      if (typing && !event.altKey) return;
      if (document.querySelector('[role="menu"], [role="dialog"]')) return;
      const key = event.key.toLowerCase();
      const act = key === 'j' ? () => latest.current.move(1)
        : key === 'k' ? () => latest.current.move(-1)
          : key === 'a' ? latest.current.keep
            : key === 'x' ? latest.current.discard
              : key === 'z' ? latest.current.undo : undefined;
      if (!act) return;
      event.preventDefault();
      event.stopPropagation();
      act();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [active]);
}
