import { t } from '../i18n';
import { Command } from 'cmdk';
import { Check, Cloud, Coins, Cpu, Lock, Plus, RefreshCw } from 'lucide-react';
import { useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import { overlayRoot } from '../shell/overlayRoot';
import type { ModelRoute } from '../adapters/chat';
import {
  aliasesOf, costLabel, FIT_EXPLAIN_CAP_LABEL, FIT_WORD, fetchFitExplain, fitOf, fitSize, isFreeRoute,
  useEndpointProfiles, useFitHints,
  type FitExplain,
} from '../adapters/fit';
import { fmtGb, shortGpuName } from '../adapters/localModels';
import '../shell/palette.css';

const FREE_ONLY_KEY = 'faustus.models.freeOnly';

function readFreeOnly(): boolean {
  try { return localStorage.getItem(FREE_ONLY_KEY) === '1'; } catch { return false; }
}

/** Bottom of the chrome that paints over the stage (desktop title bar,
 *  then the chat header). The picker is z-index 60; the title bar is 1000,
 *  so growing into that band hides the search field. */
function paletteCeiling(): number {
  const margin = 8;
  let top = margin;
  for (const sel of ['.fs-desktop-bar', '.fs-studio__head']) {
    const el = document.querySelector(sel);
    if (el instanceof HTMLElement) {
      const bottom = el.getBoundingClientRect().bottom;
      if (bottom > top) top = bottom;
    }
  }
  return Math.round(top + margin);
}

/** Sit the palette on the composer: same left edge, same width, opening
 *  upward. Ctrl+K stays a page-center dialog; this one is a chat control. */
function useComposerAnchor(enabled: boolean): CSSProperties | undefined {
  const [box, setBox] = useState<CSSProperties | undefined>();
  useLayoutEffect(() => {
    if (!enabled) {
      setBox(undefined);
      return;
    }
    const place = () => {
      const composer = document.querySelector('.fs-studio__composer');
      if (!(composer instanceof HTMLElement)) {
        setBox(undefined);
        return;
      }
      const r = composer.getBoundingClientRect();
      const gap = 8;
      const ceiling = paletteCeiling();
      const max = Math.max(240, Math.round(r.top - gap - ceiling));
      setBox({
        ['--fs-palette-left' as string]: `${Math.round(r.left)}px`,
        ['--fs-palette-bottom' as string]: `${Math.round(window.innerHeight - r.top + gap)}px`,
        ['--fs-palette-width' as string]: `${Math.round(r.width)}px`,
        ['--fs-palette-max' as string]: `${max}px`,
        maxHeight: `${max}px`,
      });
    };
    place();
    const composer = document.querySelector('.fs-studio__composer');
    const ro = composer instanceof HTMLElement ? new ResizeObserver(place) : null;
    if (composer instanceof HTMLElement) ro?.observe(composer);
    window.addEventListener('resize', place);
    window.addEventListener('scroll', place, true);
    return () => {
      ro?.disconnect();
      window.removeEventListener('resize', place);
      window.removeEventListener('scroll', place, true);
    };
  }, [enabled]);
  return box;
}

/** The searchable list behind the model chip. Lazy: cmdk is ~15 KB gzip
 *  and nobody needs it until the chip is clicked or Ctrl+K is pressed. */
export default function ModelPalette({
  open,
  onOpenChange,
  routes,
  current,
  onPick,
  onRefresh,
  refreshing = false,
  onConnect,
  anchor,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  routes: ModelRoute[];
  current: ModelRoute | null;
  onPick: (route: ModelRoute) => void;
  /** Ask every endpoint again (the old picker's ↻). */
  onRefresh?: () => void;
  refreshing?: boolean;
  onConnect?: () => void;
  /** Chat: pin the dialog to the composer. Other screens stay centered. */
  anchor?: 'composer';
}) {
  // Will it fit on this card? Read once each time the picker opens; the
  // server answers nothing at all when it cannot tell, and nothing is drawn.
  const fit = useFitHints(open);
  // SET-02: privacy + cost, one cheap DB-only read for every endpoint —
  // same "once per open" shape as fit above.
  const profiles = useEndpointProfiles(open);
  // CMP-11: capability fit is NOT prefetched — one round trip per row would
  // hammer every endpoint the moment the palette opens — fetched on
  // hover/focus, once per row, kept here for the life of the open palette.
  // Local AND remote rows both ask: a remote endpoint at least carries
  // `supports_tools`, and every requirement it has no evidence for comes
  // back `unknown` rather than being skipped.
  const [caps, setCaps] = useState<Record<string, FitExplain>>({});
  const capsRequested = useRef(new Set<string>());
  const requestCaps = (route: ModelRoute) => {
    if (capsRequested.current.has(route.id)) return;
    capsRequested.current.add(route.id);
    void fetchFitExplain(route.model, route.endpointId)
      .then((explain) => setCaps((prev) => ({ ...prev, [route.id]: explain })))
      .catch(() => undefined); // best-effort: a failed read leaves the row with no badge, not an error
  };
  const currentValue = current ? `${current.model} ${current.endpointName}` : '';
  const [picked, setPicked] = useState(currentValue);
  useLayoutEffect(() => {
    if (open) setPicked(currentValue);
  }, [open, currentValue]);
  const composerBox = useComposerAnchor(open && anchor === 'composer');
  const onComposer = Boolean(composerBox);
  // "Free only": the same rule as `GET /api/models?free_only=true`
  // (src/free_models.py) — everything an endpoint on this machine or network
  // serves, plus the `:free` variants a cloud gateway publishes.
  const [freeOnly, setFreeOnly] = useState(readFreeOnly);
  const toggleFreeOnly = () => {
    const next = !freeOnly;
    setFreeOnly(next);
    try { localStorage.setItem(FREE_ONLY_KEY, next ? '1' : '0'); } catch { /* private mode: the switch still works for this open */ }
  };
  const isFree = (route: ModelRoute) => isFreeRoute(route, profiles[route.endpointId]?.cost);
  const shown = freeOnly ? routes.filter(isFree) : routes;
  const byEndpoint = new Map<string, ModelRoute[]>();
  for (const route of shown) {
    const list = byEndpoint.get(route.endpointName) ?? [];
    list.push(route);
    byEndpoint.set(route.endpointName, list);
  }
  const cards = fit.vram.count ?? 1;
  return (
    <Command.Dialog
      open={open}
      onOpenChange={onOpenChange}
      label={t('Choose model')}
      value={picked}
      onValueChange={setPicked}
      className={['fs-palette', 'fs-palette--models', onComposer ? 'fs-palette--composer' : ''].filter(Boolean).join(' ')}
      style={composerBox}
      container={overlayRoot()}
      data-testid="studio-models"
    >
      <Command.Input placeholder={t('Search model…')} className="fs-palette__input" />
      {/* "No room" is only an answer if you can see what the room is. The
          budget is what the verdicts are measured against, so it is stated
          once, above the list, instead of being hidden in every tooltip. */}
      {fit.vram.supported && fit.vram.budgetBytes ? (
        <p className="fs-palette__vram">
          {cards > 1
            ? t('{free} usable across {n} GPUs of {total}. Each row shows the weights on disk; the context window grows on top of them.', { free: fmtGb(fit.vram.budgetBytes), n: cards, total: fmtGb(fit.vram.totalBytes) })
            : t('{free} usable of {total} on {gpu}. Each row shows the weights on disk; the context window grows on top of them.', { free: fmtGb(fit.vram.budgetBytes), total: fmtGb(fit.vram.totalBytes), gpu: shortGpuName(fit.vram.name) || t('the card') })}
        </p>
      ) : null}
      <Command.List className="fs-palette__list">
        <Command.Empty className="fs-palette__empty">{shown.length ? t('No model matches.') : (freeOnly && routes.length ? t('No free model: every endpoint here is billed.') : t('No endpoint responds.'))}</Command.Empty>
        {[...byEndpoint.entries()].map(([endpoint, list]) => (
          <Command.Group key={endpoint} heading={endpoint} className="fs-palette__group">
            {list.map((route) => {
              // One lookup per row. `fitOf` answers nothing at all for a model
              // served from another machine: the size and the verdict are both
              // about the card in THIS box.
              const hint = fitOf(route, fit);
              const alias = hint ? aliasesOf(route.model, fit) : [];
              const size = fitSize(hint);
              const profile = profiles[route.endpointId];
              const explain = caps[route.id];
              const reasons = explain?.reasons ?? [];
              const isCurrent = route.id === current?.id;
              const freeVariant = !profile?.isLocal && route.model.toLowerCase().endsWith(':free');
              const hasTags = alias.length > 0 || Boolean(hint?.state) || Boolean(profile) || reasons.length > 0 || freeVariant;
              return (
                <Command.Item
                  key={route.id}
                  value={`${route.model} ${route.endpointName}`}
                  onSelect={() => {
                    onPick(route);
                    onOpenChange(false);
                  }}
                  onMouseEnter={() => requestCaps(route)}
                  onFocus={() => requestCaps(route)}
                  className="fs-palette__item fs-palette__item--model"
                  data-current={isCurrent || undefined}
                  aria-current={isCurrent ? 'true' : undefined}
                  data-testid={`model-${route.model}`}
                >
                  <span className="fs-palette__mark" aria-hidden="true">
                    {isCurrent ? <Check size={15} /> : <Cpu size={15} />}
                  </span>
                  <span className="fs-palette__body">
                    <span className="fs-palette__identity">
                      <span className="fs-palette__name">{route.model}</span>
                      {isCurrent && <span className="fs-palette__current">{t('Current')}</span>}
                      {size && (
                        <span className="fs-palette__size" title={hint?.note ?? t('{size} on disk. Approximate — the KV cache grows on top of it with the context window.', { size })}>
                          {size}
                        </span>
                      )}
                    </span>
                    {hasTags && (
                      <span className="fs-palette__tags">
                        {alias.length > 0 && (
                          <span className="fs-palette__alias" title={t('The same weights as {names}', { names: alias.join(', ') })}>
                            {t('same as {name}', { name: alias[0] })}
                          </span>
                        )}
                        {hint?.state && (
                          <span className="fs-palette__fit" data-fit={hint.state} title={hint.note}>
                            {t(FIT_WORD[hint.state])}
                          </span>
                        )}
                        {profile && (
                          <span
                            className="fs-palette__privacy"
                            data-local={profile.isLocal || undefined}
                            title={profile.isLocal ? `${costLabel(profile.cost)} · ${profile.backendLabel}` : costLabel(profile.cost)}
                          >
                            {profile.isLocal ? <Lock size={12} aria-hidden="true" /> : <Cloud size={12} aria-hidden="true" />}
                            {profile.cost === 'paid' && <Coins size={12} aria-hidden="true" />}
                          </span>
                        )}
                        {freeVariant && (
                          <span className="fs-palette__free" title={t('Zero-cost variant published by the provider')}>
                            {t('free')}
                          </span>
                        )}
                        {/* "who serves it" — Ollama vs llama.cpp vs a remote
                            API, right next to the privacy/cost badge. */}
                        {profile?.isLocal && profile.backend !== 'unknown' && (
                          <span className="fs-palette__backend" data-backend={profile.backend}>
                            {profile.backendLabel}
                          </span>
                        )}
                        {/* CMP-11 (INFORME V2 §3.10): each requested capability gets its
                            own badge, never a merged yes/no — `announced`/`unknown`
                            are shown, not hidden, and the tooltip carries the CAUSE
                            plus, for a `missing` one, which other model does meet it. */}
                        {reasons.length > 0 && (
                          <span className="fs-palette__caps">
                            {reasons.map((reason) => (
                              <span
                                key={reason.capability}
                                className="fs-palette__cap"
                                data-state={reason.state}
                                title={reason.alternatives.length
                                  ? `${reason.message} ${t('Alternatives: {names}', { names: reason.alternatives.join(', ') })}`
                                  : reason.message}
                              >
                                {FIT_EXPLAIN_CAP_LABEL[reason.capability] ?? reason.capability}
                              </span>
                            ))}
                          </span>
                        )}
                      </span>
                    )}
                  </span>
                </Command.Item>
              );
            })}
          </Command.Group>
        ))}
        <Command.Separator className="fs-palette__sep" alwaysRender />
        {onConnect && <Command.Item value="connect conectar provider proveedor claude API" onSelect={onConnect} className="fs-palette__item">
          <Plus size={15} aria-hidden="true" />{t('Connect an AI provider')}
        </Command.Item>}
        <Command.Item
          value={freeOnly ? 'free gratis show paid models de pago' : 'free gratis only solo gratis'}
          onSelect={toggleFreeOnly}
          className="fs-palette__item"
          data-testid="model-free-only"
          data-on={freeOnly || undefined}
          aria-pressed={freeOnly}
        >
          <Coins size={15} aria-hidden="true" />
          {freeOnly ? t('Free models only (on) — show paid ones too') : t('Free models only')}
        </Command.Item>
        {onRefresh && (
          <Command.Item value="refrescar modelos endpoints" onSelect={onRefresh} className="fs-palette__item" data-testid="model-refresh" disabled={refreshing}>
            <RefreshCw size={15} aria-hidden="true" />
            {refreshing ? t('Asking the endpoints…') : t('Refresh the model list')}
          </Command.Item>
        )}
      </Command.List>
    </Command.Dialog>
  );
}
