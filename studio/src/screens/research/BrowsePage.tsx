import { useState } from 'react';
import { ChevronDown, FileSearch, Link, RefreshCw } from 'lucide-react';
import { Button } from '../../components';
import { useLang } from '../../i18n';
import './browse-page.css';

type Reading = {
  title: string; url: string; revision?: string; view: 'full' | 'changes' | 'unchanged'; truncated: boolean;
  items: { position: number; text: string }[]; moved: { from: number; to: number }[]; removed: number[];
};

export function BrowsePage({ onAdd }: { onAdd: (url: string) => void }) {
  const lang = useLang();
  const tr = (en: string, es: string) => lang === 'es' ? es : en;
  const [url, setUrl] = useState('');
  const [selector, setSelector] = useState('');
  const [wait, setWait] = useState('');
  const [result, setResult] = useState<Reading | null>(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const edit = (set: (value: string) => void, value: string) => {
    set(value);
    setResult(null);
    setError('');
  };
  const read = async (since?: string) => {
    setBusy(since ? 'changes' : 'full');
    setError('');
    try {
      const response = await fetch('/api/reach/browser', {
        method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'extract', url: url.trim(), selector: selector.trim() || undefined,
          wait_for: wait.trim() || undefined, since }),
      });
      const data = await response.json();
      if (!response.ok) {
        if (data.detail === 'invalid CSS selector') setError(tr('Check the CSS selectors.', 'Revisa los selectores CSS.'));
        else if (String(data.detail).includes('timed out')) setError(tr('Timed out waiting for the page or selector.', 'Se agotó la espera de la página o del selector.'));
        else setError(typeof data.detail === 'string' ? data.detail : tr('Check the URL and fields.', 'Revisa la URL y los campos.'));
        return;
      }
      setResult(data);
    } catch {
      setError(tr('Could not read the page.', 'No se pudo leer la página.'));
    } finally {
      setBusy('');
    }
  };
  return <details className="fs-browse">
    <summary data-testid="browse-open"><FileSearch size={16} aria-hidden="true" />
      {tr('Read a web page', 'Leer una página web')}<ChevronDown size={14} aria-hidden="true" /></summary>
    <form className="fs-browse__form" onSubmit={event => { event.preventDefault(); void read(); }}>
      <label className="fs-rs__setting">URL
        <input type="url" required maxLength={2048} className="fs-field" data-testid="browse-url" placeholder="https://…" value={url}
          disabled={!!busy} onChange={event => edit(setUrl, event.target.value)} />
      </label>
      <div className="fs-browse__fields">
        <label className="fs-rs__setting">{tr('Extract by CSS selector', 'Extraer por selector CSS')}
          <input className="fs-field" data-testid="browse-selector" placeholder={tr('Optional · e.g. article h2', 'Opcional · p. ej. article h2')}
            value={selector} maxLength={1000} disabled={!!busy} onChange={event => edit(setSelector, event.target.value)} />
        </label>
        <label className="fs-rs__setting">{tr('Wait for a visible element', 'Esperar un elemento visible')}
          <input className="fs-field" data-testid="browse-wait" placeholder={tr('Optional · e.g. #ready', 'Opcional · p. ej. #listo')}
            value={wait} maxLength={1000} disabled={!!busy} onChange={event => edit(setWait, event.target.value)} />
        </label>
      </div>
      <div className="fs-inline">
        <Button type="submit" size="sm" label={tr('Read page', 'Leer página')} loading={busy === 'full'} disabled={!url.trim() || !!busy} testId="browse-read" />
        {result?.revision && <Button size="sm" icon={RefreshCw} label={tr('Check changes', 'Consultar cambios')}
          testId="browse-changes" loading={busy === 'changes'} disabled={!!busy} onClick={() => void read(result.revision)} />}
      </div>
    </form>
    {error && <p role="alert">{error}</p>}
    {result && <div className="fs-browse__result" data-testid="browse-result">
      <strong>{result.title || result.url}</strong>
      {result.title && <small>{result.url}</small>}
      <div role="status">{result.view === 'unchanged' ? tr('No changes.', 'Sin cambios.')
        : result.view === 'changes' ? tr('Changes since the last read', 'Cambios desde la última lectura')
        : result.truncated ? tr('Partial text. Narrow the selector to compare.', 'Texto parcial. Acota el selector para comparar.')
        : result.items.length ? tr('Current text', 'Texto actual') : tr('No matches.', 'Sin coincidencias.')}</div>
      {!!result.items.length && <ol>{result.items.map(row => <li value={row.position} key={row.position}>{row.text}</li>)}</ol>}
      {!!result.removed.length && <small>{tr('Removed positions', 'Posiciones retiradas')} · {result.removed.join(', ')}</small>}
      {!!result.moved.length && <small>{tr('Moved positions', 'Cambios de posición')} · {result.moved.map(m => m.from + ' → ' + m.to).join(', ')}</small>}
      <Button variant="ghost" size="sm" icon={Link} testId="browse-add" label={tr('Add link to question', 'Añadir enlace a la consulta')} onClick={() => onAdd(result.url)} />
    </div>}
  </details>;
}
