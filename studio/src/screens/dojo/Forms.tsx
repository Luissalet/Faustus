import { ChevronRight } from 'lucide-react';
import { type FormEvent, type ReactNode, useState } from 'react';
import { Button } from '../../components/Button';
import { t, type Lang } from '../../i18n';
import { copy, destinationLabel, dimensions, type Exam, type Mark, type Scores, stages, type Snapshot } from './data';

export type Mutate = (path: string, body?: unknown, done?: (id?: string) => void) => Promise<void>;

function Form({ action, busy, children, submit }: {action: string; busy: boolean; children: ReactNode; submit: (form: FormData, reset: () => void) => void}) {
  function handle(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    submit(new FormData(form), () => form.reset());
  }
  return <form className="dojo-form" onSubmit={handle}>
    {children}
    <div className="dojo-actions"><Button type="submit" label={action} variant="primary" disabled={busy} /></div>
  </form>;
}

function Text({ name, label, multiline = false, required = true, value, max = 300 }: {name: string; label: string; multiline?: boolean; required?: boolean; value?: string; max?: number}) {
  return <label>{t(label)}
    {multiline ? <textarea name={name} defaultValue={value} required={required} rows={3} maxLength={max} />
      : <input name={name} defaultValue={value} required={required} maxLength={max} />}
  </label>;
}

const get = (form: FormData, key: string) => String(form.get(key) ?? '').trim();

export function ExamForm({ mutate, busy, lang, exam, select }: {mutate: Mutate; busy: boolean; lang: Lang; exam?: Exam; select: (id: string) => void}) {
  return <Form busy={busy} action={t('Save exam')} submit={(form, reset) => {
    const title = get(form, 'title'), station = get(form, 'station');
    const input = get(form, 'input');
    const expected = get(form, 'expected');
    const missingInput = get(form, 'missing_input');
    const answerKey = get(form, 'answer_key');
    const stationId = exam?.station_id ?? station.normalize('NFKD').toLowerCase().replace(/[\u0300-\u036f]/g, '')
      .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 80);
    void mutate('/exams', {
      title, station, station_id: stationId, language: lang, assignment: get(form, 'assignment'),
      rubric: get(form, 'rubric'), previous_id: exam?.id ?? '',
      inputs: input ? [{name: 'input', reference: get(form, 'reference') || 'input', content: input}] : [],
      checks: expected ? [{label: expected, kind: 'text', expected}] : [],
      ...(missingInput ? {trap: {missing_input: missingInput}} : {}),
      ...(answerKey ? {answer_key: answerKey} : {}),
    }, id => { reset(); if (id) select(id); });
  }}>
    <div className="dojo-fields">
      <Text name="title" label="Exam title" value={copy(exam?.title, lang)} />
      <Text name="station" label="Station" value={copy(exam?.station, lang)} />
    </div>
    <Text name="assignment" label="Assignment" multiline max={20000} value={copy(exam?.assignment, lang)} />
    <Text name="rubric" label="Passing criteria" multiline max={20000} value={copy(exam?.rubric, lang)} />
    <Text name="reference" label="Input reference" required={false} />
    <Text name="input" label="Fixed text input" multiline required={false} max={20000} />
    <Text name="expected" label="Expected text in the answer" required={false} />
    <div className="dojo-assignment">
      <details>
        <summary><ChevronRight size={16} aria-hidden="true" />{t('Private teacher guidance')}</summary>
        <div className="dojo-form">
          <Text name="missing_input" label="Intentionally missing input" required={false} />
          <Text name="answer_key" label="Teacher answer key" multiline required={false} max={20000} />
        </div>
      </details>
    </div>
  </Form>;
}

export function MarkForm({ attempt, mark, allowUnscored, mutate, busy, lang, close }: {
  attempt: string; mark?: Mark; allowUnscored: boolean; mutate: Mutate; busy: boolean; lang: Lang; close: () => void;
}) {
  const [unscored, setUnscored] = useState(() => new Set<Scores>(
    allowUnscored ? dimensions.map(([key]) => key).filter(key => mark?.not_applicable?.[key]) : [],
  ));
  return <Form busy={busy} action={t('Save mark')} submit={form => {
    const scores = Object.fromEntries(dimensions.map(([key]) => [key, unscored.has(key) ? null : Number(get(form, key))]));
    const reasons = Object.fromEntries([...unscored].map(key => [key, get(form, key + '_reason')]));
    void mutate('/marks', { attempt_id: attempt, score: Number(get(form, 'score')), ...scores,
      not_applicable: reasons, verdict: get(form, 'verdict'), feedback: get(form, 'feedback'),
      evidence: get(form, 'evidence')}, close);
  }}>
    <div className="dojo-fields dojo-fields--scores">
      <label>{t('Verdict')}<select name="verdict" defaultValue={mark?.verdict ?? ''} required>
        <option value="" disabled>{t('Select a verdict')}</option>
        <option value="passed">{t('Passed')}</option><option value="failed">{t('Assessment failed')}</option>
        <option value="inconclusive">{t('Inconclusive')}</option>
      </select></label>
      <label>{t('Overall mark')}<input name="score" type="number" min={0} max={10} step={1} required defaultValue={mark?.score} /></label>
    </div>
    <div className="dojo-fields dojo-fields--scores">
      {dimensions.map(([key, label]) => {
        const skipped = unscored.has(key);
        return <div className="dojo-score-field" key={key}>
          <label>{t(label)}<input type="number" min={0} max={10} step={1} disabled={skipped} required={!skipped}
            name={key} defaultValue={mark?.[key] ?? undefined} /></label>
          {allowUnscored && <label className="dojo-score-toggle">
            <input type="checkbox" checked={skipped} aria-label={t('Mark {dimension} as not applicable', {dimension: t(label)})}
              onChange={() => setUnscored(previous => {
                const next = new Set(previous);
                if (next.has(key)) next.delete(key); else next.add(key);
                return next;
              })} />{t('Does not apply')}
          </label>}
          {skipped && <label>{t('Reason for excluding “{dimension}”', {dimension: t(label)})}
            <input name={key + '_reason'} required maxLength={300} defaultValue={mark?.not_applicable?.[key]} />
          </label>}
        </div>;
      })}
    </div>
    <Text name="feedback" label="What failed and why" required multiline max={20000} value={copy(mark?.feedback, lang)} />
    <Text name="evidence" label="Review evidence" required={false} value={mark?.evidence} max={1000} />
  </Form>;
}

export function LessonForm({ stations, mutate, busy, lang, ruleLimit }: {
  stations: Exam[]; mutate: Mutate; busy: boolean; lang: Lang; ruleLimit: number;
}) {
  const firstStation = stations[0].station_id;
  const [stationIds, setStationIds] = useState<string[]>([firstStation]);
  const [destination, setDestination] = useState('skill');
  const [instruction, setInstruction] = useState('');
  const length = Array.from(instruction.trim()).length;
  const ruleTooLong = destination === 'rule' && length > ruleLimit;

  return <Form busy={busy || ruleTooLong || !stationIds.length} action={t('Publish lesson')} submit={(form, reset) => {
    if (ruleTooLong || !stationIds.length) return;
    const scope = stationIds.length === 1 ? {station_id: stationIds[0]} : {station_ids: stationIds};
    void mutate('/lessons', { ...scope, destination, title: get(form, 'title'),
      instruction: instruction.trim(), reason: get(form, 'reason'), evidence: get(form, 'evidence') }, () => {
        setInstruction('');
        setDestination('skill');
        setStationIds([firstStation]);
        reset();
      });
  }}>
    <div className="dojo-fields">
      <fieldset className="dojo-station-options">
        <legend>{t('Stations for this lesson')}</legend>
        {stations.map(exam => {
          const id = exam.station_id;
          return <label className="dojo-score-toggle" key={id}>
            <input type="checkbox" checked={stationIds.includes(id)}
              onChange={event => setStationIds(event.target.checked
                ? [...stationIds, id] : stationIds.filter(selected => selected !== id))} />
            {copy(exam.station, lang)}
          </label>;
        })}
      </fieldset>
      <label>{t('Learning destination')}<select name="destination" value={destination} onChange={event => setDestination(event.target.value)}>
        {(['skill', 'rule', 'memory'] as const).map(item => <option key={item} value={item}>{destinationLabel(item)}</option>)}
      </select></label>
    </div>
    <Text name="title" label="Lesson title" />
    <label>{t('What to do next time')}
      <textarea name="instruction" value={instruction} onChange={event => setInstruction(event.target.value)}
        rows={3} maxLength={20000} required aria-describedby="dojo-lesson-limit" aria-invalid={ruleTooLong || undefined} />
      <small id="dojo-lesson-limit" className="dojo-meta">
        {t('Rule lessons allow {limit} characters. Use a skill for longer lessons.', {limit: ruleLimit})}
        {destination === 'rule' && ' ' + t('{used} of {limit} characters', {used: length, limit: ruleLimit})}
      </small>
    </label>
    <Text name="reason" label="Reason" multiline max={20000} />
    <Text name="evidence" label="Review evidence" />
  </Form>;
}

export function GradeForm({ data, stations, mutate, busy, lang }: {data: Snapshot; stations: Exam[]; mutate: Mutate; busy: boolean; lang: Lang}) {
  const [station, setStation] = useState(stations[0]?.station_id ?? '');
  const exams = new Map(data.exams.map(exam => [exam.id, exam]));
  const attempts = new Map(data.attempts.map(attempt => [attempt.id, attempt]));
  const rows = data.marks.flatMap(mark => {
    const attempt = attempts.get(mark.attempt_id);
    const exam = attempt && exams.get(attempt.exam_id);
    return exam?.station_id === station && attempt ? [{mark, exam, attempt}] : [];
  });
  return <Form busy={busy || !rows.length} action={t('Propose grade')} submit={(form, reset) => {
    void mutate('/proposals', {station_id: station, stage: get(form, 'stage'),
      reason: get(form, 'reason'), mark_ids: form.getAll('marks')}, reset);
  }}>
    <div className="dojo-fields">
      <label>{t('Station')}<select value={station} onChange={event => setStation(event.target.value)}>
        {stations.map(exam => <option value={exam.station_id} key={exam.station_id}>{copy(exam.station, lang)}</option>)}
      </select></label>
      <label>{t('Proposed grade')}<select name="stage">{stages.map(([value, label]) => <option value={value} key={value}>{t(label)}</option>)}</select></label>
    </div>
    <Text name="reason" label="Reason" multiline max={20000} />
    <label>{t('Marks cited')}<select name="marks" multiple required size={Math.min(5, Math.max(rows.length, 2))}>
      {rows.map(({mark, exam, attempt}) => <option key={mark.id} value={mark.id}>{copy(exam.title, lang)} · {attempt.model} · {mark.score}/10</option>)}
    </select></label>
    {!rows.length && <p>{t('This station needs a marked attempt before a grade can be proposed.')}</p>}
  </Form>;
}
