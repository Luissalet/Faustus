import { useEffect, useRef } from 'react';
import { Button } from '../../components';
import { useModelOfSparks } from '../../adapters/sparks';
import { t } from '../../i18n';

/**
 * Said before anything is written: the model this conversation uses is not there. `held` is whether Faustus keeps the
 * message in the composer (its endpoint is off) or takes it and answers when the model is back.
 */
export function ModelAway({ endpointId, model, held, onLoad, onBack }: { endpointId: string; model: string; held: boolean; onLoad: () => void; onBack: () => void }) {
  const state = useModelOfSparks(endpointId, model);
  const was = useRef(state);
  const back = useRef(onBack);
  back.current = onBack;
  useEffect(() => {
    const returned = was.current !== null && state === null;
    was.current = state;
    if (!returned) return;
    // Its endpoint is switched on a moment after the model answers.
    const timers = [0, 6_000, 20_000].map((ms) => window.setTimeout(() => back.current(), ms));
    return () => timers.forEach((timer) => window.clearTimeout(timer));
  }, [state]);
  if (!state) return null;
  const then = held ? t('What you write stays here.') : t('What you send is answered when it is back.');
  return (
    <div className="fs-studio__notice fs-model-away" role="status" data-state={state} data-testid="model-away">
      <span>{state === 'loading' ? t('The model is being loaded.') : t('The model is unloaded.')}<span className="fs-model-away__then"> {then}</span></span>
      {state === 'away' && <Button size="sm" label={t('Load the model')} onClick={onLoad} testId="model-away-load" />}
    </div>
  );
}
