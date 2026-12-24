import { serverSaid } from '../../lib/server-said';
import { useCallback, useEffect, useState } from 'react';
import { Button } from '../../components';
import { NIGHT_CHANGED_EVENT, nightPlan, nightTonight, saveNightSettings, unmarkTonight, type NightMark, type NightPlan, type NightSettings } from '../../adapters/nightTurn';
import { getLang, locale, t } from '../../i18n';
import { Field, Select, Toggle } from './fields';
import '../night/night.css';

const hour = (seconds: number) => new Date(seconds * 1000).toLocaleString(locale(), { weekday: 'long', hour: '2-digit', minute: '2-digit' });

function standing(plan: NightPlan): string {
  if (plan.running) {
    if (plan.night?.waiting_for) return t('It waits while you use Faustus.');
    return plan.making ? t('Working on “{title}”.', { title: plan.making.title }) : t('Choosing what to finish.');
  }
  if (!plan.settings.enabled) return t('It is off.');
  if (plan.next.skipped) return t('Not tonight.');
  if (plan.night?.state === 'waiting_model') return t('It could not start: {why}.', { why: serverSaid(plan.night.reason ?? '') });
  return t('Next: {when}.', { when: hour(plan.next.start) });
}

const turnedInto = (m: NightMark) => m.convert?.label[getLang()] || m.convert?.to || '';

/** Settings → Agent: the night turn on or off, its hours, and what is marked for tonight. Every control saves at once. */
export function NightTurnSection({ say }: { say: (text: string) => void }) {
  const [plan, setPlan] = useState<NightPlan | null>(null);
  const [error, setError] = useState('');

  const load = useCallback(() => {
    nightPlan().then((p) => { setPlan(p); setError(''); }).catch((e: Error) => setError(e.message));
  }, []);
  useEffect(() => {
    load();
    window.addEventListener(NIGHT_CHANGED_EVENT, load);
    const timer = window.setInterval(load, 15000);
    return () => { window.removeEventListener(NIGHT_CHANGED_EVENT, load); window.clearInterval(timer); };
  }, [load]);

  const act = async (work: () => Promise<unknown>, done?: string) => {
    try {
      await work();
      if (done) say(done);
    } catch (e) {
      say((e as Error).message);
    }
    load();
  };
  const save = (patch: Partial<NightSettings>) => {
    if (plan) setPlan({ ...plan, settings: { ...plan.settings, ...patch } });
    void act(() => saveNightSettings(patch), t('Saved'));
  };

  const s = plan?.settings;
  return (
    <div className="fs-set__card" data-testid="night-turn-card">
      <div className="fs-set__row-between">
        <h3 className="fs-set__card-title">{t('Night turn')}</h3>
        {s && <Toggle id="night-enabled" checked={s.enabled} onChange={(enabled) => save({ enabled })} label={s.enabled ? t('On') : t('Off')} />}
      </div>
      {error && <p className="fs-set__err">{error}</p>}
      {plan && s && (
        <>
          <p className="fs-set__help" data-testid="night-standing">{standing(plan)}</p>
          <Field label={t('Hours')} htmlFor="night-start">
            <span className="fs-night-set__times">
              <input id="night-start" type="time" className="fs-field" value={s.start} disabled={!s.enabled} onChange={(e) => e.target.value && save({ start: e.target.value })} />
              {t('to#hours')}
              <input type="time" className="fs-field" aria-label={t('Ends')} value={s.end} disabled={!s.enabled} onChange={(e) => e.target.value && save({ end: e.target.value })} />
            </span>
          </Field>
          <Field label={t('Pieces, at most')} htmlFor="night-pieces">
            <Select id="night-pieces" value={String(s.max_pieces)} options={['1', '2', '3'].map((value) => ({ value, label: value }))} onChange={(v) => save({ max_pieces: Number(v) })} />
          </Field>
          <Field label={t('One suggestion a day')} htmlFor="night-suggestions">
            <Toggle id="night-suggestions" checked={s.suggestions} onChange={(suggestions) => save({ suggestions })} />
          </Field>
          <Field label={t('Allow paid models')} help={t('Off: it only uses models on your own machines.')} htmlFor="night-hosted">
            <Toggle id="night-hosted" checked={s.hosted_models} onChange={(hosted_models) => save({ hosted_models })} />
          </Field>
          {plan.queue.length > 0 && (
            <Field label={t('For tonight')}>
              <ul className="fs-night-set__queue">
                {plan.queue.map((m) => (
                  <li key={m.id}>
                    <span>
                      {m.title}
                      {turnedInto(m) && <small className="fs-night-set__into">{t('Turn into: {what}', { what: turnedInto(m) })}</small>}
                    </span>
                    <Button size="sm" variant="ghost" label={t('Remove')} onClick={() => void act(() => unmarkTonight(m.id))} />
                  </li>
                ))}
              </ul>
            </Field>
          )}
          <div className="fs-set__row-actions">
            {plan.running ? (
              <Button size="sm" label={t('Stop')} onClick={() => void act(() => nightTonight('stop'))} />
            ) : (
              <>
                {s.enabled && <Button size="sm" variant="ghost" label={plan.next.skipped ? t('Do it tonight after all') : t('Not tonight#action')} onClick={() => void act(() => nightTonight(plan.next.skipped ? 'resume' : 'skip'))} />}
                <Button size="sm" variant="ghost" label={t('Start now')} onClick={() => void act(() => nightTonight('start'))} testId="night-start-now" />
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}
