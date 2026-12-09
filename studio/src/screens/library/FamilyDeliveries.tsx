import { useEffect, useRef, useState } from 'react';
import { getJson, CLIENT_API_VERSION, CLIENT_VERSION_HEADER } from '../../adapters/api';
import { FamilyLink } from '../../components/FamilyLink';
import { ExampleActions } from './ExampleActions';
import { t, tn } from '../../i18n';

export interface Ref { uri: string; revision: string; locator?: string }
export interface Receipt { status: string; request_id: string; result?: Ref; retryable?: boolean; code?: string }
interface Delivery {
  actions?: { tool: string; receipt: Receipt }[];
  flow_id: string; origin: Ref; project: Ref; receipt: Receipt;
  example: { procedure: Ref; run: Ref; outputs: Ref[]; cases: unknown[]; checks: unknown[] };
}

export function ReferenceLink({ item, label }: { item: Ref; label: string }) {
  return <FamilyLink uri={item.uri} locator={item.locator} title={item.uri}>{label}</FamilyLink>;
}

function exampleDraft(row: Delivery) {
  const steps = [{ tool: 'learn_from_run', receipt: row.receipt }, ...(row.actions || [])];
  const pending = steps.find(step => step.receipt.status !== 'done');
  const confirmed = steps.filter(step => step.receipt.status === 'done').at(-1)?.receipt.result;
  const reference = (ref: Ref) => ref.uri + (ref.locator ? '#' + encodeURIComponent(ref.locator) : '') + ' (' + ref.revision + ')';
  const lines = [row.flow_id, 'hoard://faustus/example/' + encodeURIComponent(row.receipt.request_id), t('Origin') + ' · ' + reference(row.origin),
    t('Procedure') + ' · ' + reference(row.example.procedure)];
  if (confirmed) lines.push(t('Confirmed result') + ' · ' + reference(confirmed));
  if (pending) {
    const next = pending.receipt.retryable === false
      ? t('Blocked step') + ' · ' + pending.tool + ' · ' + (pending.receipt.code || pending.receipt.status)
      : t('Next step') + ' · ' + pending.tool + ' · family_delivery_resume ' + JSON.stringify({ request_id: pending.receipt.request_id });
    lines.push(next);
  }
  lines.push('family_example_context ' + JSON.stringify({ example_id: row.receipt.request_id, include_procedure: true }));
  return '/studio?' + new URLSearchParams({ draft: lines.join('\n') });
}

export function FamilyDeliveries({ selected, initialOpen }: { selected?: string; initialOpen?: boolean }) {
  const [open, setOpen] = useState(Boolean(selected || initialOpen));
  const arrival = useRef<HTMLElement | null>(null);
  const focused = useRef<string | undefined>(undefined);
  const [rows, setRows] = useState<Delivery[]>();
  const [failed, setFailed] = useState(false);
  const [revision, refresh] = useState(0);
  const [busy, setBusy] = useState<string>();
  const [retryError, setRetryError] = useState<string>();
  useEffect(() => {
    if (!open && !selected) return;
    const controller = new AbortController();
    setFailed(false);
    const query = selected ? '?' + new URLSearchParams({ request_id: selected }) : '';
    void getJson<{ deliveries: Delivery[] }>('/api/family/library/deliveries' + query, controller.signal)
      .then(answer => { if (!controller.signal.aborted) setRows(answer.deliveries); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [open, revision, selected]);
  useEffect(() => {
    if (selected && arrival.current && focused.current !== selected) {
      arrival.current.focus();
      arrival.current.scrollIntoView({ block: 'center' });
      focused.current = selected;
    }
  }, [rows, selected]);

  async function resume(id: string) {
    setBusy(id);
    setRetryError(undefined);
    try {
      const response = await fetch('/api/family/library/deliveries/resume?' + new URLSearchParams({ request_id: id }), {
        method: 'POST', headers: { [CLIENT_VERSION_HEADER]: CLIENT_API_VERSION },
      });
      if (!response.ok) throw Error('unavailable');
      refresh(n => n + 1);
    } catch { setRetryError(id); }
    finally { setBusy(undefined); }
  }
  return <details className="fs-family-library" open={selected || initialOpen ? true : undefined} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary data-testid="family-examples">{t('Procedure examples')}</summary>
    {open && <>
      {selected && <a className="fs-link" href="/library?type=family&examples=1">{t('All procedure examples')}</a>}
      {failed ? <p role="alert">{t('Could not read the procedure examples.')} {' '}
        <button className="fs-btn" onClick={() => refresh(n => n + 1)}>{t('Retry')}</button></p>
        : !rows ? <p role="status">{t('Loading…')}</p> : !rows.length && <p>{selected ? t('This procedure example is unavailable.') : t('No procedure examples received yet.')}</p>}
      {rows?.map(row => {
        const { flow_id, origin, receipt, example, actions } = row;
        return <article key={receipt.request_id} className="fs-card" ref={selected === receipt.request_id ? arrival : undefined}
          tabIndex={selected === receipt.request_id ? -1 : undefined}>
        <h3>{flow_id}</h3>
        <p><ReferenceLink item={origin} label={t('Origin')} /> · <ReferenceLink item={example.procedure} label={t('Procedure')} /> · <ReferenceLink item={example.run} label={t('Run')} /></p>
        <p>{tn(example.cases.length, '{n} case', '{n} cases')} · {tn(example.checks.length, '{n} check', '{n} checks')}</p>
        <ul>{example.outputs.map((item, i) => <li key={i}><ReferenceLink item={item} label={t('Output {n}', { n: i + 1 })} /></li>)}</ul>
        {receipt.status === 'done' && receipt.result
          ? <p><ReferenceLink item={receipt.result} label={t('Open archived example')} /> <small>{receipt.result.revision}</small></p>
          : <p role="status">{receipt.retryable === false ? t('The archive could not be verified.') : t('Pending step: archive the example in its project.')} {' '}
            {receipt.retryable !== false && <button className="fs-btn" disabled={busy !== undefined} onClick={() => void resume(receipt.request_id)}>
              {busy === receipt.request_id ? t('Saving…') : t('Resume')}</button>}</p>}
        {receipt.status === 'done' && receipt.result && <ExampleActions parent={receipt.request_id} actions={actions || []}
          archive={receipt.result} outputs={example.outputs}
          onChange={() => refresh(n => n + 1)} />}
        {retryError === receipt.request_id && <p role="alert">{t('Could not resume the archive. Try again.')}</p>}
        <a className="fs-btn" href={'/library?' + new URLSearchParams({ type: 'family', example: receipt.request_id })}>{t('Link to this example')}</a>
        <a className="fs-btn" href={exampleDraft(row)}>{t('Continue this example in chat')}</a>
      </article>; })}
    </>}
  </details>;
}
