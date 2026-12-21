/**
 * The light on a key's edge follows the pointer: `--x` is where it is over
 * the button, and components.css draws the reflection there. One passive
 * listener for the whole window; without it the light sits in the middle.
 */
let armed = false;

export function followKeyLight(): void {
  if (armed || typeof window === 'undefined') return;
  armed = true;
  window.addEventListener('pointermove', (event) => {
    if (event.pointerType !== 'mouse') return;
    const key = event.target instanceof Element ? event.target.closest<HTMLElement>('.fs-btn') : null;
    if (key) key.style.setProperty('--x', `${Math.round(event.clientX - key.getBoundingClientRect().x)}px`);
  }, { passive: true });
}
