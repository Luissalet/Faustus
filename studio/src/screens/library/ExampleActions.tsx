import { useState } from 'react';
import { CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from '../../adapters/api';
import { t } from '../../i18n';
import { FamilyLink } from '../../components/FamilyLink';
import type { Receipt, Ref } from './FamilyDeliveries';

interface Action { tool: string; receipt: Receipt }
interface Props { parent: string; actions: Action[]; archive: Ref; outputs: Ref[]; onChange: () => void }

export function ExampleActions({ parent, actions, archive, outputs, onChange }: Props) {
  const [uri, setUri] = useState('');
  const [revision, setRevision] = useState('');
  const files = [...outputs.filter(ref => ref.uri.startsWith('hoard://atlas/file/')), archive];
  const [fileIndex, setFileIndex] = useState(0);
  const [first, setFirst] = useState('1');
  const [last, setLast] = useState('1');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  async function submit(tool: string, args: object) {
    setBusy(true);
    setError(false);
    try {
      const response = await fetch('/api/agent/call', { method: 'POST',
        headers: { 'Content-Type': 'application/json', [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
        body: JSON.stringify({ tool, arguments: args }),
      });
      if (!response.ok) throw Error();
      onChange();
    } catch { setError(true); }
    finally { setBusy(false); }
  }
  async function resume(id: string) {
    setBusy(true);
    setError(false);
    try {
      const response = await fetch('/api/family/library/deliveries/resume?' + new URLSearchParams({ request_id: id }),
        { method: 'POST', headers: { [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION } });
      if (!response.ok) throw Error();
      onChange();
    } catch { setError(true); }
    finally { setBusy(false); }
  }
  return <section>
    <details>
      <summary>{t('Compare procedures')}</summary>
      <form className="fs-family-library" onSubmit={event => {
        event.preventDefault();
        void submit('family_compare_procedures', { example_id: parent, other: { uri: uri.trim(), revision: revision.trim() } });
      }}>
        <label>{t('Other procedure address')} <input required value={uri} onChange={e => setUri(e.target.value)} /></label>
        <label>{t('Other revision')} <input required value={revision} onChange={e => setRevision(e.target.value)} /></label>
        <button className="fs-btn" disabled={busy}>{t('Compare with the same cases')}</button>
      </form>
    </details>
    <details>
      <summary>{t('Prepare a reading excerpt')}</summary>
      <form className="fs-family-library" onSubmit={event => {
        event.preventDefault();
        void submit('family_reading_excerpt', { example_id: parent, file: files[fileIndex], first_line: Number(first), last_line: Number(last) });
      }}>
        <label>{t('Source file')} <select value={fileIndex} onChange={e => setFileIndex(Number(e.target.value))}>
          {files.map((file, i) => <option value={i} key={i}>{file === archive ? t('Archived example') : file.uri}</option>)}
        </select></label>
        <label>{t('First line')} <input type="number" min="1" required value={first} onChange={e => setFirst(e.target.value)} /></label>
        <label>{t('Last line')} <input type="number" min={Number(first) || 1} required value={last} onChange={e => setLast(e.target.value)} /></label>
        <button className="fs-btn" disabled={busy}>{t('Prepare these lines')}</button>
      </form>
    </details>
    {actions.map(({ tool, receipt }) => <p key={receipt.request_id}>
      {receipt.status === 'done' && receipt.result
        ? <FamilyLink uri={receipt.result.uri} locator={receipt.result.locator}>{tool === 'prepare_reading_excerpt' ? t('Open reading excerpt') : t('Open comparison')}</FamilyLink>
        : <><span role="status">{tool === 'prepare_reading_excerpt' ? (receipt.code === 'revision_unavailable'
          ? t('The source revision is unavailable.') : t('Waiting for the reading excerpt.')) : receipt.status === 'pending' ? t('Waiting for the comparison.')
          : t('The comparison has no confirmed result yet.')}</span> {' '}
          {receipt.retryable !== false && <button className="fs-btn" disabled={busy} onClick={() => void resume(receipt.request_id)}>{t('Resume')}</button>}</>}
    </p>)}
    {busy && <p role="status">{t('Contacting the receiver…')}</p>}
    {error && <p role="alert">{t('Could not send this action. Check the addresses and revisions and retry.')}</p>}
  </section>;
}
