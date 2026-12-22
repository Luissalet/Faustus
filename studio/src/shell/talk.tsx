import { Mic } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router';
import { t } from '../i18n';

/**
 * Hold and talk, over Studio: the family's own window (docs/commons/talk.md of
 * the Hub). It keeps, discards, notes, opens and answers what the whole house
 * knows; what is for Faustus arrives in the composer. Studio keeps its own
 * palette, previews and tray, so everything else of that module stays off.
 */
interface TalkWindow { release(): void }
interface FamilyPage {
  off: string[];
  ask(things: unknown[], text: string): void;
  talk?(options?: { hold?: boolean }): Promise<TalkWindow>;
  canDictate?(): Promise<boolean>;
}
declare global { interface Window { hoardGestures?: FamilyPage } }

const MODULE = '/api/family/gestures.js';
let toFaustus: (text: string) => void = () => undefined;
let loading: Promise<boolean> | null = null;

async function load(): Promise<boolean> {
  const answer = await fetch('/api/family/hub/api/talk', { credentials: 'same-origin' });
  const status = await answer.json() as { listen?: { ready?: boolean } } | null;
  if (!answer.ok || !status?.listen?.ready) return false;
  window.hoardGestures ??= { off: ['space', 'palette', 'search', 'tray', 'trayUI', 'drag', 'touch', 'faults', 'back', 'model', 'talkKey'], ask: (_things, text) => toFaustus(text) };
  await import(/* @vite-ignore */ MODULE);
  return (await window.hoardGestures.canDictate?.()) ?? false;
}

/** True when there is a Hub with something to listen with. A no is asked again the next time. */
function ready(): Promise<boolean> {
  loading ??= load().catch(() => false).then((yes) => { if (!yes) loading = null; return yes; });
  return loading;
}

export function useTalk(): boolean {
  const navigate = useNavigate();
  const [able, setAble] = useState(false);
  useEffect(() => {
    let live = true;
    toFaustus = (text) => { void navigate(`/studio?draft=${encodeURIComponent(text)}`); };
    void ready().then((yes) => { if (live) setAble(yes); });
    return () => { live = false; };
  }, [navigate]);
  return able;
}

/** Listens until the person stops talking. */
export function talkNow(): void {
  void ready().then((yes) => (yes ? window.hoardGestures?.talk?.({ hold: false }) : undefined));
}

/** The keys that opened the palette are still down: it listens until they come up. False when nobody can listen. */
export async function talkWhileHeld(): Promise<boolean> {
  let up = false;
  const lift = (event: KeyboardEvent) => { if (['k', 'control', 'meta'].includes(event.key.toLowerCase())) up = true; };
  window.addEventListener('keyup', lift, true);
  try {
    if (!(await ready())) return false;
    const listening = await window.hoardGestures?.talk?.({ hold: true });
    if (up) listening?.release();
    return true;
  } finally {
    window.removeEventListener('keyup', lift, true);
  }
}

/** The same on a phone, among the tabs: under the thumb, next to nothing it could cover. */
export function TalkTab() {
  return useTalk() ? (
    <button type="button" className="fs-nav__item fs-nav__talk" data-hoard-talk="" aria-label={t('Hold and talk')} data-testid="nav-talk">
      <span className="fs-nav__node"><Mic size={16} aria-hidden="true" /></span><span className="fs-nav__label">{t('Talk')}</span>
    </button>
  ) : null;
}

/** The microphone of the bar: hold it, or press it once. The shared module wires every button with this attribute. */
export function TalkButton() {
  return useTalk() ? (
    <button type="button" className="fs-nav__tool fs-bar__talk" data-hoard-talk="" title={t('Hold and talk')} aria-label={t('Hold and talk')} data-testid="nav-talk">
      <Mic size={15} aria-hidden="true" />
    </button>
  ) : null;
}
