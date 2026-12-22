import { useMemo, useRef } from 'react';

type Handlers = Record<string, unknown>;

/**
 * The same functions for as long as the component lives, each running its
 * latest version: what a memoized child needs so that typing in the composer
 * does not draw the whole conversation again. A handler that comes or goes
 * (there is a folder now, this chat is not kept) does change the object.
 */
export function useSteady<T extends Handlers>(handlers: T): T {
  const latest = useRef<Handlers>(handlers);
  latest.current = handlers;
  const shape = Object.keys(handlers).filter((key) => typeof handlers[key] === 'function').join(' ');
  return useMemo(() => Object.fromEntries(shape.split(' ').filter(Boolean).map((key) => [
    key, (...args: unknown[]) => (latest.current[key] as ((...a: unknown[]) => unknown) | undefined)?.(...args),
  ])) as T, [shape]);
}
