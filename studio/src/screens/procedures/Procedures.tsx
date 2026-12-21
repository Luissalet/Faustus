import { History, ListTree, Pencil, Play, Power, RefreshCw, Search, Trash2 } from 'lucide-react';
import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router';
import * as api from '../../adapters/procedures';
import { Button, EmptyState, Skeleton } from '../../components';
import { getLang, t, tn } from '../../i18n';
import * as say from './say';
import './procedures.css';

const when = (at: number | null | undefined) => (at ? new Date(at * 1000).toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' }) : '—');
const count = (n: number) => n.toLocaleString();
const message = (e: unknown) => (e as Error).message;

const STATUS: Record<api.Status, () => string> = { active: () => t('On'), draft: () => t('Draft'), disabled: () => t('Off') };
const RUN_STATE: Record<string, () => string> = {
  done: () => t('Done'), failed: () => t('Stopped'), paused: () => t('Waiting for you'), rehearsed: () => t('Rehearsed'), cancelled: () => t('Cancelled'), running: () => t('Running'),
};
const STEP_STATE: Record<string, () => string> = {
  done: () => t('Done'), failed: () => t('Stopped here'), paused: () => t('Waiting for you'), would: () => t('Would do'), skipped: () => t('Not needed'), waiting: () => t('Not reached'),
};

function Pieces({ pieces }: { pieces: say.Piece[] }) {
  return (
    <>
      {pieces.map((p, i) => {
        if (typeof p === 'string') return <span key={i}>{p}</span>;
        if ('input' in p) return <span key={i} className="fs-prc__input">{p.input}</span>;
        return <span key={i} className="fs-prc__from">{p.text} <span className="fs-prc__muted">({p.from})</span></span>;
      })}
    </>
  );
}

function List({ rows, openId, onOpen }: { rows: api.Row[]; openId: string; onOpen: (id: string) => void }) {
  return (
    <table className="fs-prc__table" data-testid="procedures-list">
      <thead>
        <tr>
          <th>{t('Procedure')}</th><th>{t('State')}</th><th className="fs-prc__n">{t('Runs')}</th><th className="fs-prc__n">{t('Without model')}</th>
          <th className="fs-prc__n">{t('Tokens saved')}</th><th>{t('Last run')}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.id} data-active={r.id === openId} data-off={r.status !== 'active'}>
            <td>
              <button type="button" className="fs-prc__open" onClick={() => onOpen(r.id)}>{r.name}</button>
              {r.notice && <span className="fs-prc__notice" data-kind={r.notice.kind}>{r.notice.kind === 'corrected' ? t('Corrected, version {n}', { n: r.notice.version ?? '' }) : t('Stops at {where}', { where: r.notice.where })}</span>}
            </td>
            <td>{STATUS[r.status]()}</td>
            <td className="fs-prc__n">{count(r.numbers.runs)}</td>
            <td className="fs-prc__n">{count(r.numbers.without_model)}</td>
            <td className="fs-prc__n">{count(r.numbers.tokens_saved)}</td>
            <td>{when(r.numbers.last_run_at)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function StepRow({ step, n, onSave }: { step: api.Step; n: number; onSave: (step: Record<string, unknown>) => Promise<void> }) {
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const own = getLang() === 'es' ? step.label.es : step.label.en;
  const app = say.appName(step);

  async function save() {
    setError('');
    let body: Record<string, unknown>;
    try {
      body = JSON.parse(draft ?? '') as Record<string, unknown>;
    } catch (e) {
      setError(message(e));
      return;
    }
    setBusy(true);
    try {
      await onSave({ ...body, id: step.id });
      setDraft(null);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <li className="fs-prc__step" data-testid="procedure-step">
      <div className="fs-prc__row">
        <span className="fs-prc__num">{n}</span>
        <strong>{own || say.toolName(step.tool)}</strong>
        {app && <span className="fs-prc__muted">{app}</span>}
        {step.effect === 'external' && <span className="fs-prc__effect">{t('cannot be undone')}</span>}
        {step.effect === 'write' && <span className="fs-prc__effect">{t('writes')}</span>}
        {step.confirm && <span className="fs-prc__effect">{t('asks first')}</span>}
        <span className="fs-prc__grow" />
        <Button variant="ghost" size="sm" icon={Pencil} label={draft === null ? t('Edit') : t('Close')}
          onClick={() => setDraft(draft === null ? JSON.stringify({ tool: step.tool, args: step.args, checks: step.checks, effect: step.effect, timeout_s: step.timeout_s, ...(step.when ? { when: step.when } : {}), label: step.label }, null, 2) : null)} />
      </div>
      {draft === null ? (
        <dl className="fs-prc__args">
          {step.when && <><dt>{t('Only if')}</dt><dd><Pieces pieces={say.value(step.when.value)} /> {say.check({ key: '', field: '', op: step.when.op, expected: step.when.expected })}</dd></>}
          {say.args(step).map(([name, pieces]) => <div key={name} className="fs-prc__pair"><dt>{name}</dt><dd><Pieces pieces={pieces} /></dd></div>)}
          {step.tool === 'page_fields' && say.pageRules(step).map((f) => <div key={f.name} className="fs-prc__pair"><dt>{f.name}</dt><dd>{f.rules.join(' · ')}</dd></div>)}
          {step.checks.length > 0 && <div className="fs-prc__pair"><dt>{t('Checks')}</dt><dd>{step.checks.map(say.check).join(' · ')}</dd></div>}
        </dl>
      ) : (
        <div className="fs-prc__editor">
          <textarea className="fs-field fs-prc__json" rows={Math.min(24, draft.split('\n').length + 1)} spellCheck={false} aria-label={t('Step {n}', { n })} value={draft} onChange={(e) => setDraft(e.target.value)} />
          {error && <p className="fs-prc__error" role="alert">{error}</p>}
          <Button variant="primary" size="sm" label={t('Save as a new version')} loading={busy} onClick={() => void save()} />
        </div>
      )}
    </li>
  );
}

function Report({ run, onRun }: { run: api.Run; onRun: (run: api.Run) => void }) {
  const [reply, setReply] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  async function go(answer?: string) {
    setBusy(true);
    setError('');
    try {
      onRun(await api.resume(run.run_id, answer));
      setReply('');
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="fs-prc__report" data-state={run.state} data-testid="procedure-report" aria-live="polite">
      <p><strong>{(RUN_STATE[run.state] ?? (() => run.state))()}</strong> <span className="fs-prc__muted">{t('{s} s · version {n}', { s: run.seconds, n: run.version })}</span></p>
      {run.answer && <pre className="fs-prc__answer">{run.answer}</pre>}
      <ol className="fs-prc__ran">
        {run.steps.map((s) => (
          <li key={s.id} data-state={s.state}>
            <details>
              <summary>
                <span>{say.toolName(s.tool)}</span> <span className="fs-prc__muted">{(STEP_STATE[s.state] ?? (() => s.state))()}{s.ms ? ` · ${s.ms} ms` : ''}</span>
                {s.note && <span className="fs-prc__error">{s.note}</span>}
              </summary>
              <pre>{JSON.stringify(s.args ?? {}, null, 1)}</pre>
              {s.result !== undefined && s.result !== null && <pre>{typeof s.result === 'string' ? s.result : JSON.stringify(s.result, null, 1)}</pre>}
            </details>
          </li>
        ))}
      </ol>
      {run.state === 'paused' && (
        <form className="fs-prc__row" onSubmit={(e) => { e.preventDefault(); void go(reply); }}>
          <label className="fs-prc__field fs-prc__grow"><span>{run.question}</span><input className="fs-field" value={reply} onChange={(e) => setReply(e.target.value)} /></label>
          <Button variant="primary" size="sm" type="submit" label={t('Answer and continue')} loading={busy} disabled={!reply.trim()} />
        </form>
      )}
      {run.state === 'failed' && <Button variant="secondary" size="sm" label={t('Try again from this step')} loading={busy} onClick={() => void go()} />}
      {error && <p className="fs-prc__error" role="alert">{error}</p>}
    </div>
  );
}

function RunForm({ proc, onDone }: { proc: api.Procedure; onDone: () => void }) {
  const [values, setValues] = useState<Record<string, string>>(() => Object.fromEntries(proc.params.map((p) => [p.name, String(p.default ?? p.example ?? '')])));
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [report, setReport] = useState<api.Run | null>(null);
  async function go(mode: 'run' | 'rehearse') {
    setBusy(mode);
    setError('');
    try {
      setReport(await api.run(proc.id, Object.fromEntries(Object.entries(values).filter(([, v]) => v !== '')), mode));
      onDone();
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy('');
    }
  }
  const writes = proc.steps.some((s) => s.effect !== 'read');
  return (
    <Section title={t('Run')}>
      <div className="fs-prc__row fs-prc__fields">
        {proc.params.map((p) => (
          <label key={p.name} className="fs-prc__field">
            <span>{p.name}</span>
            <input className="fs-field" value={values[p.name] ?? ''} title={p.description} data-testid={`procedure-input-${p.name}`} onChange={(e) => setValues({ ...values, [p.name]: e.target.value })} />
          </label>
        ))}
        <Button variant="primary" size="sm" icon={Play} label={t('Run')} loading={busy === 'run'} disabled={busy !== '' || proc.status === 'disabled'} onClick={() => void go('run')} />
        {writes && <Button variant="secondary" size="sm" label={t('Rehearse')} title={t('Reads for real and says what it would write')} loading={busy === 'rehearse'} disabled={busy !== ''} onClick={() => void go('rehearse')} />}
      </div>
      {error && <p className="fs-prc__error" role="alert">{error}</p>}
      {report && <Report run={report} onRun={(r) => { setReport(r); onDone(); }} />}
    </Section>
  );
}

function Section({ title, extra, children }: { title: string; extra?: ReactNode; children: ReactNode }) {
  return (
    <section className="fs-prc__section" aria-label={title}>
      <div className="fs-prc__row"><h3>{title}</h3><span className="fs-prc__grow" />{extra}</div>
      {children}
    </section>
  );
}

function Texts({ proc, onSave }: { proc: api.Procedure; onSave: (changes: Record<string, unknown>) => Promise<void> }) {
  const [name, setName] = useState(proc.name);
  const [phrases, setPhrases] = useState(proc.phrases.join('\n'));
  const [answer, setAnswer] = useState(proc.answer.text ?? '');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const lines = phrases.split('\n').map((l) => l.trim()).filter(Boolean);
  const changes = {
    ...(name.trim() !== proc.name ? { name: name.trim() } : {}),
    ...(lines.join('\n') !== proc.phrases.join('\n') ? { phrases: lines } : {}),
    ...(answer !== (proc.answer.text ?? '') ? { answer: { ...proc.answer, write: undefined, text: answer } } : {}),
  };
  async function save() {
    setBusy(true);
    setError('');
    try {
      await onSave(changes);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Section title={t('Request and answer')}>
      <label className="fs-prc__field"><span>{t('Name')}</span><input className="fs-field" value={name} onChange={(e) => setName(e.target.value)} /></label>
      <label className="fs-prc__field"><span>{t('Asked as, one per line')}</span><textarea className="fs-field" rows={Math.max(2, Math.min(8, phrases.split('\n').length))} value={phrases} onChange={(e) => setPhrases(e.target.value)} /></label>
      <label className="fs-prc__field">
        <span>{proc.answer.write ? t('Answer (now the model writes it)') : t('Answer')}</span>
        <textarea className="fs-field" rows={Math.max(2, Math.min(10, answer.split('\n').length))} value={answer} onChange={(e) => setAnswer(e.target.value)} />
      </label>
      {error && <p className="fs-prc__error" role="alert">{error}</p>}
      {Object.keys(changes).length > 0 && <div><Button variant="primary" size="sm" label={t('Save as a new version')} loading={busy} onClick={() => void save()} /></div>}
    </Section>
  );
}

function Detail({ id, onChanged, onGone }: { id: string; onChanged: () => void; onGone: () => void }) {
  const [proc, setProc] = useState<api.Procedure | null>(null);
  const [versions, setVersions] = useState<api.Version[]>([]);
  const [report, setReport] = useState<api.Run | null>(null);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    try {
      const [p, v] = await Promise.all([api.load(id), api.versions(id)]);
      setProc(p);
      setVersions(v);
      setError('');
    } catch (e) {
      setError(message(e));
    }
  }, [id]);
  useEffect(() => { setProc(null); setReport(null); void load(); }, [load]);

  const act = async (work: Promise<unknown>) => {
    try {
      await work;
      await load();
      onChanged();
    } catch (e) {
      setError(message(e));
    }
  };
  const save = async (changes: Record<string, unknown>, step?: Record<string, unknown>) => {
    await api.edit(id, changes, step);
    await load();
    onChanged();
  };

  if (error && !proc) return <p className="fs-prc__error" role="alert">{error}</p>;
  if (!proc) return <Skeleton label={t('Reading the procedure')} count={4} height="48px" />;
  const n = proc.numbers;
  const notice = proc.meta.notice;
  return (
    <div className="fs-prc__detail" data-testid="procedure-detail">
      <div className="fs-prc__row">
        <h2>{proc.name}</h2>
        <span className="fs-prc__grow" />
        <Button variant="secondary" size="sm" icon={Power} label={proc.status === 'active' ? t('Turn off') : t('Turn on')} onClick={() => void act(api.setStatus(id, proc.status === 'active' ? 'disabled' : 'active'))} />
        <Button variant="ghost" size="sm" icon={Trash2} label={t('Delete')} onClick={() => { if (window.confirm(t('Delete “{name}” with its versions, cases and runs?', { name: proc.name }))) void api.remove(id).then(onGone).catch((e) => setError(message(e))); }} />
      </div>
      <p className="fs-prc__muted">
        {STATUS[proc.status]()} · {t('version {n}', { n: proc.version })} · {t('{passed} of {total} cases', { passed: proc.tested.passed ?? 0, total: proc.tested.total ?? 0 })}
        {n.seconds !== null && ` · ${n.seconds} s`}{n.model_seconds ? ` (${t('{s} s with the model', { s: n.model_seconds })})` : ''}
        {n.tokens_each ? ` · ${t('{n} tokens saved each time', { n: count(n.tokens_each) })}` : ''}
      </p>
      {notice && (
        <p className="fs-prc__note" data-kind={notice.kind}>
          {notice.kind === 'corrected' ? t('It stopped at {where}. The model solved it and version {n} includes the correction: {why}', { where: notice.where, n: notice.version ?? '', why: notice.why })
            : t('It stops at {where}. No correction was found: {why}', { where: notice.where, why: notice.why })}
        </p>
      )}
      {(proc.meta.notes ?? []).map((x) => <p key={x} className="fs-prc__muted">{t(x)}</p>)}
      {error && <p className="fs-prc__error" role="alert">{error}</p>}

      <RunForm key={`${proc.id}:${proc.version}`} proc={proc} onDone={() => { void load(); onChanged(); }} />

      <Section title={t('Steps')}>
        <ol className="fs-prc__steps">{proc.steps.map((s, i) => <StepRow key={`${proc.version}:${s.id}`} step={s} n={i + 1} onSave={(step) => save({}, step)} />)}</ol>
      </Section>

      <Texts key={`t${proc.id}:${proc.version}`} proc={proc} onSave={(c) => save(c)} />

      <Section title={t('Versions')} extra={<History size={14} aria-hidden />}>
        <table className="fs-prc__table">
          <tbody>
            {versions.map((v) => (
              <tr key={v.version} data-active={v.current}>
                <td className="fs-prc__n">{v.version}</td>
                <td>{v.note || (v.made_by === 'person' ? t('Edited by hand') : v.made_by)}</td>
                <td className="fs-prc__muted">{v.tested.total ? t('{passed} of {total} cases', { passed: v.tested.passed ?? 0, total: v.tested.total }) : ''}</td>
                <td className="fs-prc__muted">{when(v.created_at)}</td>
                <td className="fs-prc__end">{v.current ? t('In use') : <Button variant="ghost" size="sm" label={t('Use this one')} onClick={() => void act(api.useVersion(id, v.version))} />}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Section>

      {proc.runs.length > 0 && (
        <Section title={t('Last runs')}>
          <table className="fs-prc__table">
            <tbody>
              {proc.runs.map((r) => (
                <tr key={r.run_id} data-active={report?.run_id === r.run_id}>
                  <td><button type="button" className="fs-prc__open" onClick={() => void api.loadRun(r.run_id).then(setReport).catch((e) => setError(message(e)))}>{when(r.started_at)}</button></td>
                  <td>{(RUN_STATE[r.state] ?? (() => r.state))()}</td>
                  <td className="fs-prc__n">{r.seconds} s</td>
                  <td className="fs-prc__muted">{r.model_tokens ? t('{n} tokens', { n: count(r.model_tokens) }) : t('Without model')}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {report && <Report run={report} onRun={(r) => { setReport(r); void load(); onChanged(); }} />}
        </Section>
      )}

      {proc.cases.length > 0 && (
        <Section title={t('Cases it is tested with')}>
          <ul className="fs-prc__cases">{proc.cases.map((c) => <li key={c.id}><span>{c.request}</span><span className="fs-prc__muted">{c.answer}</span></li>)}</ul>
        </Section>
      )}
    </div>
  );
}

export function ProceduresScreen() {
  const [params, setParams] = useSearchParams();
  const openId = params.get('p') ?? '';
  const [rows, setRows] = useState<api.Row[] | null>(null);
  const [repeated, setRepeated] = useState<api.Repeated[]>([]);
  const [error, setError] = useState('');
  const [said, setSaid] = useState<string[]>([]);
  const [busy, setBusy] = useState('');

  const load = useCallback(async () => {
    try {
      const got = await api.list();
      setRows(got.procedures);
      setRepeated(got.repeated);
      setError('');
    } catch (e) {
      setError(message(e));
      setRows((cur) => cur ?? []);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const open = (id: string) => setParams(id ? { p: id } : {});
  async function compile(body: Parameters<typeof api.compile>[0], key: string) {
    setBusy(key);
    setSaid([]);
    setError('');
    try {
      const got = await api.compile(body);
      setSaid([
        ...(got.scanned ? [t('{n} solved requests read', { n: got.scanned.added })] : []),
        ...got.compiled.map((p) => t('New procedure: {name}', { name: p.name })),
        ...(got.not_compiled ?? []).map((r) => `${r.last}: ${r.why}`),
        ...(got.compiled.length || got.not_compiled?.length ? [] : [t('Nothing has been solved three times the same way yet')]),
      ]);
      await load();
      if (got.compiled.length === 1) open(got.compiled[0].id);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy('');
    }
  }

  return (
    <div className="fs-screen fs-prc" data-testid="procedures">
      <header className="fs-screen__head">
        <h1 className="fs-screen__title">{t('Procedures')}</h1>
        <div className="fs-prc__row">
          <Button variant="secondary" size="sm" icon={Search} label={t('Look for repeated work')} title={t('Reads the stored conversations')} loading={busy === 'scan'} disabled={busy !== ''} onClick={() => void compile({ scan: true }, 'scan')} />
          <Button variant="ghost" size="sm" icon={RefreshCw} label={t('Reload')} onClick={() => void load()} />
        </div>
      </header>
      {error && <p className="fs-prc__error" role="alert">{error}</p>}
      {said.length > 0 && <ul className="fs-prc__said" role="status">{said.map((s, i) => <li key={i}>{s}</li>)}</ul>}
      {rows === null && <Skeleton label={t('Reading the procedures')} count={3} height="40px" />}
      {rows && rows.length === 0 && !error && <EmptyState icon={ListTree} title={t('No procedures yet')} body={t('What is solved three times the same way appears here and runs without a model from then on.')} />}
      {rows && rows.length > 0 && <List rows={rows} openId={openId} onOpen={open} />}
      {repeated.length > 0 && (
        <Section title={t('Repeats, not a procedure yet')}>
          <table className="fs-prc__table">
            <tbody>
              {repeated.slice(0, 12).map((r) => (
                <tr key={r.signature}>
                  <td>{r.last}</td>
                  <td className="fs-prc__n">{tn(r.times, '{n} time', '{n} times')}</td>
                  <td className="fs-prc__end">{r.times >= 3 && <Button variant="ghost" size="sm" label={t('Make a procedure')} loading={busy === r.signature} disabled={busy !== ''} onClick={() => void compile({ cases: r.cases, read_pages: true }, r.signature)} />}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </Section>
      )}
      {openId && <Detail key={openId} id={openId} onChanged={() => void load()} onGone={() => { open(''); void load(); }} />}
    </div>
  );
}
