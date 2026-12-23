import { useEffect, useState } from 'react';
import { LINE_EVENT } from '../adapters/api';

/** Said on `window` when the line returns after having been away: what could not be asked is asked again. */
export const LINE_BACK = 'faustus:line-back';

const back = () => { window.dispatchEvent(new Event(LINE_BACK)); };

/** Whether there is a line, without following it: for what only wants to stay quiet meanwhile. */
export const lineIsOff = (): boolean => typeof navigator !== 'undefined' && navigator.onLine === false;

/**
 * Whether the page is being read without a line, and since when what it shows
 * was kept. The browser's own `offline` is one witness; an answer that came
 * from this device (static/sw.js) is the other, and the surer one.
 */
export function useLine(): { off: boolean; kept: number | null } {
  const [state, setState] = useState<{ off: boolean; kept: number | null }>(() => ({ off: typeof navigator !== 'undefined' && navigator.onLine === false, kept: null }));
  useEffect(() => {
    const read = (event: Event) => {
      const kept = (event as CustomEvent<{ kept: number | null }>).detail?.kept ?? null;
      setState((was) => {
        if (kept === null) { if (was.off) queueMicrotask(back); return was.off ? { off: false, kept: null } : was; }
        const oldest = was.kept === null ? kept : Math.min(was.kept, kept);
        return was.off && was.kept === oldest ? was : { off: true, kept: oldest };
      });
    };
    const gone = () => setState((was) => (was.off ? was : { off: true, kept: null }));
    window.addEventListener(LINE_EVENT, read);
    window.addEventListener('offline', gone);
    return () => { window.removeEventListener(LINE_EVENT, read); window.removeEventListener('offline', gone); };
  }, []);
  // The line is back: ask once, and the answer itself clears the notice.
  useEffect(() => {
    if (!state.off) return;
    const ask = () => { void fetch('/api/health', { cache: 'no-store' }).then((r) => { if (r.ok) { setState({ off: false, kept: null }); back(); } }).catch(() => undefined); };
    window.addEventListener('online', ask);
    const timer = window.setInterval(ask, 15_000);
    return () => { window.removeEventListener('online', ask); window.clearInterval(timer); };
  }, [state.off]);
  return state;
}
