import { useCallback, useEffect, useState, useSyncExternalStore, type CSSProperties, type KeyboardEvent, type PointerEvent } from 'react';

/**
 * The sidebar's width, in the person's hands.
 *
 * Drag its edge to resize; squeeze it under the collapse point and it folds
 * to the icon rail; drag the rail back out and it opens again. Double-click
 * (or Enter on the handle) puts it back to the default. Below 1280px the rail
 * is the default anyway, as before — but a width the person chose wins over
 * the breakpoint, in both directions.
 *
 * It can also be put away altogether: a button on the sidebar hides it, and
 * the same button, on the window's bar, brings it back as it stood. Away is
 * also how it starts: the bar carries the same places (shell/TopBar.tsx), so
 * the column is for whoever asks for it.
 *
 * Stored in localStorage as `{ mode, width, back }`: `auto` follows the
 * breakpoint; `wide`, `rail` and `hidden` are choices, and `back` is what
 * `hidden` returns to. The state lives in this module, not in a component,
 * so the button, the shortcut, the palette and the agent all move the same
 * sidebar.
 *
 * Put away, it can still look out: the mouse at the left edge shows it over
 * the page for as long as the mouse stays on it (`peek`). That is never
 * stored — a reload finds it put away.
 */

export type NavMode = 'wide' | 'rail' | 'hidden';
type Shown = 'auto' | 'wide' | 'rail';
export type NavStored = { mode: Shown | 'hidden'; width: number; back: Shown };

const KEY = 'faustus_studio_nav';
export const DEFAULT_WIDTH = 236;
const MIN_WIDE = 168;
const MAX_WIDE = 400;
const COLLAPSE_AT = 120;
const RAIL_WIDTH = 52;
/** What is left where the sidebar was: nothing, its places are on the bar. */
const HIDDEN_WIDTH = 0;
const NARROW = '(max-width: 1279px)';

const shown = (v: unknown): Shown | null => (v === 'auto' || v === 'wide' || v === 'rail' ? v : null);

/** What a stored value means; anything unreadable is the default sidebar. */
export function parseNav(raw: string | null): NavStored {
  try {
    if (raw) {
      const v = JSON.parse(raw) as Partial<NavStored>;
      const width = typeof v.width === 'number' && v.width >= MIN_WIDE && v.width <= MAX_WIDE ? v.width : DEFAULT_WIDTH;
      const back = shown(v.back) ?? 'auto';
      if (v.mode === 'hidden') return { mode: 'hidden', width, back };
      const mode = shown(v.mode) ?? 'auto';
      return { mode, width, back: mode };
    }
  } catch {
    /* junk */
  }
  return { mode: 'auto', width: DEFAULT_WIDTH, back: 'auto' };
}

/** Putting it away remembers how it stood… */
export function hideNav(s: NavStored): NavStored {
  return s.mode === 'hidden' ? s : { mode: 'hidden', width: s.width, back: s.mode };
}

/** …and bringing it back puts it as it stood. */
export function showNav(s: NavStored): NavStored {
  if (s.mode !== 'hidden' && s.mode !== 'auto') return s;
  const back = s.back === 'auto' ? 'wide' : s.back;
  return { mode: back, width: s.width, back };
}

/** The window's bar took over the places (22-12-2026): a width dragged before that is not a wish to have both. */
const LAYOUT_KEY = 'faustus_studio_nav_bar';

function read(): NavStored {
  try {
    const stored = parseNav(window.localStorage.getItem(KEY));
    if (window.localStorage.getItem(LAYOUT_KEY) === null) {
      window.localStorage.setItem(LAYOUT_KEY, '1');
      if (stored.mode === 'wide') return { mode: 'auto', width: stored.width, back: 'auto' };
    }
    return stored;
  } catch {
    /* private mode */
    return parseNav(null);
  }
}

function write(v: NavStored): void {
  try {
    window.localStorage.setItem(KEY, JSON.stringify(v));
  } catch {
    /* private mode */
  }
}

let state: NavStored | null = null;
const listeners = new Set<() => void>();
const current = (): NavStored => (state ??= read());
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

/** Looking out over the page while put away; only ever true while hidden. */
let peeking = false;

function commit(next: NavStored): void {
  if (next === current()) return;
  if (next.mode !== 'hidden') peeking = false;
  state = next;
  write(next);
  listeners.forEach((listener) => listener());
}

export function navHidden(): boolean {
  const { mode } = current();
  return mode === 'hidden' || mode === 'auto';
}

export function setNavHidden(hidden: boolean): void {
  commit(hidden ? hideNav(current()) : showNav(current()));
}

export function toggleNavHidden(): void {
  setNavHidden(!navHidden());
}

export function navPeeking(): boolean {
  return peeking && current().mode === 'hidden';
}

/** Show the put-away sidebar over the page, or let it go again. Nothing happens while it is not put away. */
export function setNavPeek(on: boolean): void {
  const next = on && current().mode === 'hidden';
  if (peeking === next) return;
  peeking = next;
  listeners.forEach((listener) => listener());
}

export function useNavPeek(): boolean {
  return useSyncExternalStore(subscribe, navPeeking, () => false);
}

/** Whether the sidebar is put away, for whatever draws the button. */
export function useNavHidden(): boolean {
  return useSyncExternalStore(subscribe, navHidden, () => false);
}

export function useNavSize() {
  const stored = useSyncExternalStore(subscribe, current, current);
  const [narrow, setNarrow] = useState(() => (typeof window !== 'undefined' ? window.matchMedia(NARROW).matches : false));
  const [resizing, setResizing] = useState(false);
  // While dragging, the live width (not persisted until the pointer lifts).
  const [live, setLive] = useState<number | null>(null);

  useEffect(() => {
    const mq = window.matchMedia(NARROW);
    const on = () => setNarrow(mq.matches);
    mq.addEventListener('change', on);
    return () => mq.removeEventListener('change', on);
  }, []);

  const mode: NavMode =
    stored.mode === 'hidden' || stored.mode === 'auto' ? 'hidden' : live !== null ? (live < COLLAPSE_AT ? 'rail' : 'wide') : narrow && stored.width === DEFAULT_WIDTH ? 'rail' : stored.mode;
  const width = live !== null && mode === 'wide' ? Math.max(MIN_WIDE, Math.min(MAX_WIDE, live)) : stored.width;

  const choose = useCallback((next: Shown, nextWidth: number) => commit({ mode: next, width: nextWidth, back: next }), []);

  const onPointerDown = useCallback(
    (event: PointerEvent<HTMLElement>) => {
      if (event.button !== 0) return;
      event.preventDefault();
      const target = event.currentTarget;
      target.setPointerCapture(event.pointerId);
      setResizing(true);
      const startX = event.clientX;
      const startWidth = mode === 'rail' ? RAIL_WIDTH : width;
      let last = startWidth;
      const move = (e: globalThis.PointerEvent) => {
        last = startWidth + (e.clientX - startX);
        setLive(last);
      };
      const up = () => {
        target.removeEventListener('pointermove', move);
        target.removeEventListener('pointerup', up);
        target.removeEventListener('pointercancel', up);
        setResizing(false);
        setLive(null);
        if (last < COLLAPSE_AT) choose('rail', width);
        else choose('wide', Math.max(MIN_WIDE, Math.min(MAX_WIDE, Math.round(last))));
      };
      target.addEventListener('pointermove', move);
      target.addEventListener('pointerup', up);
      target.addEventListener('pointercancel', up);
    },
    [choose, mode, width],
  );

  const reset = useCallback(() => choose('wide', DEFAULT_WIDTH), [choose]);

  const onKeyDown = useCallback(
    (event: KeyboardEvent<HTMLElement>) => {
      const step = event.shiftKey ? 40 : 16;
      if (event.key === 'ArrowLeft') {
        event.preventDefault();
        if (mode === 'rail') return;
        const next = width - step;
        if (next < COLLAPSE_AT + 40) choose('rail', width);
        else choose('wide', Math.max(MIN_WIDE, next));
      } else if (event.key === 'ArrowRight') {
        event.preventDefault();
        if (mode === 'rail') choose('wide', width);
        else choose('wide', Math.min(MAX_WIDE, width + step));
      } else if (event.key === 'Enter' || event.key === 'Home') {
        event.preventDefault();
        reset();
      }
    },
    [choose, mode, reset, width],
  );

  const style = {
    '--fs-nav-w': mode === 'hidden' ? `${HIDDEN_WIDTH}px` : mode === 'rail' ? `${RAIL_WIDTH}px` : `${width}px`,
    // Looking out, it is as wide as the person left it.
    ...(mode === 'hidden' ? { '--fs-nav-peek-w': `${width}px` } : null),
  } as CSSProperties;
  return { mode, width, resizing, style, handle: { onPointerDown, onDoubleClick: reset, onKeyDown } };
}
