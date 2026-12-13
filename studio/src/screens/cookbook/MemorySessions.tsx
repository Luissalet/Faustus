import { useState } from 'react';
import { testMemorySessions, type SessionReport } from '../../adapters/bench';
import { Button } from '../../components';
import { t } from '../../i18n';

export function MemorySessions() {
  const [report, setReport] = useState<SessionReport>();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const [cut, setCut] = useState('5');

  async function run() {
    setBusy(true);
    setReport(undefined);
    setFailed(false);
    try {
      setReport(await testMemorySessions());
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="fs-ck__sessions" aria-labelledby="memory-sessions-title">
      <h2 className="fs-ck__h" id="memory-sessions-title">{t('Memory across sessions')}</h2>
      <p className="fs-ck__note">
        {t('Check which facts a single search finds across six fictional conversations in Spanish. This local test uses no models or personal data.')}
      </p>
      <div className="fs-ck__serve-actions">
        <Button label={t('Test memory retrieval')} loading={busy} onClick={() => void run()} testId="memory-sessions-run" />
        {report && (
          <label className="fs-ck__serve-actions">
            {t('Search results per question')}
            <select className="fs-field" value={cut} onChange={(e) => setCut(e.target.value)} data-testid="memory-cut">
              {Object.keys(report.complete).map((k) => <option key={k} value={k}>{k}</option>)}
            </select>
          </label>
        )}
      </div>
      {failed && <p role="alert">{t('The memory test could not finish. Check the Python installation and try again.')}</p>}
      {report && (
        <>
          <p role="status" data-testid="memory-totals">
            {t('{count} of {total} questions have all required facts and no date errors.', { count: report.complete[cut], total: report.cases.length })}
            {' '}{t('Future or expired facts detected across all results: {n}.', { n: report.leaks })}
          </p>
          <ul className="fs-ck__list">
            {report.cases.map((probe) => {
              const missing = probe.missing[cut];
              return (
                <li className="fs-ck__item" key={probe.key}>
                  <details open={missing.length > 0 || probe.leaks.length > 0} data-testid={`memory-case-${probe.key}`}>
                    <summary>
                      <span className="fs-ck__badge" data-tone={probe.leaks.length ? 'danger' : missing.length ? 'warning' : 'ok'}>
                        {probe.expected.length - missing.length}/{probe.expected.length}
                      </span>
                      {' '}<span lang="es">{probe.as_of} · {probe.query}</span>
                    </summary>
                    <div className="fs-ck__item-body">
                      {[...probe.expected, ...probe.leaks].map((key) => {
                        const fact = report.evidence[key];
                        return (
                          <p key={key}>
                            <strong>{probe.leaks.includes(key) ? t('Outside the date range') : missing.includes(key) ? t('Missing fact') : t('Retrieved fact')}</strong>
                            {' · '}{fact.session} · {fact.date} · <span lang="es">{fact.text}</span>
                          </p>
                        );
                      })}
                    </div>
                  </details>
                </li>
              );
            })}
          </ul>
        </>
      )}
    </section>
  );
}
