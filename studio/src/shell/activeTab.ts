import { useEffect } from 'react';

/** The strips of tabs scroll on a narrow window: the tab you are in is always in sight. */
export function useActiveTabInView(where: string): void {
  useEffect(() => {
    const centre = () => {
      document.querySelectorAll<HTMLElement>('#fs-main :is(.fs-context-tools, .fs-tabs, .fs-sk__filters, .fs-agora__modes, .dojo-tabs)').forEach((strip) => {
        if (strip.scrollWidth <= strip.clientWidth) return;
        const tab = strip.querySelector<HTMLElement>('[aria-current="page"], [aria-selected="true"]');
        if (!tab) return;
        const [a, b] = [strip.getBoundingClientRect(), tab.getBoundingClientRect()];
        if (b.left < a.left || b.right > a.right) strip.scrollLeft += b.left - a.left - (a.width - b.width) / 2;
      });
    };
    // A screen brings its own tabs a moment after its place.
    const waits = [0, 200, 800].map((ms) => window.setTimeout(centre, ms));
    return () => waits.forEach((id) => window.clearTimeout(id));
  }, [where]);
}
