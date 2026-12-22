import { Children, useEffect, useState, type MouseEvent, type ReactNode } from 'react';
import { t } from '../i18n';
import { describeFamilyItem, familyLabel, openFamilyItem, resolveFamilyItem, type FamilyOpenAnswer } from '../adapters/family';

/**
 * A link to an item of the family memory (hoard://<app>/<kind>/<id>), in a reply's text or in its sources.
 *
 * Activating it asks Faustus where the item lives (`GET /api/family/open`), then asks the Hub, through Faustus, to
 * open it in its app's usual window (`POST`). A stopped app is never started without asking: the link turns into
 * a question with «Start and open» and «Cancel». When the app has no deep link the home page opens and the note
 * says so («home page»). The anchor keeps the hoard:// URI as its href and its text as its children, so copying the
 * text or the link gives the URI itself.
 *
 * With `describe`, a link whose text is its bare URI asks Faustus once (lazily, `GET /api/family/open/describe`) what
 * the item is and shows «app · title» instead. The URI stays the anchor's text (visually hidden) and the label is drawn
 * by CSS from `data-label`, so copying still gives the URI; the accessible name is the label.
 */

type State =
  | { kind: 'idle' }
  | { kind: 'busy' }
  | { kind: 'confirm'; answer: FamilyOpenAnswer }
  | { kind: 'done'; answer: FamilyOpenAnswer }
  | { kind: 'error'; message: string };

export function familyError(error: string | undefined, answer?: FamilyOpenAnswer): string {
  const app = answer?.appName || answer?.app || t('its app');
  switch (error) {
    case 'hub unreachable':
    case 'network':
      return t('The Hub is not answering, so the item cannot be opened now.');
    case 'bad_uri':
      return t('This is not a family memory link.');
    case 'unknown_app':
      return t('No app of the family owns this link.');
    case 'hub refused':
      return t('The Hub refused to open it.');
    case 'unavailable':
      return t('{app} is stopped and the Hub cannot start it.', { app });
    case 'not_here':
      return t('It only opens on its own computer, which is not open to the phone.');
    default:
      return t('Could not open it ({error}).', { error: error || '?' });
  }
}

/** The plain text of `children` when it is only text, else null. */
function plainText(children: ReactNode): string | null {
  let out = '';
  for (const child of Children.toArray(children)) {
    if (typeof child === 'string' || typeof child === 'number') out += String(child);
    else return null;
  }
  return out;
}

export function FamilyLink({ uri, locator, title, appName, className, children, testId, describe = false }: {
  uri: string;
  locator?: string;
  title?: string;
  appName?: string;
  className?: string;
  children: ReactNode;
  testId?: string;
  /** Show «app · title» instead of a bare URI (the text of the link is the URI itself). */
  describe?: boolean;
}) {
  const [state, setState] = useState<State>({ kind: 'idle' });
  const raw = describe ? plainText(children)?.trim() : null;
  const bare = !!raw && (raw === uri || raw.split('#')[0].toLowerCase() === uri.toLowerCase());
  const [label, setLabel] = useState<string | null>(null);
  useEffect(() => {
    if (!bare) return undefined;
    let alive = true;
    void describeFamilyItem(uri).then((answer) => { if (alive) setLabel(familyLabel(answer)); });
    return () => { alive = false; };
  }, [bare, uri]);

  const open = async (start: boolean) => {
    setState({ kind: 'busy' });
    const answer = await openFamilyItem(uri, locator, start);
    if (answer.ok) setState({ kind: 'done', answer });
    else if (answer.needsStart && !start) setState({ kind: 'confirm', answer });
    else setState({ kind: 'error', message: familyError(answer.error, answer) });
  };

  const onClick = async (event: MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    if (state.kind === 'busy') return;
    setState({ kind: 'busy' });
    const where = await resolveFamilyItem(uri, locator);
    if (!where.ok) return setState({ kind: 'error', message: familyError(where.error, where) });
    if (where.mode === 'studio' && where.url) {
      window.location.assign(where.url);
      return;
    }
    if (where.action === 'unavailable') return setState({ kind: 'error', message: familyError('unavailable', where) });
    if (where.action === 'start') return setState({ kind: 'confirm', answer: where });
    await open(false);
  };

  const app = (s: FamilyOpenAnswer) => s.appName || s.app || appName || t('its app');
  const href = uri + (locator ? `#${encodeURIComponent(locator)}` : '');
  return (
    <span className="fs-family-link" data-state={state.kind}>
      <a
        className={className ?? 'fs-link fs-family-link__a'}
        href={href}
        title={title || uri}
        data-family-uri={uri}
        data-testid={testId}
        data-described={label ? 'true' : undefined}
        aria-label={label || undefined}
        aria-busy={state.kind === 'busy' || undefined}
        onClick={(event) => void onClick(event)}
      >
        {label
          ? <><span className="fs-family-link__label" data-label={label} aria-hidden="true" /><span className="fs-family-link__raw">{children}</span></>
          : children}
      </a>
      {state.kind === 'busy' && <span className="fs-family-link__note" role="status">{t('Opening…')}</span>}
      {state.kind === 'confirm' && (
        <span className="fs-family-link__note fs-family-link__ask" role="group" aria-label={t('Start the app?')} data-testid="family-link-confirm">
          <span>{t('{app} is not running. Start it and open this?', { app: app(state.answer) })}</span>
          <button type="button" className="fs-btn" data-size="sm" data-variant="primary" data-testid="family-link-start" onClick={() => void open(true)}>{t('Start and open')}</button>
          <button type="button" className="fs-btn" data-size="sm" data-variant="ghost" onClick={() => setState({ kind: 'idle' })}>{t('Cancel')}</button>
        </span>
      )}
      {state.kind === 'done' && (
        <span className="fs-family-link__note" role="status" data-testid="family-link-done" data-exact={state.answer.exact === false ? 'false' : 'true'}>
          {state.answer.exact === false
            ? <><span className="fs-family-badge fs-family-badge--home">{t('home page')}</span> {t('Opened the home page of {app}: it has no direct link to this item.', { app: app(state.answer) })}</>
            : t('Opened in {app}.', { app: app(state.answer) })}
          {state.answer.mode === 'headless' && state.answer.url && (
            <> <a href={state.answer.url} target="_blank" rel="noreferrer">{t('Open in a browser tab')}</a></>
          )}
        </span>
      )}
      {state.kind === 'error' && <span className="fs-family-link__note fs-family-link__note--error" role="alert">{state.message}</span>}
    </span>
  );
}
