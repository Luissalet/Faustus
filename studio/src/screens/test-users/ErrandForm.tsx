import { useState, type FormEvent } from 'react';
import { Button } from '../../components/Button';
import { t } from '../../i18n';
import type { Check, Errand } from './data';

type How = 'answer' | 'screen' | 'tool';

/** An errand as said to a person, and how to tell that it got done. */
export function ErrandForm({ errand, onSave, onCancel, onReset }: {
  errand?: Errand; onSave: (errand: Record<string, unknown>) => Promise<void>; onCancel: () => void; onReset?: () => void;
}) {
  const check = errand?.check ?? {};
  const [es, setEs] = useState(errand?.raw_es ?? '');
  const [en, setEn] = useState(errand?.raw_en ?? '');
  const [how, setHow] = useState<How>(check.tool ? 'tool' : check.answer ? 'answer' : 'screen');
  const [text, setText] = useState(check.answer ?? check.screen ?? '');
  const [tool, setTool] = useState(check.tool ?? '');
  const [args, setArgs] = useState(JSON.stringify(check.args ?? {}));
  const [has, setHas] = useState((check.has ?? []).join('\n'));
  const [off, setOff] = useState(errand?.off ?? false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    let next: Check;
    try {
      next = how === 'tool' ? { ...check, tool: tool.trim(), args: JSON.parse(args || '{}') as Record<string, unknown>, has: has.split('\n').map(row => row.trim()).filter(Boolean) } : { [how]: text.trim() };
    } catch { setError(t('The arguments are not valid JSON, for example {"filter": "all"}')); return; }
    if (how === 'tool') { delete next.answer; delete next.screen; }
    const id = errand?.id ?? ((es || en).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 32).replace(/-$/, '') || 'errand');
    setBusy(true); setError('');
    try { await onSave({ id, es, en, check: next, clicks: errand?.clicks ?? 0, off }); } catch (err) { setError(err instanceof Error ? err.message : String(err)); setBusy(false); }
  };

  return <form className="tu-form" onSubmit={event => void submit(event)}>
    <h2>{errand ? t('Edit errand') : t('New errand')}</h2>
    <label>{t('What they want to do, in Spanish')}<textarea rows={2} value={es} onChange={event => setEs(event.target.value)} autoFocus required={!en} /></label>
    <label>{t('In English')}<textarea rows={2} value={en} onChange={event => setEn(event.target.value)} /></label>
    <label>{t('It is done when')}<select value={how} onChange={event => setHow(event.target.value as How)}>
      <option value="screen">{t('a text shows on the screen')}</option><option value="answer">{t('they give the right answer')}</option><option value="tool">{t('one of the app’s tools says so')}</option></select></label>
    {how !== 'tool' ? <label>{t('Text or pattern')}<input value={text} onChange={event => setText(event.target.value)} required /></label> : <>
      <label>{t('Tool')}<input value={tool} onChange={event => setTool(event.target.value)} required /></label>
      <label>{t('Arguments')}<input value={args} onChange={event => setArgs(event.target.value)} /></label>
      <label>{t('What the answer must contain, one per line')}<textarea rows={2} value={has} onChange={event => setHas(event.target.value)} required /></label></>}
    <label className="tu-check"><input type="checkbox" checked={off} onChange={event => setOff(event.target.checked)} />{t('Put aside')}</label>
    {error && <p className="tu-notice" role="alert">{error}</p>}
    <div className="tu-actions"><Button type="submit" variant="primary" size="sm" label={t('Save errand')} loading={busy} />
      <Button size="sm" label={t('Cancel')} onClick={onCancel} />
      {onReset && <Button size="sm" variant="ghost" label={errand?.origin === 'own' ? t('Remove errand') : t('Back to the original')} onClick={onReset} />}</div>
  </form>;
}
