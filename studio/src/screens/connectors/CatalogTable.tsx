import { useCallback, useEffect, useMemo, useState } from 'react';
import { Button } from '../../components';
import { addFamilyConnectors, catalogSummary, type CatalogApp, type CatalogSummary, type FamilyAdoption } from '../../adapters/connectors';
import { locale, t } from '../../i18n';

/**
 * What each app adds to the tool catalogue. An app that now lives inside
 * another one has no row of its own: its host's row names it, because that is
 * where its tools are listed and who answers when an old name is called.
 */

const STATE_TEXT: Record<CatalogApp['state'], string> = {
  ready: 'Connected',
  on_demand: 'Connects when used',
  connecting: 'Connecting…',
  off: 'Off',
  error: 'Not answering',
};
const STATE_TONE: Record<CatalogApp['state'], string> = { ready: 'ok', on_demand: 'muted', connecting: 'warn', off: 'muted', error: 'bad' };

interface Row extends CatalogApp {
  includes: string[];
}

function rowsOf(view: CatalogSummary): Row[] {
  const byHost = new Map<string, CatalogApp[]>();
  for (const app of view.apps) {
    if (app.part_of) byHost.set(app.part_of, [...(byHost.get(app.part_of) ?? []), app]);
  }
  const hosts = new Set(view.apps.filter((a) => !a.part_of).map((a) => a.name));
  return view.apps
    // Folded with nothing left of its own: the host's row says it all.
    .filter((app) => !app.part_of || !hosts.has(app.part_of) || (app.enabled && app.tools > 0))
    .map((app) => ({ ...app, includes: app.part_of ? [] : (byHost.get(app.name) ?? []).filter((a) => a.aliased_tools > 0).map((a) => a.name) }))
    .sort((a, b) => Number(a.state === 'off') - Number(b.state === 'off') || b.tools - a.tools || a.name.localeCompare(b.name));
}

export function CatalogTable({ onNotice, onChanged }: { onNotice: (msg: string) => void; onChanged: () => void }) {
  const [view, setView] = useState<CatalogSummary | null>(null);
  const [failed, setFailed] = useState('');
  const [adding, setAdding] = useState(false);
  const [skipped, setSkipped] = useState<FamilyAdoption['skipped']>([]);

  const load = useCallback(() => {
    catalogSummary()
      .then((d) => {
        setView(d);
        setFailed('');
      })
      .catch((e: Error) => setFailed(e.message));
  }, []);
  useEffect(load, [load]);

  const rows = useMemo(() => (view ? rowsOf(view) : []), [view]);
  const number = useMemo(() => new Intl.NumberFormat(locale()), []);

  const add = async () => {
    setAdding(true);
    try {
      const r = await addFamilyConnectors();
      const left = r.skipped.filter((app) => app.needs);
      setSkipped(left);
      if (!r.ok) onNotice(t('The Hub does not answer.'));
      else if (r.added.length === 0) { if (!left.length) onNotice(t('Every installed app has its connector.')); }
      else onNotice(t('Connected: {name}', { name: r.added.map((a) => a.name).join(', ') }));
      load();
      if (r.added.length) onChanged();
    } catch (e) {
      onNotice((e as Error).message);
    } finally {
      setAdding(false);
    }
  };

  if (failed) return <p className="fs-set__help" role="alert">{failed}</p>;
  if (!view) return <p className="fs-set__help">{t('Loading')}</p>;
  return (
    <section className="fs-catalog" aria-label={t('Tools per app')} data-testid="catalog-table">
      <div className="fs-catalog__head">
        <span data-testid="catalog-total">
          {t('{n} tools', { n: number.format(view.totals.tools) })}
          {view.totals.shared > 0 && ` · ${t('{n} common to several apps', { n: view.totals.shared })}`}
        </span>
        <Button size="sm" variant="secondary" label={t('Look for missing apps')} loading={adding} onClick={() => void add()} testId="catalog-add-family" />
      </div>
      {skipped.map((app) => <p key={app.preset_id} role="status" className="fs-catalog__state" data-tone="warn" data-testid="catalog-skipped">
        {app.needs === 'folder' ? t('{name} has no connector: its folder is not known.', { name: app.name ?? app.preset_id }) : t('{name} has no connector: something of it is not set.', { name: app.name ?? app.preset_id })}
      </p>)}
      <table className="fs-catalog__table">
        <thead>
          <tr>
            <th scope="col">{t('App')}</th>
            <th scope="col" className="fs-catalog__n">{t('Tools')}</th>
            <th scope="col">{t('State')}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((app) => (
            <tr key={app.server_id} data-testid="catalog-row" data-state={app.state}>
              <th scope="row">
                {app.name}
                {app.includes.length > 0 && <span className="fs-catalog__note">{t('Includes {names}', { names: app.includes.join(', ') })}</span>}
                {app.part_of && <span className="fs-catalog__note">{t('Now part of {name}', { name: app.part_of })}</span>}
              </th>
              <td className="fs-catalog__n">{app.state === 'off' ? '–' : number.format(app.tools)}</td>
              <td>
                <span className="fs-catalog__state" data-tone={STATE_TONE[app.state]} title={app.error || undefined}>{t(STATE_TEXT[app.state])}</span>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
