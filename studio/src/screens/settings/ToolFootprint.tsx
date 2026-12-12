import { Gauge, ShieldAlert } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Button, EmptyState, Skeleton } from '../../components';
import {
  compareToolFootprints,
  type FootprintComparison,
  footprintSourceLabel,
  loadToolFootprint,
  type ToolFootprintReport,
} from '../../adapters/toolFootprint';
import { t } from '../../i18n';

/**
 * Settings → Tools: read-only view of GET /api/tools/footprint so the
 * catalogue can be thinned with evidence (OBJ-56 / FAUSTUS §277).
 */

function displaySource(source: string, name?: string): string {
  const label = footprintSourceLabel(source, name);
  // Only translate the Built-in label; MCP server ids stay as-is (Claude #300 CHANGES).
  return source === 'builtin' ? t(label) : label;
}

function toolsWord(n: number): string {
  return n === 1 ? t('tool') : t('tools');
}

function SavedFootprintComparison() {
  const [files, setFiles] = useState<{ before?: File; after?: File }>({});
  const [report, setReport] = useState<FootprintComparison | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [limit, setLimit] = useState(25);
  const compare = async () => {
    if (!files.before || !files.after || busy) return;
    setBusy(true);
    setReport(null);
    setError('');
    setLimit(25);
    try {
      if (Math.max(files.before.size, files.after.size) > 8 * 1024 * 1024) {
        setError(t('Choose files of up to 8 MiB each.'));
        return;
      }
      const pair = await Promise.all([files.before, files.after].map(async file => JSON.parse(await file.text())));
      setReport(await compareToolFootprints(pair[0], pair[1]));
    } catch (e) {
      const status = (e as { status?: number }).status;
      setError(e instanceof SyntaxError || status === 422
        ? t('Choose two complete tools/list JSON files with a name and inputSchema for each tool.')
        : t('Could not compare saved catalogues.'));
    } finally {
      setBusy(false);
    }
  };
  const labels = { added: t('New tool'), removed: t('Removed tool'), changed: t('Changed tool') };
  return (
    <div className="fs-set__card" data-testid="saved-footprints">
      <h3 className="fs-set__card-title">{t('Compare saved catalogues')}</h3>
      <p className="fs-set__help">{t('Faustus compares two tools/list JSON files without opening apps or saving the definitions. Up to 2000 tools per file.')}</p>
      <div className="fs-set__grid2 fs-set__form">
        {(['before', 'after'] as const).map(side => (
          <label key={side} className="fs-set__control">
            <span className="fs-set__label">{side === 'before' ? t('Before') : t('After')}</span>
            <input type="file" accept=".json,application/json" disabled={busy}
              onChange={event => {
                setFiles({ ...files, [side]: event.target.files?.[0] });
                setError('');
                setReport(null);
              }} />
          </label>
        ))}
      </div>
      <div className="fs-set__row-actions">
        <Button size="sm" variant="primary" label={t('Compare')} onClick={() => void compare()}
          disabled={!files.before || !files.after || busy} loading={busy} />
      </div>
      {error && <p role="alert">{error}</p>}
      {report && (
        <div data-testid="saved-differences" style={{ overflowWrap: 'anywhere' }}>
          <p role="status">
            <strong>{report.before.count} → {report.after.count}</strong> {t('tools')} ·{' '}
            <strong>{report.before.tokens.toLocaleString()} → {report.after.tokens.toLocaleString()}</strong> {t('estimated tokens')}
          </p>
          {report.repeated_names.length > 0 && (
            <p className="fs-set__help">
              {t('Repeated names are counted together without pairing individual definitions.')} {' '}
              {report.repeated_names.map(r => `${r.name} (${r.before} → ${r.after})`).join(', ')}
            </p>
          )}
          {report.collision_changes.map(c => (
            <p key={c.short_name} className="fs-set__help">
              <strong>{!c.before.length ? t('New name collision') : !c.after.length ? t('Resolved name collision') : t('Name collisions')} · {c.short_name}</strong>{' '}
              {c.before.join(', ')}{c.before.length > 0 && c.after.length > 0 && ' → '}{c.after.join(', ')}
            </p>
          ))}
          {report.changes.length === 0 && <p>{t('No changes')}</p>}
          <ul className="fs-tools">
            {report.changes.slice(0, limit).map(row => (
              <li key={row.name} className="fs-tools__row">
                <span className="fs-tools__text">
                  <strong>{labels[row.kind]} · <code>{row.name}</code> · {row.token_delta > 0 ? '+' : ''}{row.token_delta} {t('tokens')}</strong>
                  <span className="fs-set__help">
                    {t('Schema bytes')} {row.before.schema_bytes} → {row.after.schema_bytes} ·{' '}
                    {t('Description bytes')} {row.before.description_bytes} → {row.after.description_bytes}
                  </span>
                  {row.schema_changed && <span>{t('Input schema changed')}</span>}
                  {row.description_changed && <span>{t('Description changed')}</span>}
                  {!!row.required_added?.length && <span>{t('Now required')} · {row.required_added.join(', ')}</span>}
                  {!!row.required_removed?.length && <span>{t('No longer required')} · {row.required_removed.join(', ')}</span>}
                </span>
              </li>
            ))}
          </ul>
          {limit < report.changes.length && (
            <Button size="sm" variant="secondary" label={t('Show more')} onClick={() => setLimit(limit + 25)} />
          )}
        </div>
      )}
    </div>
  );
}

export function ToolFootprintPanel() {
  const [report, setReport] = useState<ToolFootprintReport | null>(null);
  const [failedStatus, setFailedStatus] = useState<number | 'other' | null>(null);

  const load = () =>
    loadToolFootprint({ top: 15 })
      .then((d) => {
        setReport(d);
        setFailedStatus(null);
      })
      .catch((e: unknown) => {
        setFailedStatus((e as { status?: number })?.status ?? 'other');
        setReport(null);
      });

  useEffect(() => {
    void load();
  }, []);

  if (failedStatus === 401 || failedStatus === 403) {
    return (
      <EmptyState
        tone="denied"
        title={t('Administrators only')}
        body={t('This account cannot see the tool footprint.')}
      />
    );
  }
  if (failedStatus === 426) {
    return (
      <EmptyState
        tone="incompatible"
        title={t('This client is out of date')}
        body={t('Update Faustus before browsing the tool footprint.')}
      />
    );
  }
  if (failedStatus === 'other') {
    return (
      <EmptyState
        icon={ShieldAlert}
        tone="error"
        title={t('Could not read the tool footprint.')}
        body={t('GET /api/tools/footprint failed.')}
        primaryAction={{ label: t('Try again'), onClick: () => void load() }}
      />
    );
  }

  const threshold = report?.thresholds.oversized_description_tokens ?? 250;

  return (
    <section className="fs-set__section" aria-labelledby="fs-set-tool-footprint" data-testid="tool-footprint">
      <header className="fs-set__section-head">
        <div>
          <h2 id="fs-set-tool-footprint" className="fs-set__title">{t('Tool footprint')}</h2>
          <p className="fs-prose">
            {t(
              'How much of the prompt the tool catalogue costs, by origin. Name collisions and near-duplicate descriptions are listed so the catalogue can be thinned. Nothing here changes permissions.',
            )}
          </p>
        </div>
      </header>

      <SavedFootprintComparison />
      {report === null ? (
        <Skeleton label={t('Loading')} count={4} height="44px" />
      ) : report.count === 0 ? (
        <EmptyState icon={Gauge} title={t('No tools in the catalogue.')} body="" />
      ) : (
        <>
          <div className="fs-set__card" data-testid="tool-footprint-summary">
            <p className="fs-set__help">
              <strong>{report.count}</strong> {toolsWord(report.count)} ·{' '}
              <strong>{report.total_tokens.toLocaleString()}</strong> {t('tokens total')} ·{' '}
              <strong>{report.offered_tokens.toLocaleString()}</strong> {t('offered up front')}
              {report.deferred_tokens > 0
                ? ` · ${report.deferred_tokens.toLocaleString()} ${t('deferred')}`
                : ''}
              {report.hidden_tokens > 0
                ? ` · ${report.hidden_tokens.toLocaleString()} ${t('hidden twins')}`
                : ''}
            </p>
          </div>

          <div className="fs-set__card" data-testid="tool-footprint-sources">
            <h3 className="fs-set__card-title">{t('By source')}</h3>
            {report.by_source.length === 0 ? (
              <p className="fs-set__help">{t('No sources.')}</p>
            ) : (
              <ul className="fs-tools">
                {report.by_source.map((bucket) => (
                  <li key={bucket.source} className="fs-tools__row">
                    <span className="fs-tools__text">
                      <strong>{displaySource(bucket.source, bucket.label)}</strong>
                      <span className="fs-set__help">
                        {bucket.tools} {toolsWord(bucket.tools)} · {bucket.tokens.toLocaleString()} {t('tokens')}
                        {bucket.share != null
                          ? ` · ${Math.round(bucket.share * 100)}%`
                          : ''}
                      </span>
                    </span>
                    <code className="fs-tools__id">{bucket.source}</code>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="fs-set__card" data-testid="tool-footprint-collisions">
            <h3 className="fs-set__card-title">{t('Name collisions')}</h3>
            {report.name_collisions.length === 0 ? (
              <p className="fs-set__help">{t('No short names published by more than one source.')}</p>
            ) : (
              <ul className="fs-tools">
                {report.name_collisions.map((row) => (
                  <li key={row.short_name} className="fs-tools__row">
                    <span className="fs-tools__text">
                      <strong>
                        <code>{row.short_name}</code>
                      </strong>
                      <span className="fs-set__help">
                        {row.tools.join(', ')} · {row.sources.join(', ')} ·{' '}
                        {row.tokens.toLocaleString()} {t('tokens')}
                      </span>
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="fs-set__card" data-testid="tool-footprint-near">
            <h3 className="fs-set__card-title">{t('Near-duplicate descriptions')}</h3>
            {report.near_duplicates.length === 0 ? (
              <p className="fs-set__help">{t('No near-duplicate description pairs.')}</p>
            ) : (
              <ul className="fs-tools">
                {report.near_duplicates.map((pair) => (
                  <li key={`${pair.a}|${pair.b}`} className="fs-tools__row">
                    <span className="fs-tools__text">
                      <strong>
                        <code>{pair.a}</code> ↔ <code>{pair.b}</code>
                      </strong>
                      <span className="fs-set__help">
                        {t('similarity')} {pair.similarity}
                        {pair.same_source ? ` · ${t('same source')}` : ''} ·{' '}
                        {pair.tokens.toLocaleString()} {t('tokens')}
                      </span>
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="fs-set__card" data-testid="tool-footprint-oversized">
            <h3 className="fs-set__card-title">
              {t('Long descriptions')} (&gt;{threshold} {t('tokens')})
            </h3>
            {report.oversized_descriptions.length === 0 ? (
              <p className="fs-set__help">
                {t('No descriptions over the trim threshold.')}
              </p>
            ) : (
              <ul className="fs-tools">
                {report.oversized_descriptions.map((row) => (
                  <li key={`${row.source}:${row.name}`} className="fs-tools__row">
                    <span className="fs-tools__text">
                      <strong>
                        <code>{row.name}</code>
                      </strong>
                      <span className="fs-set__help">
                        {displaySource(row.source, row.source_label)} · {row.description_tokens}{' '}
                        {t('description tokens')}
                      </span>
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </>
      )}
    </section>
  );
}
