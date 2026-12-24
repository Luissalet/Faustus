import type { KeyboardEvent, PointerEvent } from 'react';

/**
 * A column's edge in the person's hands: drag it, or move it with the arrows.
 * The width is one custom property on <html>, kept in localStorage, so a drag
 * repaints the grid and renders nothing.
 */
export function columnEdge(property: string, storageKey: string, { min, max, normal, side = 'start' }: {
  min: number; max: number; normal: number; side?: 'start' | 'end';
}) {
  const root = () => document.documentElement;
  const clamp = (width: number) => Math.max(min, Math.min(max, Math.round(width)));
  const read = () => {
    try {
      const stored = Number(localStorage.getItem(storageKey));
      return Number.isFinite(stored) && stored >= min && stored <= max ? stored : normal;
    } catch { return normal; }
  };
  const put = (width: number, keep: boolean) => {
    root().style.setProperty(property, `${width}px`);
    if (!keep) return;
    try { if (width === normal) localStorage.removeItem(storageKey); else localStorage.setItem(storageKey, String(width)); } catch { /* private mode */ }
  };
  return {
    restore: () => put(read(), false),
    onDoubleClick: () => put(normal, true),
    onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
      const step = (event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0) * (side === 'end' ? -1 : 1);
      if (!step) return;
      event.preventDefault();
      put(clamp(read() + step * (event.shiftKey ? 40 : 12)), true);
    },
    onPointerDown: (event: PointerEvent<HTMLElement>) => {
      if (event.button !== 0) return;
      event.preventDefault();
      const grip = event.currentTarget;
      grip.setPointerCapture(event.pointerId);
      grip.dataset.on = '';
      const from = event.clientX;
      const width = read();
      let last = width;
      const move = (e: globalThis.PointerEvent) => {
        last = clamp(width + (e.clientX - from) * (side === 'end' ? -1 : 1));
        put(last, false);
      };
      const up = () => {
        delete grip.dataset.on;
        grip.removeEventListener('pointermove', move);
        grip.removeEventListener('pointerup', up);
        grip.removeEventListener('pointercancel', up);
        put(last, true);
      };
      grip.addEventListener('pointermove', move);
      grip.addEventListener('pointerup', up);
      grip.addEventListener('pointercancel', up);
    },
  };
}
