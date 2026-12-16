import {useCallback, useRef, useState} from 'react';
import {useLocation, useSearchParams} from 'react-router';
import {Composition, nextText, type TextUpdate} from '../lib/composition';

/** Preserve the mode when legacy room controls are mounted inside Agora. */
export function useCoordinationParams(mode: string) {
  const [params, setParams] = useSearchParams();
  const {pathname} = useLocation();
  const update = useCallback((values: Record<string, string>, options?: {replace?: boolean}) => {
    setParams(pathname === '/agora' ? {...values, mode} : values, options);
  }, [pathname, mode, setParams]);
  return [params, update] as const;
}

/** Room/setup drafts survive mode changes and reconnects in the current tab. */
export function useCoordinationDraft<T>(key: string, initial: T) {
  const read = (name: string) => {
    try {return JSON.parse(sessionStorage.getItem(name) || 'null') as T | null;}
    catch {return null;}
  };
  const initialRef = useRef(initial);
  const [stored, setStored] = useState(() => ({key, value: read(key) ?? initial}));
  const value = stored.key === key ? stored.value : read(key) ?? initialRef.current;
  const latest = useRef({key, value});
  latest.current = {key, value};
  const setValue = (next: T | ((old: T) => T)) => {
    const previous = read(key) ?? (latest.current.key === key ? latest.current.value : value);
    const resolved = typeof next === 'function' ? (next as (old: T) => T)(previous) : next;
    try {sessionStorage.setItem(key, JSON.stringify(resolved));} catch { /* Keep the in-memory draft. */ }
    setStored({key, value: resolved});
  };
  return [value, setValue] as const;
}

/** One composition per draft slot for as long as the page lives, so a late
 *  acknowledgement finds the box it came from after leaving and coming back. */
const compositions = new Map<string, Composition>();
function compositionFor(key: string, text: string): Composition {
  let composition = compositions.get(key);
  if (!composition) {
    let saved = '';
    try {saved = sessionStorage.getItem(key + ':composition') || '';} catch { /* A new one. */ }
    composition = new Composition(text, saved || undefined);
    compositions.set(key, composition);
  }
  composition.edit(text);
  return composition;
}

/** A room's message draft plus the identity of what is being composed in it
 *  (see lib/composition.ts): `composition.id` changes with every edit. */
export function useCoordinationMessage(key: string) {
  const [draft, store] = useCoordinationDraft(key, '');
  const bound = useRef<{key: string; composition: Composition} | null>(null);
  if (bound.current?.key !== key) bound.current = {key, composition: compositionFor(key, draft)};
  const {composition} = bound.current;
  const setDraft = (update: TextUpdate) => {
    composition.edit(nextText(update, composition.text));
    try {sessionStorage.setItem(key + ':composition', composition.id);} catch { /* Memory is enough. */ }
    store(composition.text);
  };
  return [draft, setDraft, composition] as const;
}

const pendingAttempts = new Map<string, {content: string; recipient: string; composition?: string; id: string}>();
/** An uncertain acknowledgement keeps the same composed message identity: the
 *  retry of a composition nobody edited is the same send. Another composition
 *  with the same words is another message, and gets its own id. */
export function coordinationAttempt(scope: string, content: string, recipient = '', composition?: string) {
  const key = 'agora:pending:' + scope;
  let previous = pendingAttempts.get(key);
  try {previous = JSON.parse(sessionStorage.getItem(key) || 'null') || previous;} catch { /* Use memory. */ }
  const same = composition !== undefined && previous?.composition === composition
    && previous.content === content && previous.recipient === recipient;
  const attempt = same && previous ? previous : {content, recipient, composition, id: crypto.randomUUID()};
  pendingAttempts.set(key, attempt);
  try {sessionStorage.setItem(key, JSON.stringify(attempt));} catch { /* Use memory. */ }
  return attempt;
}

export function acknowledgeCoordinationAttempt(scope: string, id: string) {
  const key = 'agora:pending:' + scope;
  if (pendingAttempts.get(key)?.id === id) pendingAttempts.delete(key);
  try {if (JSON.parse(sessionStorage.getItem(key) || 'null')?.id === id) sessionStorage.removeItem(key);} catch { /* Use memory. */ }
}
