import { ArrowLeft, Check, ChevronRight, ClipboardList, Play, Plus, Square, Undo2 } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router';
import { ApiError } from '../../adapters/api';
import { Button } from '../../components/Button';
import { t, useLang, type Lang } from '../../i18n';
import {
  copy, destinationLabel, dimensions, formatAverage, getAttempt, getExamKey, getSnapshot, modelKey, post, root, stageLabel,
  statusLabel, stopLabel, verdictLabel, type Attempt, type ExamKey, type Lesson, type Mark, type Model, type Receipt, type Section, type Snapshot,
} from './data';
import { Errands } from './Errands';
import { ExamForm, GradeForm, LessonForm, MarkForm, type Mutate } from './Forms';
import './dojo.css';

const sections: [Section, string][] = [
  ['exams', 'Exams'], ['errands', 'Errands'], ['models', 'Models'], ['lessons', 'Classes'], ['grades', 'Station grades'],
];

function when(date: string, lang: Lang) {
  return new Intl.DateTimeFormat(lang === 'es' ? 'es-ES' : 'en-GB', { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(date));
}

function elapsed(seconds: number, lang: Lang) {
  return new Intl.NumberFormat(lang, { style: 'unit', unit: seconds >= 60 ? 'minute' : 'second', maximumFractionDigits: 1 })
    .format(seconds >= 60 ? seconds / 60 : seconds);
}

function MarkCard({ mark, lang }: {mark: Mark; lang: Lang}) {
  const imported = Boolean(mark.source) || mark.teacher === 'source';
  const review = imported ? 'Imported teacher review' : mark.teacher === 'agent' ? 'Agent review' : 'Studio review';
  const teacher = mark.teacher_id && (imported ? t('Imported by {agent}', {agent: mark.teacher_id}) : mark.teacher_id);
  return <div className="dojo-mark">
    <div className="dojo-mark-heading">
      <div><span className="dojo-status" data-state={mark.verdict}>{verdictLabel(mark.verdict)}</span>
        <p>{t(review)}{teacher && <> · {teacher}</>} · {when(mark.created_at, lang)}</p></div>
      <strong className="dojo-score">{mark.score}<small>/10</small></strong>
    </div>
    <dl className="dojo-dimensions">{dimensions.map(([key, label]) => <div key={key}>
      <dt>{t(label)}</dt>
      <dd>{mark.not_applicable?.[key] ? <>
        {t('Does not apply')}<br /><span className="dojo-meta">{mark.not_applicable[key]}</span>
      </> : mark[key] == null ? '—' : `${mark[key]}/10`}</dd>
    </div>)}</dl>
    {mark.reliability_average != null && <p className="dojo-meta">
      {t('Reliability average')} · {formatAverage(mark.reliability_average, lang)}
    </p>}
    <p className="dojo-content">{copy(mark.feedback, lang)}</p>
    {(mark.source || mark.evidence) && <p className="dojo-meta">{[mark.source, mark.evidence].filter(Boolean).join(' · ')}</p>}
  </div>;
}

function AttemptView({ attempt, marks, lessons, allowUnscored, lang, mutate, busy }: {
  attempt: Attempt; marks: Mark[]; lessons: Lesson[]; allowUnscored: boolean; lang: Lang; mutate: Mutate; busy: boolean;
}) {
  const [receipt, setReceipt] = useState<Receipt>();
  const [error, setError] = useState(false);
  const [marking, setMarking] = useState(false);
  useEffect(() => {
    const ctl = new AbortController();
    const load = () => void getAttempt(attempt.id, ctl.signal).then(value => { setReceipt(value); setError(false); })
      .catch(() => { if (!ctl.signal.aborted) setError(true); });
    load();
    const timer = attempt.status === 'running' ? window.setInterval(load, 1700) : undefined;
    return () => { ctl.abort(); window.clearInterval(timer); };
  }, [attempt.id, attempt.status]);

  const calls = receipt?.tool_calls ?? [];
  const latest = marks[0];
  const tokens = (receipt?.usage ?? []).reduce((count, usage) => [
    count[0] + (usage.prompt_tokens ?? usage.input_tokens ?? 0),
    count[1] + (usage.completion_tokens ?? usage.output_tokens ?? 0),
  ], [0, 0]);
  return <section className="dojo-attempt" aria-labelledby="dojo-attempt-title">
    <header className="dojo-section-heading"><div><h3 id="dojo-attempt-title">{attempt.model}</h3>
      <div className="dojo-meta"><span className="dojo-status" data-state={attempt.status}>{statusLabel(attempt.status)}</span>
        <span>{attempt.coached ? t('Coached retry') : attempt.historical ? t('Historical attempt') : when(attempt.created_at, lang)}</span>
        {attempt.elapsed_seconds != null && <span>{attempt.approximate ? '≈ ' : ''}{elapsed(attempt.elapsed_seconds, lang)}</span>}
        {attempt.rounds != null && <span>{t('{n} rounds', {n: attempt.rounds})}</span>}
        {attempt.peak_input_tokens != null && <span>{t('{n} peak input tokens', {n: attempt.peak_input_tokens.toLocaleString(lang)})}</span>}
        {tokens.some(Boolean) && <span>{t('{input} input · {output} output tokens', {input: tokens[0].toLocaleString(lang), output: tokens[1].toLocaleString(lang)})}</span>}
        {stopLabel(attempt.stop_reason) && <span>{stopLabel(attempt.stop_reason)}</span>}
      </div></div>
      {attempt.status === 'running' ? <Button icon={Square} label={t('Stop attempt')} disabled={busy} onClick={() => void mutate('/attempts/' + attempt.id + '/stop')} />
        : <Button icon={Plus} label={t(latest ? 'Add another review' : 'Mark attempt')} disabled={busy} onClick={() => setMarking(!marking)} />}
    </header>
    {attempt.error && <p role="alert" className="dojo-error">{attempt.stop_reason === 'no_vision'
      ? t('The selected model does not accept images, so the exam images were not sent to it.') : attempt.error}</p>}
    {error && <p role="alert" className="dojo-error">{t('Could not load the attempt receipt.')}</p>}
    {!!receipt?.images?.length && <details open><summary className="fs-sum">{t('Exam images')} · {receipt.images.length}</summary>
      <ul className="dojo-evidence">{receipt.images.map(image => <li key={image.input}><strong>{image.input}</strong> · {t(image.sent ? 'Sent to the model as an image' : 'Not sent to the model')}
        <br /><code title={image.sha256}>{image.sha256}</code></li>)}</ul></details>}
    {receipt?.lesson_ids && <details open><summary className="fs-sum">{t('Lessons received')}</summary>
      {receipt.lesson_ids.length > 0 && <ul className="dojo-evidence">{receipt.lesson_ids.map(id =>
        <li key={id}>{lessons.find(lesson => lesson.id === id)?.title ?? id}</li>)}</ul>}
      {receipt.studio_lessons?.length === 0 && receipt.lesson_ids.length === 0 && <p>{t('No lessons received.')}</p>}
      {receipt.studio_lessons === undefined && <p className="dojo-meta">{t('Shared studio lesson receipt unavailable.')}</p>}
      {!!receipt.studio_lessons?.length && <>
        <h4>{t('Shared studio lessons')}</h4>
        <ul className="dojo-evidence">{receipt.studio_lessons.map(lesson => <li key={lesson.message_id}>
          <strong>{lesson.trigger}</strong> · {lesson.action}{' · '}
          <Link className="fs-link" to={'/agora?space_id=estudio&c=' + encodeURIComponent('t:' + lesson.thread_id)}>
            {t('Agora message #{id}', {id: lesson.message_id})}</Link>
        </li>)}</ul>
      </>}
    </details>}
    {latest && <MarkCard mark={latest} lang={lang} />}
    {marking && <MarkForm attempt={attempt.id} mark={latest} allowUnscored={allowUnscored}
      mutate={mutate} busy={busy} lang={lang} close={() => setMarking(false)} />}
    {marks.length > 1 && <details><summary className="fs-sum">{t('Earlier reviews')}</summary>
      {marks.slice(1).map(mark => <MarkCard key={mark.id} mark={mark} lang={lang} />)}</details>}
    {(attempt.summary || receipt?.answer) && <details open><summary className="fs-sum">{t('Attempt result')}</summary>
      <p className="dojo-content">{copy(attempt.summary, lang) || receipt?.answer}</p></details>}
    {attempt.checks.length > 0 && <details open><summary className="fs-sum">{t('Automatic checks')}</summary>
      <ul className="dojo-checks">{attempt.checks.map((check, index) => <li key={index}>
        <span className="dojo-status" data-state={check.passed === null ? 'neutral' : check.passed ? 'passed' : 'failed'}>
          {t(check.passed === null ? 'Unavailable' : check.passed ? 'Passed' : 'Failed')}</span>
        {copy(check.label, lang)}
      </li>)}</ul></details>}
    {(calls.length > 0 || !!attempt.tool_names?.length) && <details><summary className="fs-sum">{t('Tool evidence')} · {calls.length || attempt.tool_names?.length}</summary>
      {!!attempt.tool_names?.length && <p className="dojo-content">{attempt.tool_names.join(', ')}</p>}
      {calls.map((call, index) => <details key={index} className="dojo-tool">
        <summary><code>{call.tool}</code> · {t(call.ok ? 'Succeeded' : 'Failed')} · {t(call.source === 'fixed_input' ? 'Fixed input' : 'Recorded observation')}</summary>
        <pre>{JSON.stringify({[t('Arguments')]: call.arguments, [t('Response')]: call.result}, null, 2)}</pre>
      </details>)}</details>}
    {!!attempt.evidence?.length && <details><summary className="fs-sum">{t('Source records')}</summary>
      <ul>{attempt.evidence.map(ref => <li key={ref}>{ref}</li>)}</ul></details>}
  </section>;
}

function TeacherKey({ examId, lang }: {examId: string; lang: Lang}) {
  const [open, setOpen] = useState(false);
  const [key, setKey] = useState<ExamKey>();
  const [error, setError] = useState(false);
  useEffect(() => {
    if (!open || key) return;
    const controller = new AbortController();
    setError(false);
    void getExamKey(examId, controller.signal).then(setKey)
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [open, key, examId]);
  return <details onToggle={event => setOpen(event.currentTarget.open)}>
    <summary><ChevronRight size={16} aria-hidden="true" />{t('Private teacher guidance')}</summary>
    {error ? <p role="alert">{t('The teacher key could not be loaded.')}</p> : !key && open ? <p role="status">{t('Loading…')}</p> : null}
    {key?.trap && <p className="dojo-content">{t('Intentionally missing input')} · {key.trap.missing_input}</p>}
    {key?.answer_key && <div>
      <strong>{t('Teacher answer key')}</strong>
      <p className="dojo-content">{copy(key.answer_key, lang)}</p>
    </div>}
  </details>;
}

function Comparisons({ data, lang }: {data: Snapshot; lang: Lang}) {
  const [examId, setExamId] = useState('');
  const exam = data.exams.find(item => item.id === examId) ?? data.exams[0];
  if (!exam) return <p>{t('Create an exam to compare models.')}</p>;
  const contexts = new Map<string, Attempt[]>();
  for (const attempt of data.attempts.filter(item => item.exam_id === exam.id && item.status !== 'running')) {
    const key = attempt.coached ? 'coached' : attempt.historical ? 'historical' : attempt.lesson_fingerprint ?? '';
    const rows = contexts.get(key) ?? [];
    if (!rows.some(row => row.model === attempt.model && row.endpoint_id === attempt.endpoint_id)) rows.push(attempt);
    contexts.set(key, rows);
  }
  return <div className="dojo-stack">
    <label className="dojo-select">{t('Exam version')}<select value={exam.id} onChange={event => setExamId(event.target.value)}>
      {data.exams.map(item => <option value={item.id} key={item.id}>{copy(item.title, lang)} · v{item.version}</option>)}
    </select></label>
    <p className="dojo-meta">{t('Latest finished attempt per model, grouped by the lessons available at launch.')}</p>
    {!contexts.size && <p>{t('No finished attempts for this version.')}</p>}
    {[...contexts].map(([context, attempts]) => <section key={context} className="dojo-comparison">
      <h2>{t(context === 'coached' ? 'Coached retries' : context === 'historical' ? 'Historical attempts' : 'Dojo attempts')}</h2>
      <div className="dojo-table-scroll" tabIndex={0} role="region" aria-label={t('Model comparison')}>
        <table><thead><tr><th>{t('Model')}</th><th>{t('Verdict')}</th><th>{t('Overall mark')}</th>
          {dimensions.map(([key, label]) => <th key={key}>{t(label)}</th>)}<th>{t('Duration')}</th></tr></thead>
        <tbody>{attempts.map(attempt => {
          const mark = data.marks.find(item => item.attempt_id === attempt.id);
          return <tr key={attempt.id}><th scope="row">{attempt.model}
            <small>{data.models.find(model => model.endpoint_id === attempt.endpoint_id)?.label ?? attempt.endpoint_id}</small></th>
            <td>{mark ? verdictLabel(mark.verdict) : t('Awaiting review')}</td>
            <td>{mark ? `${mark.score}/10` : '—'}</td>
            {dimensions.map(([key]) => <td key={key} title={mark?.not_applicable?.[key]}>
              {mark?.not_applicable?.[key] ? t('Does not apply') : mark?.[key] == null ? '—' : `${mark[key]}/10`}
            </td>)}
            <td>{attempt.elapsed_seconds == null ? '—' : (attempt.approximate ? '≈ ' : '') + elapsed(attempt.elapsed_seconds, lang)}</td>
          </tr>;
        })}</tbody></table>
      </div>
    </section>)}
  </div>;
}

function GradeEvidence({ grade, data, lang }: {grade: Snapshot['grades'][number]; data: Snapshot; lang: Lang}) {
  return <>
    {grade.reliability_average != null && <p className="dojo-meta">
      {t('Evidence reliability average')} · {formatAverage(grade.reliability_average, lang)}
    </p>}
    <ul className="dojo-evidence">{grade.mark_ids.map(id => {
      const mark = data.marks.find(item => item.id === id);
      const attempt = data.attempts.find(item => item.id === mark?.attempt_id);
      const exam = data.exams.find(item => item.id === attempt?.exam_id);
      return mark && exam && attempt ? <li key={id}>{copy(exam.title, lang)} · {attempt.model} · {mark.score}/10</li> : null;
    })}</ul>
  </>;
}

function LaunchForm({ models, lastAttempt, lang, busy, checking, onCheck, onLaunch }: {
  models: Model[]; lastAttempt?: Attempt; lang: Lang; busy: boolean; checking: boolean;
  onCheck: () => void; onLaunch: (model: Model) => void;
}) {
  const [choice, setChoice] = useState('');
  const available = models.filter(item => item.available);
  const unavailable = models.filter(item => !item.available);
  const preferred = lastAttempt ? modelKey(lastAttempt) : '';
  const selected = available.find(item => modelKey(item) === choice)
    ?? available.find(item => modelKey(item) === preferred) ?? available[0];
  const name = (item: Model) => item.model + ' · ' + item.label;
  return <form className="dojo-launch" aria-busy={checking} onSubmit={event => {
    event.preventDefault();
    if (selected && !busy && !checking) onLaunch(selected);
  }}>
    <label>{t('Local model')}<select required value={selected ? modelKey(selected) : ''}
      disabled={!selected || checking} aria-describedby={unavailable.length ? 'dojo-unavailable-models' : undefined}
      onChange={event => setChoice(event.target.value)}>
      {!selected && <option value="">{t('No local model is available.')}</option>}
      {models.map(item => <option key={modelKey(item)} value={modelKey(item)} disabled={!item.available}>
        {name(item)} — {item.available ? t('Available') : copy(item.reason ?? undefined, lang)}
      </option>)}
    </select></label>
    <Button type="button" label={t('Check model availability')} disabled={busy || checking} onClick={onCheck} />
    <Button type="submit" icon={Play} label={t('Launch exam')} variant="primary" disabled={busy || checking || !selected} />
    {unavailable.length > 0 && <ul className="dojo-unavailable-models" id="dojo-unavailable-models">
      {unavailable.map(item => <li key={modelKey(item)}>{name(item)} — {copy(item.reason ?? undefined, lang)}</li>)}
    </ul>}
  </form>;
}

export function DojoScreen() {
  const lang = useLang();
  const [section, setSection] = useState<Section>('exams');
  const [data, setData] = useState<Snapshot>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [checkingModels, setCheckingModels] = useState(false);
  const refreshId = useRef(0);
  const [undo, setUndo] = useState('');
  const [examId, setExamId] = useState('');
  const [attemptId, setAttemptId] = useState('');
  const [mobileDetail, setMobileDetail] = useState(false);
  const [creating, setCreating] = useState(false);
  const active = !!data?.attempts.some(item => item.status === 'running');
  const refresh = useCallback(async (signal?: AbortSignal) => {
    const id = ++refreshId.current;
    try {
      const snapshot = await getSnapshot(signal);
      if (!signal?.aborted && id === refreshId.current) setData(snapshot);
    } catch {
      if (!signal?.aborted && id === refreshId.current) setError(t('Could not load the Dojo.'));
    }
  }, []);
  useEffect(() => {
    const ctl = new AbortController();
    void refresh(ctl.signal);
    return () => ctl.abort();
  }, [refresh]);
  useEffect(() => {
    if (!active || checkingModels || busy) return;
    const ctl = new AbortController();
    let timer: number;
    const schedule = () => {
      timer = window.setTimeout(async () => {
        await refresh(ctl.signal);
        if (!ctl.signal.aborted) schedule();
      }, 1900);
    };
    schedule();
    return () => { ctl.abort(); window.clearTimeout(timer); };
  }, [active, busy, checkingModels, refresh]);

  const mutate: Mutate = async (path, body, done) => {
    setBusy(true); setError('');
    try {
      const result = await post(path, body);
      if (path === '/undo') setUndo('');
      else if (result.undo) setUndo(result.undo);
      await refresh();
      done?.(result.record?.id);
    } catch (err) {
      if (path === '/attempts' && err instanceof ApiError && err.status === 409) await refresh();
      setError(err instanceof Error ? err.message : t('The Dojo could not save this change.'));
    } finally { setBusy(false); }
  };

  const exam = data?.exams.find(item => item.id === examId) ?? data?.exams[0];
  const attempts = data?.attempts.filter(item => item.exam_id === exam?.id) ?? [];
  const attempt = attempts.find(item => item.id === attemptId) ?? attempts[0];
  const stations = [...new Map(data?.exams.map(item => [item.station_id, item])).values()];
  function selectExam(id: string) { setExamId(id); setAttemptId(''); setMobileDetail(true); setCreating(false); }

  return <section className="dojo" data-testid="dojo">
    <header className="dojo-header">
      <div><h1 title={t('Exams, reviews and lessons for each station.')}>{t('Dojo')}</h1></div>
      {section === 'exams' && <Button icon={Plus} variant="primary" label={t('New exam')} onClick={() => setCreating(!creating)} />}
    </header>
    <nav aria-label={t('Dojo sections')} className="dojo-tabs">
      {sections.map(([key, label]) => <button key={key} type="button" aria-current={section === key ? 'page' : undefined}
        onClick={() => { setSection(key); setCreating(false); }}>{t(label)}</button>)}
    </nav>
    {error && <div className="dojo-notice" role="alert"><span>{error}</span>
      <Button label={t('Retry')} onClick={() => { setError(''); void refresh(); }} /></div>}
    {undo && <div className="dojo-notice" role="status"><span>{t('Change saved.')}</span>
      <Button icon={Undo2} label={t('Undo')} disabled={busy} onClick={() => void mutate('/undo', {token: undo})} /></div>}
    {!data && !error && <p role="status">{t('Loading…')}</p>}
    {data && section === 'exams' && (creating ? <section className="dojo-stack" aria-label={t('New exam')}>
      <header className="dojo-section-heading"><h2>{t('New exam')}</h2><Button label={t('Cancel')} onClick={() => setCreating(false)} /></header>
      <ExamForm mutate={mutate} busy={busy} lang={lang} select={selectExam} />
    </section> : exam ? <div className="dojo-exam-layout" data-detail={mobileDetail ? 'open' : 'closed'}>
      <aside className="dojo-exams" aria-label={t('Exams')}>
        {data.exams.map(item => {
          const ids = new Set(data.attempts.filter(run => run.exam_id === item.id).map(run => run.id));
          const mark = data.marks.find(row => ids.has(row.attempt_id));
          return <button key={item.id} className="dojo-exam-button" type="button" aria-pressed={item.id === exam.id}
            onClick={() => selectExam(item.id)}>
            <span><strong>{copy(item.title, lang)}</strong><small>{copy(item.station, lang)} · v{item.version}</small></span>
            {mark && <span className="dojo-list-score">{mark.score}/10</span>}
          </button>;
        })}
      </aside>
      <div className="dojo-exam-detail">
        <div className="dojo-mobile-back"><Button icon={ArrowLeft} label={t('All exams')} onClick={() => setMobileDetail(false)} /></div>
        <header className="dojo-section-heading"><div><h2>{copy(exam.title, lang)}</h2>
          <p className="dojo-meta">{copy(exam.station, lang)} · {t('Version {n}', {n: exam.version})}</p></div></header>
        <div className="dojo-assignment" key={'assignment:' + exam.id}>
          <details open>
            <summary><ChevronRight size={16} aria-hidden="true" />{t('Assignment')}</summary>
            <p className="dojo-content">{copy(exam.assignment, lang)}</p>
          </details>
          <details open>
            <summary><ChevronRight size={16} aria-hidden="true" />{t('Fixed inputs')} · {exam.inputs.length}</summary>
            {exam.inputs.length > 0
              ? <ul className="dojo-evidence">{exam.inputs.map(input => <li key={input.name}><strong>{input.name}</strong> · {input.reference}
                {input.image && <><br /><a href={`${root}/images/${input.image.sha256}`} target="_blank" rel="noreferrer">
                  <img className="dojo-image" src={`${root}/images/${input.image.sha256}`} loading="lazy" alt={`${t('Image input')} · ${input.name}`} /></a></>}
                <br /><code title={input.fingerprint}>{input.fingerprint}</code></li>)}</ul>
              : <p className="dojo-meta">{t('No fixed inputs.')}</p>}
          </details>
          <details>
            <summary><ChevronRight size={16} aria-hidden="true" />{t('Passing criteria')}</summary>
            <p className="dojo-content">{copy(exam.rubric, lang)}</p>
          </details>
          {exam.has_teacher_key && <TeacherKey examId={exam.id} lang={lang} />}
          {exam.tools.length > 0 && <p className="dojo-meta">{t('Replays recorded tool observations.')}</p>}
          {exam.source && <p className="dojo-meta">{exam.source}</p>}
        </div>
        {exam.runnable && data.models.length > 0 ? <LaunchForm key={exam.id} models={data.models}
          lastAttempt={attempts.find(item => !item.historical)} lang={lang} busy={busy} checking={checkingModels}
          onCheck={async () => {
            setCheckingModels(true); setError('');
            try { await refresh(); } finally { setCheckingModels(false); }
          }}
          onLaunch={model => void mutate('/attempts', {exam_id: exam.id, endpoint_id: model.endpoint_id, model: model.model},
            id => { if (id) setAttemptId(id); })} />
          : <p className="dojo-meta">{t(exam.runnable ? 'No local model is configured.' : 'Historical version. A revision with fixed inputs is needed to run it again.')}</p>}
        <div className="dojo-attempts-heading"><h2>{t('Attempts and marks')}</h2>{attempt && <label>
          <span className="dojo-sr-only">{t('Select an attempt')}</span>
          <select value={attempt.id} onChange={event => setAttemptId(event.target.value)}>{attempts.map(item =>
            <option key={item.id} value={item.id}>{item.model} · {item.coached ? t('Coached retry') : item.historical ? t('Historical attempt') : when(item.created_at, lang)}</option>)}</select>
        </label>}</div>
        {attempt ? <AttemptView key={attempt.id} attempt={attempt} marks={data.marks.filter(mark => mark.attempt_id === attempt.id)}
          lessons={data.lessons} allowUnscored={exam.tools.length === 0} lang={lang} mutate={mutate} busy={busy} /> : <p>{t('No attempts yet.')}</p>}
      </div>
    </div> : <div className="dojo-empty"><ClipboardList size={26} aria-hidden="true" /><h2>{t('No exams yet')}</h2>
      <Button label={t('Create an exam')} onClick={() => setCreating(true)} /></div>)}
    {section === 'errands' && <Errands lang={lang} busy={busy} mutate={mutate} />}
    {data && section === 'models' && <Comparisons data={data} lang={lang} />}
    {data && section === 'lessons' && <div className="dojo-stack">
      <h2>{t('Shared studio lessons')}</h2>
      {data.studio_lessons === null && <p>{t('The shared studio lessons are unavailable.')}</p>}
      {data.studio_lessons?.length === 0 && <p>{t('No shared studio lessons yet.')}</p>}
      {data.studio_lessons?.map(lesson => <article className="dojo-record" key={lesson.message_id}>
        <header className="dojo-section-heading">
          <h3>{lesson.trigger}</h3>
          <Button label={t('Withdraw lesson')} disabled={busy}
            onClick={() => void mutate('/studio-lessons/' + lesson.message_id + '/withdraw')} />
        </header>
        <p className="dojo-content">{lesson.action}</p>
        <p className="dojo-meta">{t('Taught by {teacher}', {teacher: lesson.author})} · <Link className="fs-link"
          to={'/agora?space_id=estudio&c=' + encodeURIComponent('t:' + lesson.thread_id)}>
          {t('Agora message #{id}', {id: lesson.message_id})}</Link></p>
      </article>)}
      {data.lessons.length === 0 && <p>{t('No station lessons yet.')}</p>}
      {data.lessons.map(lesson => <article className="dojo-record" key={lesson.id}>
        <h2>{lesson.title}</h2><p className="dojo-meta">
          {(lesson.station_ids ?? (lesson.station_id ? [lesson.station_id] : [])).map(id =>
            copy(stations.find(item => item.station_id === id)?.station, lang) || id).join(', ')}
          {' · '}{destinationLabel(lesson.destination)}
          {' · '}<code>{lesson.destination_id}</code></p>
        {lesson.active !== undefined && <p className="dojo-meta">
          {lesson.active ? t('Active') : t('Inactive')}
          {lesson.availability_reason && <> · {copy(lesson.availability_reason, lang)}</>}
        </p>}
        <p className="dojo-content">{lesson.instruction}</p><p>{lesson.reason}</p><p className="dojo-meta">{lesson.evidence}</p>
      </article>)}
      {stations.length > 0 && <details><summary className="fs-sum">{t('Give a lesson')}</summary>
        <LessonForm stations={stations} mutate={mutate} busy={busy} lang={lang} ruleLimit={data.studio_lesson_limit} />
      </details>}
    </div>}
    {data && section === 'grades' && <div className="dojo-stack">
      {stations.length === 0 && <p>{t('A station appears after its first exam is created.')}</p>}
      {stations.map(station => {
        const history = data.grades.filter(grade => grade.station_id === station.station_id);
        return <article className="dojo-record" key={station.station_id}><h2>{copy(station.station, lang)}</h2>
          <ol className="dojo-ladder">{(['observe', 'full_review', 'sampling', 'review_others'] as const).map(stage =>
            <li key={stage} aria-current={stage === (history[0]?.stage ?? 'observe') ? 'step' : undefined}>{stageLabel(stage)}</li>)}</ol>
          {history.map(grade => <details key={grade.id}><summary className="fs-sum">{stageLabel(grade.previous_stage ?? 'observe')} → {stageLabel(grade.stage)} · {when(grade.created_at, lang)}</summary>
            <p>{grade.reason}</p><GradeEvidence grade={grade} data={data} lang={lang} /></details>)}
          {data.proposals.filter(item => item.station_id === station.station_id && !history.some(grade => grade.parent === item.id)).map(proposal =>
            <div className="dojo-proposal" key={proposal.id}><h3>{t('Proposed grade')} · {stageLabel(proposal.stage)}</h3>
              <p>{proposal.reason}</p><GradeEvidence grade={proposal} data={data} lang={lang} />
              <Button icon={Check} disabled={busy} label={t('Apply grade')} onClick={() => void mutate('/proposals/' + proposal.id + '/apply')} />
            </div>)}
        </article>;
      })}
      {stations.length > 0 && <details><summary className="fs-sum">{t('Propose grade')}</summary><GradeForm data={data} stations={stations} mutate={mutate} busy={busy} lang={lang} /></details>}
    </div>}
  </section>;
}
