import { type FormEvent, useEffect, useState } from 'react';
import { Button } from '../../components';
import { loadRouterStatus, routeRequest, type RouteAnswer, type RouterStatus } from '../../adapters/toolRouter';
import { t } from '../../i18n';

const percent = (value: number) => `${Math.round(value * 100)}%`;

/** Settings → Tools: ask the model that chooses the tools, and see which one it is. */
export function ToolRouterPanel() {
  const [status, setStatus] = useState<RouterStatus | null>(null);
  const [text, setText] = useState('');
  const [answer, setAnswer] = useState<RouteAnswer | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    loadRouterStatus().then(setStatus).catch(() => setStatus(null));
  }, []);

  const run = async (work: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try {
      await work();
    } catch (e) {
      setError((e as Error).message || t('Something went wrong.'));
    } finally {
      setBusy(false);
    }
  };
  const ask = (event: FormEvent) => {
    event.preventDefault();
    if (text.trim() && !busy) void run(async () => setAnswer(await routeRequest(text.trim())));
  };

  if (!status) return null;
  return (
    <section className="fs-set__section" aria-labelledby="fs-set-tool-router" data-testid="tool-router">
      <header className="fs-set__section-head">
        <h2 id="fs-set-tool-router" className="fs-set__title">{t('Tool choice')}</h2>
      </header>
      <div className="fs-set__card">
        <p className="fs-set__help" data-testid="tool-router-status">
          {!status.in_use
            ? t('By words and descriptions: there is no trained model in use.')
            : `${t('Trained model')} · ${status.tools.toLocaleString()} ${t('tools')} · ${status.remembered.toLocaleString()} ${t('solved requests remembered')}`}
        </p>
        {status.in_use && (
          <form className="fs-set__form" onSubmit={ask}>
            <label className="fs-set__control">
              <span className="fs-set__label">{t('Try a request')}</span>
              <input type="text" value={text} onChange={(e) => setText(e.target.value)} />
            </label>
            <div className="fs-set__row-actions">
              <Button size="sm" variant="primary" type="submit" label={t('See its tools')} disabled={!text.trim() || busy} loading={busy} />
            </div>
          </form>
        )}
        {error && <p role="alert">{error}</p>}
        {answer && (
          <div data-testid="tool-router-answer">
            <p className="fs-set__help">
              {answer.offered.length === 0 ? t('Conversation: no tools would be offered.') : `${t('Certainty')} ${percent(answer.sure)}`} · {answer.ms.toFixed(0)} ms
              {answer.procedure ? ` · ${t('Procedure')}: ${answer.procedure.name}` : ''}
            </p>
            <ul className="fs-tools">
              {answer.tools.map((tool) => (
                <li key={tool.name} className="fs-tools__row">
                  <span className="fs-tools__text">
                    <strong>{tool.title}</strong>
                    <span className="fs-set__help">
                      {tool.app || 'Faustus'}
                      {answer.offered.includes(tool.name) ? '' : ` · ${t('not offered')}`}
                    </span>
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </section>
  );
}
