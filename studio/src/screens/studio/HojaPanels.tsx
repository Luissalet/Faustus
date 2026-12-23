import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { sheetColumnValues, type HojaChartData, type HojaColumnValues, type HojaRule } from '../../adapters/surfaces';
import { t } from '../../i18n';

/**
 * The small windows of Hoja: the list a filter is chosen from, what a range accepts, the fields of a summary and
 * the texts of a chart. Each one only asks; what it answers is an op the sheet runs.
 */

const AGGS: [string, string][] = [['sum', 'Sum'], ['avg', 'Average'], ['counta', 'Count'], ['distinct', 'Different values'], ['max', 'Maximum'], ['min', 'Minimum'], ['median', 'Median']];

/** Closes with Escape and when the person presses anywhere else. */
function Panel({ title, onClose, children, style, testId, onSubmit }: {
  title: string; onClose: () => void; children: ReactNode; style?: React.CSSProperties; testId: string; onSubmit: (data: FormData) => void;
}) {
  const ref = useRef<HTMLFormElement>(null);
  useEffect(() => {
    const down = (e: PointerEvent) => { if (!ref.current?.contains(e.target as Node)) onClose(); };
    const id = window.setTimeout(() => window.addEventListener('pointerdown', down), 0);
    return () => { window.clearTimeout(id); window.removeEventListener('pointerdown', down); };
  }, [onClose]);
  const submit = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); onSubmit(new FormData(e.currentTarget)); };
  return (
    <form ref={ref} className="fs-hj-panel" role="dialog" aria-label={title} style={style} data-testid={testId} onSubmit={submit}
      onKeyDown={(e) => { e.stopPropagation(); if (e.key === 'Escape') { e.preventDefault(); onClose(); } }}>
      <h3 className="fs-hj-panel-title">{title}</h3>
      {children}
    </form>
  );
}

function Actions({ onClose, label, extra }: { onClose: () => void; label?: string; extra?: ReactNode }) {
  return (
    <div className="fs-hj-prompt-actions">
      {extra}
      <button type="button" onClick={onClose}>{t('Cancel')}</button>
      <button type="submit" data-primary="1" data-testid="hoja-panel-ok">{label ?? t('Apply')}</button>
    </div>
  );
}

export function FilterPanel({ sheetId, tab, column, range, where, style, onClose, onApply, onClear, onSort }: {
  sheetId: string; tab: string; column: string; range: string; where: string; style: React.CSSProperties; onClose: () => void;
  onApply: (op: Record<string, unknown>) => void; onClear: (() => void) | null; onSort: (desc: boolean) => void;
}) {
  const [data, setData] = useState<HojaColumnValues | null>(null);
  const [off, setOff] = useState<Set<string>>(new Set());
  const [find, setFind] = useState('');
  const [cond, setCond] = useState(where);
  const [error, setError] = useState('');
  useEffect(() => {
    let live = true;
    sheetColumnValues(sheetId, tab, column, range).then((r) => { if (live) { setData(r); setOff(new Set(r.values.filter((v) => !v.on).map((v) => v.value))); } })
      .catch((e: Error) => { if (live) setError(e.message); });
    return () => { live = false; };
  }, [sheetId, tab, column, range]);
  const shown = useMemo(() => (data?.values ?? []).filter((v) => v.shown.toLowerCase().includes(find.trim().toLowerCase())), [data, find]);
  const allOn = shown.length > 0 && shown.every((v) => !off.has(v.value));
  const mark = (values: string[], on: boolean) => setOff((cur) => { const next = new Set(cur); for (const v of values) { if (on) next.delete(v); else next.add(v); } return next; });
  return (
    <Panel title={data?.header || t('Column {col}', { col: column })} onClose={onClose} style={style} testId="hoja-filter-panel" onSubmit={() => {
      if (cond.trim() && cond.trim() !== where) onApply({ column, range, where: cond.trim() });
      else if (cond.trim()) onClose();
      else onApply({ column, range, values: (data?.values ?? []).filter((v) => !off.has(v.value)).map((v) => v.value) });
    }}>
      <div className="fs-hj-panel-row">
        <button type="button" onClick={() => onSort(false)}>{t('Sort A to Z')}</button>
        <button type="button" onClick={() => onSort(true)}>{t('Sort Z to A')}</button>
      </div>
      <label>{t('Only where it is')}<input value={cond} onChange={(e) => setCond(e.target.value)} placeholder=">10" spellCheck={false} data-testid="hoja-filter-where" /></label>
      <fieldset disabled={cond.trim() !== ''}>
        <input type="search" value={find} onChange={(e) => setFind(e.target.value)} placeholder={t('Search the values')} aria-label={t('Search the values')} autoFocus />
        <label className="fs-hj-check"><input type="checkbox" checked={allOn} onChange={(e) => mark(shown.map((v) => v.value), e.target.checked)} />{t('All')}</label>
        <div className="fs-hj-values" data-testid="hoja-filter-values">
          {error && <p role="alert">{error}</p>}
          {shown.map((v) => (
            <label key={v.value} className="fs-hj-check"><input type="checkbox" checked={!off.has(v.value)} onChange={(e) => mark([v.value], e.target.checked)} />
              <span>{v.shown || t('(blank)')}</span><span className="fs-hj-count">{v.count}</span></label>
          ))}
          {data && data.total > data.values.length && <p>{t('{n} more: search or write a condition', { n: data.total - data.values.length })}</p>}
        </div>
      </fieldset>
      <Actions onClose={onClose} extra={onClear && <button type="button" onClick={onClear} data-testid="hoja-filter-clear">{t('Remove')}</button>} />
    </Panel>
  );
}

const RULE_TYPES: [HojaRule['type'], string][] = [['list', 'A list of values'], ['number', 'Number'], ['integer', 'Integer'], ['date', 'Date'], ['text', 'Text length'], ['formula', 'Formula']];

export function RulePanel({ range, rule, onClose, onApply, onClear }: {
  range: string; rule: HojaRule | null; onClose: () => void; onApply: (op: Record<string, unknown>) => void; onClear: (() => void) | null;
}) {
  const [type, setType] = useState<HojaRule['type']>(rule?.type ?? 'list');
  const given = rule?.source ?? (rule?.values ?? []).map(String).join('\n');
  return (
    <Panel title={t('What {range} accepts', { range })} onClose={onClose} testId="hoja-rule-panel" onSubmit={(d) => {
      const text = (k: string) => String(d.get(k) ?? '').trim();
      const op: Record<string, unknown> = { range, type, strict: d.get('strict') === 'on', ...(text('message') ? { message: text('message') } : {}) };
      if (type === 'list') {
        const lines = text('values').split('\n').map((x) => x.trim()).filter(Boolean);
        if (lines.length === 1 && /^(?:'[^']+'!|[\w.À-ÿ ]+!)?\$?[A-Za-z]{1,3}\$?\d*:\$?[A-Za-z]{1,3}\$?\d*$/.test(lines[0])) op.source = lines[0]; else op.values = lines;
      } else if (type === 'formula') op.formula = text('formula');
      else { if (text('min')) op.min = text('min'); if (text('max')) op.max = text('max'); }
      onApply(op);
    }}>
      <label>{t('Kind')}<select value={type} onChange={(e) => setType(e.target.value as HojaRule['type'])} data-testid="hoja-rule-type">{RULE_TYPES.map(([v, l]) => <option key={v} value={v}>{t(l)}</option>)}</select></label>
      {type === 'list' && <label>{t('One per line, or the range that has them (Lists!A2:A20)')}<textarea name="values" rows={5} defaultValue={given} autoFocus spellCheck={false} data-testid="hoja-rule-values" /></label>}
      {type === 'formula' && <label>{t('True when the value is fine')}<input name="formula" defaultValue={rule?.formula ?? '='} autoFocus spellCheck={false} /></label>}
      {type !== 'list' && type !== 'formula' && (
        <div className="fs-hj-panel-row">
          <label>{t('From')}<input name="min" type={type === 'date' ? 'date' : 'text'} inputMode="decimal" defaultValue={type === 'date' ? '' : rule?.min ?? ''} /></label>
          <label>{t('To')}<input name="max" type={type === 'date' ? 'date' : 'text'} inputMode="decimal" defaultValue={type === 'date' ? '' : rule?.max ?? ''} /></label>
        </div>
      )}
      <label>{t('What to say when it does not fit')}<input name="message" defaultValue={rule?.message ?? ''} /></label>
      <label className="fs-hj-check"><input type="checkbox" name="strict" defaultChecked={rule?.strict ?? true} />{t('Do not let anything else in')}</label>
      <Actions onClose={onClose} extra={onClear && <button type="button" onClick={onClear}>{t('Remove')}</button>} />
    </Panel>
  );
}

/** The dates of a column can be grouped, so the panel needs to know which columns hold them. */
export interface PivotField { name: string; date: boolean; number: boolean }

export function PivotPanel({ fields, range, onClose, onApply }: { fields: PivotField[]; range: string; onClose: () => void; onApply: (op: Record<string, unknown>) => void }) {
  const text = fields.find((f) => !f.date && !f.number)?.name ?? fields[0]?.name ?? '';
  const [rows, setRows] = useState<string[]>([text, '']);
  const [col, setCol] = useState(fields.find((f) => f.date)?.name ?? '');
  const [value, setValue] = useState(fields.find((f) => f.number)?.name ?? fields[0]?.name ?? '');
  const isDate = (name: string) => fields.some((f) => f.name === name && f.date);
  const by = (k: string, name: string) => isDate(name) && (
    <select name={k} defaultValue="month" aria-label={t('Group the dates by')}>
      <option value="day">{t('Day')}</option><option value="month">{t('Month')}</option><option value="quarter">{t('Quarter')}</option><option value="year">{t('Year')}</option>
    </select>
  );
  const pick = (name: string, value_: string, set: (v: string) => void, none: boolean, id: string) => (
    <select value={value_} onChange={(e) => set(e.target.value)} aria-label={name} data-testid={id}>
      {none && <option value="">{t('Nothing')}</option>}
      {fields.map((f) => <option key={f.name} value={f.name}>{f.name}</option>)}
    </select>
  );
  return (
    <Panel title={t('Summary of {range}', { range })} onClose={onClose} testId="hoja-pivot-panel" onSubmit={(d) => {
      const field = (name: string, k: string) => (isDate(name) ? { field: name, by: String(d.get(k) ?? 'month') } : { field: name });
      onApply({ source: range, rows: rows.filter(Boolean).map((r, i) => field(r, 'by' + i)), cols: col ? [field(col, 'byc')] : [], values: [{ field: value, agg: String(d.get('agg') ?? 'sum') }] });
    }}>
      <div className="fs-hj-field"><span>{t('A row for each')}</span><div className="fs-hj-panel-row">{pick(t('A row for each'), rows[0], (v) => setRows([v, rows[1]]), false, 'hoja-pivot-row')}{by('by0', rows[0])}</div></div>
      <div className="fs-hj-field"><span>{t('and within it')}</span><div className="fs-hj-panel-row">{pick(t('and within it'), rows[1], (v) => setRows([rows[0], v]), true, 'hoja-pivot-row2')}{by('by1', rows[1])}</div></div>
      <div className="fs-hj-field"><span>{t('A column for each')}</span><div className="fs-hj-panel-row">{pick(t('A column for each'), col, setCol, true, 'hoja-pivot-col')}{by('byc', col)}</div></div>
      <div className="fs-hj-field"><span>{t('In each cell')}</span><div className="fs-hj-panel-row">
        <select name="agg" defaultValue={fields.some((f) => f.number) ? 'sum' : 'counta'} aria-label={t('How it is worked out')} data-testid="hoja-pivot-agg">{AGGS.map(([v, l]) => <option key={v} value={v}>{t(l)}</option>)}</select>
        {pick(t('In each cell'), value, setValue, false, 'hoja-pivot-value')}</div></div>
      <Actions onClose={onClose} label={t('Create')} />
    </Panel>
  );
}

export function ChartPanel({ chart, onClose, onApply }: { chart: HojaChartData; onClose: () => void; onApply: (op: Record<string, unknown>) => void }) {
  return (
    <Panel title={t('Chart')} onClose={onClose} testId="hoja-chart-panel" onSubmit={(d) => onApply({
      id: chart.id, type: String(d.get('type')), title: String(d.get('title') ?? ''), x_title: String(d.get('x_title') ?? ''), y_title: String(d.get('y_title') ?? ''), legend: d.get('legend') === 'on',
    })}>
      <label>{t('Title')}<input name="title" defaultValue={chart.title} autoFocus data-testid="hoja-chart-title" /></label>
      <label>{t('Kind')}<select name="type" defaultValue={chart.type}>
        <option value="bar">{t('Bar chart')}</option><option value="line">{t('Line chart')}</option><option value="pie">{t('Pie chart')}</option><option value="scatter">{t('Scatter chart')}</option>
      </select></label>
      <label>{t('Horizontal axis')}<input name="x_title" defaultValue={chart.x_title ?? ''} /></label>
      <label>{t('Vertical axis')}<input name="y_title" defaultValue={chart.y_title ?? ''} /></label>
      <label className="fs-hj-check"><input type="checkbox" name="legend" defaultChecked={chart.legend !== false} />{t('Show the legend')}</label>
      <Actions onClose={onClose} />
    </Panel>
  );
}
