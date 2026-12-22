import { useEffect, useRef, useState } from 'react';
import { Button } from '../components';
import { getJson } from '../adapters/api';
import { t } from '../i18n';
import { appearanceRead, applyTheme, getCustomThemes, getTheme, PRESETS, saveCustomTheme, setTheme, studioColours } from './appearance';

/**
 * Said once, to whoever wears a palette of their own: Studio has new colours.
 *
 * Nothing changes by itself. Resting on «See them» tries them on and leaving
 * takes them off; pressing it keeps them on screen while the person decides,
 * and only «Keep them» is written down. The answer goes with the person
 * (`/api/prefs/new_colours`), so it is asked in one browser and not in the rest.
 */

const KEY = 'faustus_studio_new_colours';
const PREF = '/api/prefs/new_colours';

function answered(): boolean {
  try { return window.localStorage.getItem(KEY) !== null; } catch { return false; }
}

function answer(value: 'kept' | 'taken' | 'worn'): void {
  try { window.localStorage.setItem(KEY, value); } catch { /* private mode */ }
  void fetch(PREF, { method: 'PUT', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ value }) }).catch(() => {});
}

export function ColoursNote() {
  const [shown, setShown] = useState(false);
  const [trying, setTrying] = useState(false);
  const tryingRef = useRef(false);
  const wear = (on: boolean) => applyTheme(on ? studioColours() : getTheme());

  useEffect(() => {
    if (answered()) return;
    let alive = true;
    void (async () => {
      const [pref, read] = await Promise.all([getJson<{ value?: unknown }>(PREF).catch(() => null), appearanceRead]);
      // Without an answer from the server nobody knows whether it was said already.
      if (!alive || !pref || !read) return;
      if (pref.value) { try { window.localStorage.setItem(KEY, String(pref.value)); } catch { /* private mode */ } return; }
      const theme = getTheme();
      if (theme.name === 'studio' || !theme.colors) answer('worn');
      else setShown(true);
    })();
    return () => { alive = false; if (tryingRef.current) wear(false); };
  }, []);

  if (!shown) return null;

  const decide = (keep: boolean) => {
    tryingRef.current = false;
    if (keep) {
      const mine = getTheme();
      // Colours made by hand have no other copy: they stay in the palette to come back to.
      if (!PRESETS[mine.name] && !getCustomThemes()[mine.name]) saveCustomTheme(t('My colours'));
      setTheme(studioColours());
    } else wear(false);
    answer(keep ? 'taken' : 'kept');
    setShown(false);
  };

  return (
    <aside className="fs-colours-note" aria-label={t('New colours')} data-testid="colours-note">
      <span>{trying ? t('These are the new colours') : t('There are new colours, like the ones in the Hub')}</span>
      {trying
        ? <Button size="sm" variant="primary" label={t('Keep them')} onClick={() => decide(true)} testId="colours-take" />
        : <Button size="sm" label={t('See them')} testId="colours-try"
            onMouseEnter={() => wear(true)} onMouseLeave={() => { if (!tryingRef.current) wear(false); }}
            onClick={() => { tryingRef.current = true; wear(true); setTrying(true); }} />}
      <Button size="sm" variant="ghost" label={trying ? t('Back to mine') : t('Keep my colours')} onClick={() => decide(false)} testId="colours-keep" />
    </aside>
  );
}
