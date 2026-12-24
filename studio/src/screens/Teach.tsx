import { serverSaid } from '../lib/server-said';
import { Check, CircleStop, Eye, Play, RefreshCw, Trash2 } from 'lucide-react';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router';
import { Button, EmptyState, Skeleton } from '../components';
import { createAutomation, type Schedule } from '../adapters/automations';
import * as api from '../adapters/teach';
import { getLang, t, tn } from '../i18n';
import './teach.css';

/** A task shown once: what the person did beside what Faustus would do with another case, until it has a name. */

const STATES: Record<string, string> = {
  question: 'Needs an answer', ready: 'Not tried yet', tried: 'Rehearsed', asking: 'Stopped to ask', failed: 'Did not work', kept: 'Kept',
};
const TRIED: Record<string, string> = { done: 'Done in the rehearsal', would: 'Would do this', skipped: 'Not needed', paused: 'Asks', failed: 'Did not work', waiting: 'Not reached' };
const WHY: Record<string, string> = {
  answered: 'You chose it', said: 'You said it while showing it', differs: 'It changes between demonstrations', same: 'The same in both demonstrations',
  today: "It was that day's date", read: 'Read on the page', left: 'Left as it was', case: 'It belongs to the case', signin: 'It is what you sign in with',
};
const say = (label: api.Label) => (getLang() === 'es' ? label.es : label.en) ?? label.en ?? label.es ?? '';

const KEYS_ES: Record<string, string> = { enter: 'Intro', shift: 'Mayús', space: 'Espacio', delete: 'Supr', backspace: 'Retroceso', tab: 'Tabulador' };
const keysSaid = (keys: string) => keys.split('+').map((k) => (k === 'win' ? 'Windows' : (getLang() === 'es' && KEYS_ES[k]) || k.charAt(0).toUpperCase() + k.slice(1))).join('+');

function didText(s: api.DidStep): string {
  const name = s.target?.name || s.target?.role || '';
  const row = s.target?.of && s.target.row ? ` (${s.target.row[0]})` : '';
  const value = s.secret ? '•••' : s.unread ? '…' : api.plain(s.value);
  switch (s.action) {
    case 'open': return t('Open {url}', { url: s.url ?? '' });
    case 'type': return t('Type “{value}” in “{name}”', { value, name });
    case 'select': return t('Choose “{value}” in “{name}”', { value, name });
    case 'check': return t('Tick “{name}”', { name: name + row });
    case 'uncheck': return t('Untick “{name}”', { name: name + row });
    case 'key': return t('Press {keys}', { keys: keysSaid(s.keys ?? '') });
    case 'file': return t('Attach “{value}” to “{name}”', { value, name });
    case 'drag': return t('Drag “{value}” to “{name}”', { value: s.source?.name ?? '', name });
    default: return t('Press “{name}”', { name: name + row });
  }
}

function Shot({ src, alt }: { src: string; alt: string }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" className="fs-teach__shot" onClick={() => setOpen(true)} aria-label={t('Enlarge: {what}', { what: alt })}><img src={src} alt={alt} loading="lazy" /></button>
      {open && <dialog className="fs-teach__zoom" open onClick={() => setOpen(false)} onKeyDown={(e) => e.key === 'Escape' && setOpen(false)}><button type="button" autoFocus aria-label={t('Close')}><img src={src} alt={alt} /></button></dialog>}
    </>
  );
}

function Watch({ current, pc, onChange, onLearned }: { current: api.Recording; pc: boolean; onChange: () => void; onLearned: (id: string) => void }) {
  const [title, setTitle] = useState('');
  const [url, setUrl] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const run = async (work: () => Promise<unknown>) => {
    setBusy(true); setError('');
    try { await work(); } catch (e) { setError(t((e as Error).message)); } finally { setBusy(false); onChange(); }
  };
  const on = ['recording', 'paused', 'waiting'].includes(current.state);
  if (on) {
    return (
      <section className="fs-teach__live" aria-label={t('Watching')} data-testid="teach-live">
        <div className="fs-teach__bar">
          <strong>{current.title}</strong>
          <span className="fs-teach__dim">{current.state === 'waiting' ? t('Press {keys} to start', { keys: current.shortcut ?? '' }) : tn(current.steps ?? 0, '{n} step', '{n} steps')}</span>
          <Button variant="primary" size="sm" icon={CircleStop} label={t('Finish showing')} loading={busy} testId="teach-finish"
            onClick={() => void run(async () => { const l = await api.finish(); onLearned(l.id); })} />
        </div>
        <ol className="fs-teach__outline" start={Math.max(1, (current.steps ?? 0) - (current.outline?.length ?? 0) + 1)}>{(current.outline ?? []).map((line, i) => <li key={`${i}-${line}`}>{line}</li>)}</ol>
        <form className="fs-teach__form" onSubmit={(e) => { e.preventDefault(); if (note.trim()) void run(async () => { await api.recorder('note', { text: note }); setNote(''); }); }}>
          <label className="fs-teach__grow"><span>{t('Say something about it')}</span><input value={note} onChange={(e) => setNote(e.target.value)} placeholder={t('This changes every time')} /></label>
          <Button type="submit" size="sm" label={t('Note it')} disabled={!note.trim() || busy} />
        </form>
        {error && <p role="alert" className="fs-teach__error">{error}</p>}
      </section>
    );
  }
  return (
    <form className="fs-teach__form" onSubmit={(e) => { e.preventDefault(); void run(() => api.recorder('watch', { title, url, language: getLang() })); }}>
      <label className="fs-teach__grow"><span>{t('Task to show')}</span><input value={title} onChange={(e) => setTitle(e.target.value)} /></label>
      <label className="fs-teach__grow"><span>{t('Page where you do it')}</span><input value={url} onChange={(e) => setUrl(e.target.value)} placeholder={pc ? t('Empty: the windows of this PC') : ''} inputMode="url" spellCheck={false} /></label>
      <Button type="submit" variant="primary" size="sm" icon={Eye} label={t('Watch this')} loading={busy} disabled={current.state === 'off'} testId="teach-watch" />
      {error && <p role="alert" className="fs-teach__error">{error}</p>}
    </form>
  );
}

function Questions({ lesson, act }: { lesson: api.Lesson; act: Act }) {
  const [answers, setAnswers] = useState<Record<string, string>>({});
  if (!lesson.questions.length) return null;
  return (
    <form className="fs-teach__block" data-testid="teach-questions" onSubmit={(e) => { e.preventDefault(); void act('answer', { answers }); }}>
      {lesson.questions.map((q) => (
        <fieldset key={q.id}><legend>{q.question}</legend>
          {q.options.length === 0 && <input aria-label={q.question} value={answers[q.id] ?? ''} onChange={(e) => setAnswers({ ...answers, [q.id]: e.target.value })} />}
          {q.options.map((o) => <label key={o} className="fs-teach__option"><input type="radio" name={q.id} checked={answers[q.id] === o} onChange={() => setAnswers({ ...answers, [q.id]: o })} />{o}</label>)}
        </fieldset>
      ))}
      <Button type="submit" variant="primary" size="sm" label={t('Send answers')} disabled={lesson.questions.some((q) => !answers[q.id])} />
    </form>
  );
}

type Act = (action: Parameters<typeof api.act>[1], body?: Record<string, unknown>) => Promise<void>;

function Values({ lesson, act, busy }: { lesson: api.Lesson; act: Act; busy: boolean }) {
  if (!lesson.values.length) return null;
  const why = (v: api.Value) => (v.because && WHY[v.because] ? t(WHY[v.because]) : v.why);
  return (
    <table className="fs-teach__table">
      <thead><tr><th>{t('Value of the task')}</th><th>{t('That day')}</th><th>{t('Next time')}</th><th>{t('Why')}</th></tr></thead>
      <tbody>
        {lesson.values.map((v) => (
          <tr key={v.n}>
            <td>{v.label}</td><td className="fs-teach__value">{api.plain(v.value)}</td>
            <td><div className="fs-teach__seg" role="group" aria-label={v.label}>
              <button type="button" disabled={busy} aria-pressed={v.kind === 'param'} onClick={() => v.kind !== 'param' && void act('answer', { values: { [v.n]: 'param' } })}>{t('It changes')}</button>
              <button type="button" disabled={busy} aria-pressed={v.kind === 'constant'} onClick={() => v.kind !== 'constant' && void act('answer', { values: { [v.n]: 'constant' } })}>{t('It stays')}</button>
            </div></td>
            <td className="fs-teach__dim">{why(v)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Case({ lesson, act, busy }: { lesson: api.Lesson; act: Act; busy: boolean }) {
  const start = () => Object.fromEntries(lesson.procedure.params.map((p) => [p.name, api.plain(lesson.inputs?.[p.name] ?? lesson.suggested[p.name])]));
  const [raw, setRaw] = useState<Record<string, string>>(start);
  const names = lesson.procedure.params.map((p) => p.name).join();
  // eslint-disable-next-line react-hooks/exhaustive-deps -- only when the parameters themselves change
  useEffect(() => { setRaw(start()); }, [lesson.id, names]);
  return (
    <form className="fs-teach__form" onSubmit={(e) => { e.preventDefault(); void act('try', { inputs: api.typedInputs(lesson.procedure.params, raw) }); }}>
      {lesson.procedure.params.map((p) => (
        <label key={p.name}><span>{p.description || p.name}</span>
          {p.type === 'bool'
            ? <select value={raw[p.name] === '✓' || raw[p.name] === 'true' ? 'true' : 'false'} onChange={(e) => setRaw({ ...raw, [p.name]: e.target.value })}><option value="true">{t('Yes')}</option><option value="false">{t('No')}</option></select>
            : p.choices?.length
              ? <select value={raw[p.name] ?? ''} onChange={(e) => setRaw({ ...raw, [p.name]: e.target.value })}>{p.choices.map((c) => <option key={c}>{c}</option>)}</select>
              : <input type={p.type === 'date' ? 'date' : 'text'} value={raw[p.name] ?? ''} onChange={(e) => setRaw({ ...raw, [p.name]: e.target.value })} />}
        </label>
      ))}
      <Button type="submit" variant={lesson.state === 'tried' || lesson.state === 'kept' ? 'secondary' : 'primary'} size="sm" icon={Play} label={t('Rehearse with this case')} loading={busy} testId="teach-try" />
    </form>
  );
}

function Side({ lesson }: { lesson: api.Lesson }) {
  const demo = lesson.demos[0];
  return (
    <table className="fs-teach__side" data-testid="teach-side">
      <thead><tr><th>{t('What you did')}</th><th>{t('What it would do')}</th></tr></thead>
      <tbody>
        {lesson.pairs.map((p) => {
          const last = p.did[p.did.length - 1];
          const shot = last?.shots?.after ?? last?.shots?.screen;
          const tried = p.tried?.result.shots;
          const mine = tried?.after ?? tried?.before ?? tried?.screen;
          const args = api.shownArgs(p.tried?.args ?? {});
          const does = p.tried ? api.withValues(say(p.label), lesson.run?.inputs ?? lesson.inputs) : say(p.label);
          const wrote = p.tried?.args.action === 'type' || p.tried?.args.action === 'select' ? api.plain(p.tried.args.value) : '';
          return (
            <tr key={p.id} data-state={p.tried?.state ?? 'new'}>
              <td><div className="fs-teach__cell">
                <ol>{p.did.map((s) => <li key={s.n} value={s.n}>{didText(s)}{s.said?.map((q) => <q key={q}>{q}</q>)}</li>)}</ol>
                {shot && <Shot src={api.shot(lesson.id, demo, shot)} alt={didText(last)} />}
              </div></td>
              <td><div className="fs-teach__cell">
                <div>
                  <p>{does}{wrote && !does.includes(wrote) ? `: ${wrote}` : ''}</p>
                  {p.tried && <p className="fs-teach__dim">{t(TRIED[p.tried.state] ?? p.tried.state)}{p.tried.result.note || p.tried.note ? `. ${p.tried.result.note || p.tried.note}` : ''}</p>}
                  {args.length > 0 && <dl>{args.map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>}
                </div>
                {mine && p.tried?.result.session && <Shot src={api.shot(lesson.id, p.tried.result.session, mine, lesson.run?.run_id)} alt={does} />}
              </div></td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function Keep({ lesson, act, busy }: { lesson: api.Lesson; act: Act; busy: boolean }) {
  const [name, setName] = useState(lesson.procedure.name);
  const [phrase, setPhrase] = useState(lesson.procedure.phrases[0] ?? '');
  const blocked = lesson.questions.length > 0 || lesson.state === 'asking' || lesson.state === 'failed';
  return (
    <form className="fs-teach__form" onSubmit={(e) => { e.preventDefault(); void act('keep', { name, phrases: phrase.trim() ? [phrase.trim()] : [] }); }}>
      <label className="fs-teach__grow"><span>{t('Name')}</span><input value={name} onChange={(e) => setName(e.target.value)} required /></label>
      <label className="fs-teach__grow"><span>{t('How you will ask for it')}</span><input value={phrase} onChange={(e) => setPhrase(e.target.value)} /></label>
      <Button type="submit" variant={lesson.state === 'tried' ? 'primary' : 'secondary'} size="sm" icon={Check} label={lesson.state === 'kept' ? t('Save changes') : t('Save it')} loading={busy} disabled={blocked || !name.trim()} testId="teach-keep" />
    </form>
  );
}

function Plan({ lesson }: { lesson: api.Lesson }) {
  const [when, setWhen] = useState<Schedule>('monthly');
  const [day, setDay] = useState(1);
  const [time, setTime] = useState('09:00');
  const [done, setDone] = useState('');
  const [days, setDays] = useState<Record<string, number>>({});
  const inputs = lesson.inputs ?? lesson.suggested;
  const dates = lesson.procedure.params.filter((p) => p.type === 'date' && inputs[p.name]);
  // A date is kept as days from the day it runs: the same due date every month would be of no use.
  const away = (p: api.Param) => days[p.name] ?? Math.max(0, Math.round((Date.parse(String(inputs[p.name])) - Date.now()) / 864e5) || 0);
  const save = async () => {
    try {
      await createAutomation({ name: lesson.procedure.name, task_type: 'action', action: 'run_procedure', schedule: when, scheduled_time: time, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        ...(when === 'daily' ? {} : { scheduled_day: when === 'weekly' ? day - 1 : day }), 
        prompt: JSON.stringify({ procedure: lesson.procedure.id, inputs: { ...inputs, ...Object.fromEntries(dates.map((p) => [p.name, { $date: away(p) }])) } }) });
      setDone(t('Added to your automations.'));
    } catch (e) { setDone(t((e as Error).message)); }
  };
  return (
    <form className="fs-teach__form" onSubmit={(e) => { e.preventDefault(); void save(); }}>
      <label><span>{t('Repeat it')}</span><select value={when} onChange={(e) => { setWhen(e.target.value as Schedule); setDay(1); }}><option value="daily">{t('Every day')}</option><option value="weekly">{t('Every week')}</option><option value="monthly">{t('Every month')}</option></select></label>
      {when !== 'daily' && <label><span>{when === 'weekly' ? t('Day of the week (1 = Monday)') : t('Day of the month')}</span><input type="number" min={1} max={when === 'weekly' ? 7 : 28} value={day} onChange={(e) => setDay(Number(e.target.value))} /></label>}
      <label><span>{t('Time')}</span><input type="time" value={time} onChange={(e) => setTime(e.target.value)} /></label>
      {dates.map((p) => <label key={p.name}><span>{t('{name}: days after each time', { name: p.description || p.name })}</span><input type="number" min={0} max={730} value={away(p)} onChange={(e) => setDays({ ...days, [p.name]: Number(e.target.value) })} /></label>)}
      <Button type="submit" size="sm" label={t('Schedule')} testId="teach-schedule" />
      {done && <span role="status">{done} <Link to="/automations">{t('Automations')}</Link></span>}
    </form>
  );
}

function Detail({ lesson, onChange, onGone }: { lesson: api.Lesson; onChange: (l: api.Lesson) => void; onGone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const act: Act = async (action, body = {}) => {
    setBusy(true); setError('');
    try { const next = await api.act(lesson.id, action, body); if (action === 'discard') onGone(); else onChange(next); }
    catch (e) { setError(t((e as Error).message)); } finally { setBusy(false); }
  };
  return (
    <article className="fs-teach__detail" data-testid="teach-lesson" data-state={lesson.state}>
      <header className="fs-teach__bar">
        <h2>{lesson.procedure.name || lesson.title}</h2><span className="fs-teach__dim">{t(STATES[lesson.state] ?? lesson.state)}</span>
        {lesson.state !== 'kept' && <Button variant="ghost" size="sm" icon={Trash2} label={t('Discard')} onClick={() => { if (window.confirm(t('Discard this lesson? The demonstration stays in Baird.'))) void act('discard'); }} />}
      </header>
      {error && <p role="alert" className="fs-teach__error">{error}</p>}
      <Questions lesson={lesson} act={act} />
      {lesson.run?.state === 'paused' && (
        <div className="fs-teach__block" role="group" aria-label={t('Question')} data-testid="teach-paused">
          <p>{t(lesson.run.question ?? '')}</p>
          <div className="fs-teach__bar">{(lesson.run.options ?? []).map((o) => { const [label, reply] = typeof o === 'string' ? [o, o] : [o.label, o.value]; return <Button key={reply} size="sm" label={t(label)} disabled={busy} onClick={() => void act('go_on', { reply })} />; })}</div>
        </div>
      )}
      {lesson.run?.failed && <p role="alert" className="fs-teach__error">{serverSaid(lesson.run.failed.why)}</p>}
      <Values lesson={lesson} act={act} busy={busy} />
      {lesson.questions.length === 0 && <Case lesson={lesson} act={act} busy={busy} />}
      <Side lesson={lesson} />
      {lesson.dropped.length > 0 && <details className="fs-teach__dim"><summary>{tn(lesson.dropped.length, '{n} step left out', '{n} steps left out')}</summary><ul>{lesson.dropped.map((d) => <li key={d.n}>{d.n}. {d.why}</li>)}</ul></details>}
      <Keep key={`${lesson.id}:${lesson.procedure.name}:${lesson.procedure.phrases[0] ?? ''}`} lesson={lesson} act={act} busy={busy} />
      {lesson.state === 'kept' && <Plan lesson={lesson} />}
    </article>
  );
}

export function TeachScreen() {
  const [params, setParams] = useSearchParams();
  const openId = params.get('lesson') ?? '';
  const fromBaird = params.get('demo') ?? '';
  const [all, setAll] = useState<api.Overview | null>(null);
  const [lesson, setLesson] = useState<api.Lesson | null>(null);
  const [error, setError] = useState('');
  const [reading, setReading] = useState('');
  const asked = useRef('');

  const reload = useCallback(async () => { try { setAll(await api.overview()); setError(''); } catch (e) { setError(t((e as Error).message)); } }, []);
  const open = useCallback((id: string) => setParams({ lesson: id }), [setParams]);
  const learn = useCallback(async (demo: string) => {
    setReading(demo); setError('');
    try { const made = await api.learn(demo); open(made.id); await reload(); } catch (e) { setError(t((e as Error).message)); setParams({}); } finally { setReading(''); }
  }, [open, reload, setParams]);

  useEffect(() => { void reload(); }, [reload]);
  useEffect(() => { if (fromBaird && asked.current !== fromBaird) { asked.current = fromBaird; void learn(fromBaird); } }, [fromBaird, learn]);
  useEffect(() => {
    let alive = true;
    setLesson((cur) => (cur?.id === openId ? cur : null));
    if (openId) api.lesson(openId).then((l) => alive && setLesson(l)).catch((e) => alive && setError(t((e as Error).message)));
    return () => { alive = false; };
  }, [openId]);
  const live = ['recording', 'paused', 'waiting'].includes(all?.current.state ?? '');
  useEffect(() => { if (!live) return; const timer = setInterval(() => void reload(), 1500); return () => clearInterval(timer); }, [live, reload]);

  const taken = new Set((all?.lessons ?? []).flatMap((l) => l.demos));
  const waiting = (all?.demos ?? []).filter((d) => !taken.has(d.id));
  return (
    <div className="fs-screen fs-teach" data-testid="teach">
      <header className="fs-screen__head"><h1 className="fs-screen__title">{t('Teach a task')}</h1>
        <Button variant="ghost" size="sm" icon={RefreshCw} label={t('Reload')} onClick={() => void reload()} /></header>
      {error && <p role="alert" className="fs-teach__error">{error}</p>}
      {all?.baird && <p role="alert" className="fs-teach__error">{t('Baird does not answer: {why}', { why: t(all.baird) })}</p>}
      {all && <Watch current={all.current} pc={Boolean(all.pc)} onChange={() => void reload()} onLearned={(id) => { open(id); void reload(); }} />}
      {all === null && !error && <Skeleton label={t('Reading the lessons')} count={3} height="36px" />}
      {all && all.lessons.length === 0 && waiting.length === 0 && !live && <EmptyState icon={Eye} title={t('No tasks shown yet')} body={t('Write the page above and do the task there once.')} />}
      {all && (all.lessons.length > 0 || waiting.length > 0) && (
        <div className="fs-teach__layout">
          <nav aria-label={t('Tasks')}>
            {all.lessons.map((l) => <button key={l.id} type="button" aria-current={l.id === openId} onClick={() => open(l.id)}><span>{l.title}</span><small>{t(STATES[l.state] ?? l.state)}</small></button>)}
            {waiting.map((d) => <button key={d.id} type="button" disabled={Boolean(reading)} onClick={() => void learn(d.id)}><span>{d.title}</span><small>{reading === d.id ? t('Reading it') : t('Turn into a procedure')}</small></button>)}
          </nav>
          <div>
            {(reading || (openId && !lesson && !error)) && <Skeleton label={t('Reading the demonstration')} count={4} height="48px" />}
            {lesson && !reading && <Detail key={lesson.id} lesson={lesson} onChange={(l) => { setLesson(l); void reload(); }} onGone={() => { setParams({}); setLesson(null); void reload(); }} />}
          </div>
        </div>
      )}
    </div>
  );
}
