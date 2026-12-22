import { ArrowLeft, ChevronRight, Play, Square, Trash2 } from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { getJson } from '../../adapters/api';
import { Button } from '../../components/Button';
import { t, type Lang } from '../../i18n';
import { copy, modelKey, root, type Copy, type Model } from './data';
import type { Mutate } from './Forms';

type Group = 'practice' | 'reserved';
interface Marks { errands: number; passed: number; score: number | null; seconds?: number; tokens?: number; calls?: number }
interface Round {
  name: string; model: string; house: string; created: number; state: 'running' | 'completed' | 'stopped' | 'failed' | 'interrupted';
  error?: string | null; total: number; done: number; now: string;
  marks: Record<Group, { all: Marks; subjects: Record<string, Marks> }> & { not_set: { case: string; error: string }[] };
}
interface Errand {
  id: string; subject: string; group: Group; apps: string[]; title: Copy; ask: Copy; trap: Copy;
  checks: { id: string; says: Copy; points: number; must: boolean }[];
}
interface Overview { subjects: Record<string, Copy>; errands: Errand[]; rounds: Round[]; house: string; running: string; models: Model[] }
interface Sat {
  case: string; state: string; error: string; passed: boolean; score: number | null; answer: string; stopped: string; asked: string[];
  seconds?: number; rounds?: number; tokens?: { input?: number; output?: number };
  checks: { id: string; passed: boolean; says: Copy; found: string }[];
  calls: { app: string; tool: string; ok: boolean | null; arguments: unknown; result: string }[];
}

const groups: [Group, string][] = [['practice', 'Practice'], ['reserved', 'Reserved for measuring']];
const states: Record<Round['state'], string> = {
  running: 'Running#round', completed: 'Completed#round', stopped: 'Stopped', failed: 'Failed#round', interrupted: 'Interrupted#round',
};
const at = (name: string) => '/rounds/' + encodeURIComponent(name);

function useRound(name: string, version: number) {
  const [rows, setRows] = useState<Record<string, Sat>>({});
  useEffect(() => {
    setRows(current => name ? current : {});
    if (!name) return;
    const ctl = new AbortController();
    void getJson<{ errands: Sat[] }>(root + at(name), ctl.signal)
      .then(value => setRows(Object.fromEntries(value.errands.map(row => [row.case, row]))))
      .catch(() => { if (!ctl.signal.aborted) setRows({}); });
    return () => ctl.abort();
  }, [name, version]);
  return rows;
}

function MarkCell({ marks, before, lang }: { marks?: Marks; before?: Marks; lang: Lang }) {
  if (!marks?.errands) return <td>—</td>;
  const score = (value: Marks) => value.score?.toLocaleString(lang, {maximumFractionDigits: 1});
  return <td>{before?.errands ? score(before) + ' → ' : ''}<strong>{score(marks)}</strong>
    <small>{before?.errands ? `${before.passed}/${before.errands} → ` : ''}{marks.passed}/{marks.errands}</small></td>;
}

function StartForm({ data, busy, mutate, lang, started }: {
  data: Overview; busy: boolean; mutate: Mutate; lang: Lang; started: (name: string) => void;
}) {
  const models = data.models.filter(item => item.available);
  const [name, setName] = useState('');
  const [house, setHouse] = useState(data.house);
  const [choice, setChoice] = useState('');
  const [group, setGroup] = useState<'' | Group>('');
  const model = models.find(item => modelKey(item) === choice) ?? models[0];
  return <form className="dojo-launch" onSubmit={event => {
    event.preventDefault();
    if (model) void mutate('/rounds', {name, house, endpoint_id: model.endpoint_id, model: model.model, group, language: lang}, id => started(id ?? name));
  }}>
    <label>{t('Name of the round')}<input required maxLength={60} value={name} onChange={event => setName(event.target.value)} /></label>
    <label>{t('Folder of the practice house')}<input required value={house} onChange={event => setHouse(event.target.value)} /></label>
    <label>{t('Local model')}<select value={model ? modelKey(model) : ''} disabled={!model} onChange={event => setChoice(event.target.value)}>
      {!model && <option value="">{t('No local model is available.')}</option>}
      {models.map(item => <option key={modelKey(item)} value={modelKey(item)}>{item.model} · {item.label}</option>)}
    </select></label>
    <label>{t('Errands')}<select value={group} onChange={event => setGroup(event.target.value as '' | Group)}>
      <option value="">{t('All')}</option>
      {groups.map(([key, label]) => <option key={key} value={key}>{t(label)}</option>)}
    </select></label>
    <Button type="submit" icon={Play} variant="primary" label={t('Start the round')} disabled={busy || !model || !!data.running} />
  </form>;
}

function ErrandView({ errand, sat, before, lang }: { errand: Errand; sat?: Sat; before?: Sat; lang: Lang }) {
  const checks = sat?.checks.length ? sat.checks : errand.checks.map(check => ({...check, passed: null, found: ''}));
  return <div className="dojo-exam-detail">
    <header className="dojo-section-heading"><div><h2>{copy(errand.title, lang)}</h2>
      <p className="dojo-meta">{errand.apps.join(' + ')} · {t(groups.find(([key]) => key === errand.group)![1])}</p></div>
      {sat?.score != null && <strong className="dojo-score">{sat.score.toLocaleString(lang)}<small>/10{before?.score != null && ` · ${t('before {n}', {n: before.score.toLocaleString(lang)})}`}</small></strong>}
    </header>
    <p className="dojo-content">{copy(errand.ask, lang)}</p>
    <p className="dojo-meta">{t('Easy to get wrong')} · {copy(errand.trap, lang)}</p>
    {sat?.state === 'invalid' && <p role="alert" className="dojo-error">{t('It could not be prepared')} · {sat.error}</p>}
    <ul className="dojo-checks">{checks.map(check => <li key={check.id}>
      {check.passed !== null && <span className="dojo-status" data-state={check.passed ? 'passed' : 'failed'}>{t(check.passed ? 'Met#check' : 'Not met')}</span>}
      {copy(check.says, lang)}
    </li>)}</ul>
    {sat && <p className="dojo-meta">
      {sat.seconds != null && <span>{t('{n} seconds', {n: Math.round(sat.seconds).toLocaleString(lang)})}</span>}
      {sat.rounds != null && <span>{t('{n} rounds', {n: sat.rounds})}</span>}
      {sat.tokens && <span>{t('{input} input · {output} output tokens', {input: (sat.tokens.input ?? 0).toLocaleString(lang), output: (sat.tokens.output ?? 0).toLocaleString(lang)})}</span>}
      {sat.stopped && <span>{t(sat.stopped === 'time' ? 'Time limit' : 'Stopped')}</span>}
    </p>}
    {sat?.answer && <details open><summary className="fs-sum">{t('What it answered')}</summary><p className="dojo-content">{sat.answer}</p></details>}
    {!!sat?.calls.length && <details><summary className="fs-sum">{t('What it did')} · {sat.calls.length}</summary>
      {sat.calls.map((call, index) => <details key={index} className="dojo-tool">
        <summary><code>{call.app ? call.app + ' · ' : ''}{call.tool}</code>{call.ok === false && <> · {t('Failed#round')}</>}</summary>
        <pre>{typeof call.arguments === 'string' ? call.arguments : JSON.stringify(call.arguments, null, 2)}{'\n\n'}{call.result}</pre>
      </details>)}</details>}
  </div>;
}

export function Errands({ lang, busy, mutate }: { lang: Lang; busy: boolean; mutate: Mutate }) {
  const [data, setData] = useState<Overview>();
  const [error, setError] = useState(false);
  const [version, setVersion] = useState(0);
  const [chosen, setChosen] = useState('');
  const [against, setAgainst] = useState('');
  const [errandId, setErrandId] = useState('');
  const [open, setOpen] = useState(false);
  const load = useCallback((signal?: AbortSignal) => getJson<Overview>(root + '/rounds', signal)
    .then(value => { setData(value); setError(false); setVersion(n => n + 1); })
    .catch(() => { if (!signal?.aborted) setError(true); }), []);
  const running = data?.running ?? '';
  useEffect(() => {
    const ctl = new AbortController();
    if (!busy) void load(ctl.signal);
    return () => ctl.abort();
  }, [load, busy]);
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => void load(), 5000);
    return () => window.clearInterval(timer);
  }, [running, load]);
  const round = data?.rounds.find(item => item.name === chosen) ?? data?.rounds[0];
  const other = data?.rounds.find(item => item.name === against && item.name !== round?.name);
  const sat = useRound(round?.name ?? '', version);
  const before = useRound(other?.name ?? '', version);
  const subjects = useMemo(() => Object.entries(data?.subjects ?? {}), [data]);
  if (error) return <p role="alert" className="dojo-error">{t('Could not load the errands.')}</p>;
  if (!data) return <p role="status">{t('Loading…')}</p>;
  const errand = data.errands.find(item => item.id === errandId) ?? data.errands[0];
  return <div className="dojo-stack">
    <p className="dojo-content">{t('Whole errands in a practice house, with its own copy of the apps. The mark comes from what is left in each app, not from what the answer says.')}</p>
    <details className="dojo-new-round" open={!data.rounds.length}><summary><ChevronRight size={16} aria-hidden="true" />{t('New round')}</summary>
      <StartForm data={data} busy={busy} mutate={mutate} lang={lang} started={setChosen} /></details>
    {round && <>
      <div className="dojo-section-heading"><div className="dojo-fields dojo-rounds">
        <label>{t('Round')}<select value={round.name} onChange={event => setChosen(event.target.value)}>
          {data.rounds.map(item => <option key={item.name} value={item.name}>{item.name}{item.model && ' · ' + item.model}</option>)}</select></label>
        {data.rounds.length > 1 && <label>{t('Compare with')}<select value={other?.name ?? ''} onChange={event => setAgainst(event.target.value)}>
          <option value="">—</option>
          {data.rounds.filter(item => item.name !== round.name).map(item => <option key={item.name} value={item.name}>{item.name}</option>)}</select></label>}
      </div>
        {round.state === 'running'
          ? <Button icon={Square} label={t('Stop the round')} disabled={busy} onClick={() => void mutate(at(round.name) + '/stop')} />
          : <Button icon={Trash2} label={t('Remove the round')} disabled={busy} onClick={() => void mutate(at(round.name) + '/remove')} />}</div>
      <p className="dojo-meta" role={round.state === 'running' ? 'status' : undefined}><span className="dojo-status" data-state={round.state}>{t(states[round.state])}</span>
        {round.state !== 'completed' && <span>{t('{done} of {total}', {done: round.done, total: round.total})}</span>}
        {round.now && <span>{copy(data.errands.find(item => item.id === round.now)?.title, lang) || round.now}</span>}
        {round.error && <span>{round.error}</span>}</p>
      <div className="dojo-table-scroll" tabIndex={0} role="region" aria-label={t('Marks by subject')}>
        <table><thead><tr><th>{t('Subject#exam')}</th>{groups.map(([key, label]) => <th key={key}>{t(label)}</th>)}</tr></thead>
          <tbody>{[...subjects.map(([key, label]) => [key, copy(label, lang)]), ['', t('All')]].map(([key, label]) => <tr key={key || 'all'}>
            <th scope="row">{label}</th>
            {groups.map(([group]) => {
              const marks = (from: Round) => key ? from.marks[group].subjects[key] : from.marks[group].all;
              return <MarkCell key={group} marks={marks(round)} before={other && marks(other)} lang={lang} />;
            })}</tr>)}</tbody></table>
      </div>
    </>}
    {errand && <div className="dojo-exam-layout" data-detail={open ? 'open' : 'closed'}>
      <aside className="dojo-exams" aria-label={t('Errands')}>{subjects.map(([key, label]) => {
        const rows = data.errands.filter(item => item.subject === key);
        return rows.length ? <div key={key} className="dojo-exams"><h3>{copy(label, lang)}</h3>{rows.map(item => {
          const row = sat[item.id];
          return <button key={item.id} className="dojo-exam-button" type="button" aria-pressed={item.id === errand.id}
            onClick={() => { setErrandId(item.id); setOpen(true); }}>
            <span><strong>{copy(item.title, lang)}</strong><small>{item.apps.join(' + ')}</small></span>
            {row?.score != null && <span className="dojo-status" data-state={row.passed ? 'passed' : 'failed'}>{row.score.toLocaleString(lang)}</span>}
          </button>;
        })}</div> : null;
      })}</aside>
      <div><div className="dojo-mobile-back"><Button icon={ArrowLeft} label={t('All errands')} onClick={() => setOpen(false)} /></div>
        <ErrandView key={errand.id} errand={errand} sat={sat[errand.id]} before={before[errand.id]} lang={lang} /></div>
    </div>}
  </div>;
}
