import { ArrowLeft, ListTree, Pencil, Play, Power, RefreshCw, Search, Trash2 } from 'lucide-react';
import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router';
import * as api from '../../adapters/procedures';
import { Button, EmptyState, Skeleton } from '../../components';
import { getLang, t, tn } from '../../i18n';
import { Rich } from '../rich';
import * as say from './say';
import { describeStep } from '../studio/steps';
import './procedures.css';

const when = (at: number | null | undefined) => (at ? new Date(at * 1000).toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' }) : '—');
const count = (n: number) => n.toLocaleString();
const secs = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 2 });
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
        return <span key={i} className="fs-prc__from">{p.text} <span className="fs-prc__muted">({say.words(p.from)})</span></span>;
      })}
    </>
  );
}

const NOTICE: Record<api.Notice['kind'], (n: api.Notice) => string> = {
  corrected: (n) => t('Corrected, version {n}', { n: n.version ?? '' }),
  stuck: (n) => t('Stops at {where}', { where: n.step ? say.words(n.step) : n.where }),
  disputed: () => t('Its last answer was called wrong'),
};

function List({ rows, openId, onOpen }: { rows: api.Row[]; openId: string; onOpen: (id: string) => void }) {
  return (
    <table className="fs-prc__table" data-testid="procedures-list">
      <thead>
        <tr>
          <th>{t('Procedure')}</th><th className="fs-prc__n">{t('Times run')}</th><th className="fs-prc__n">{t('Without model')}</th><th className="fs-prc__n">{t('Tokens saved')}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.id} data-active={r.id === openId} data-off={r.status !== 'active'}>
            <td>
              <button type="button" className="fs-prc__open" aria-current={r.id === openId || undefined} onClick={() => onOpen(r.id)}>{r.name}</button>
              {r.status !== 'active' && <span className="fs-prc__notice">{STATUS[r.status]()}</span>}
              {r.notice && <span className="fs-prc__notice" data-kind={r.notice.kind}>{NOTICE[r.notice.kind](r.notice)}</span>}
            </td>
            <td className="fs-prc__n">{count(r.numbers.runs)}</td>
            <td className="fs-prc__n">{count(r.numbers.without_model)}</td>
            <td className="fs-prc__n">{count(r.numbers.tokens_saved)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Facts({ proc }: { proc: api.Procedure }) {
  const n = proc.numbers;
  const rows: [string, string][] = [
    [t('State'), STATUS[proc.status]()],
    [t('Version'), String(proc.version)],
    [t('Cases it solves'), t('{passed} of {total}', { passed: proc.tested.passed ?? 0, total: proc.tested.total ?? 0 })],
    ...(n.seconds !== null ? [[t('Duration'), `${secs(n.seconds)} s`] as [string, string]] : []),
    ...(n.model_seconds ? [[t('With the model'), `${secs(n.model_seconds)} s`] as [string, string]] : []),
    ...(n.tokens_each ? [[t('Tokens saved each time'), count(n.tokens_each)] as [string, string]] : []),
    [t('Last run'), when(n.last_run_at)],
  ];
  return <dl className="fs-prc__facts">{rows.map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>;
}

/** The changes a step proposes in a document: what goes, what comes and why, instead of the text the tool is given. */
function proposedChanges(step: api.Step): { from: string; to: string; why: string }[] {
  if (!/suggest_document$/.test(step.tool)) return [];
  const list = step.args.suggestions;
  if (Array.isArray(list)) return list.map((x) => ({ from: String(x?.find ?? ''), to: String(x?.replace ?? ''), why: String(x?.reason ?? '') }));
  const text = Object.values(step.args).find((v): v is string => typeof v === 'string' && v.includes('<<<FIND>>>')) ?? '';
  return [...text.matchAll(/<<<FIND>>>([\s\S]*?)<<<SUGGEST>>>([\s\S]*?)(?:<<<REASON>>>([\s\S]*?))?<<<END>>>/g)]
    .map((m) => ({ from: m[1].trim(), to: m[2].trim(), why: (m[3] ?? '').trim() }));
}

function StepRow({ step, n, onSave }: { step: api.Step; n: number; onSave: (step: Record<string, unknown>) => Promise<void> }) {
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const own = getLang() === 'es' ? step.label.es : step.label.en;
  const app = say.appName(step);
  const changes = proposedChanges(step);
  // The same sentence a conversation shows for this tool: «Leer», «Proponer».
  const line = describeStep({ id: step.id, tool: step.tool, label: '', state: 'succeeded', round: 0, command: JSON.stringify(step.args) });

  const values = Object.values(step.args);
  const saidAbove = !own && !step.app && values.length === 1 && typeof values[0] === 'string' && values[0].trim() === line.object;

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
        <strong title={say.toolName(step.tool)}>{own || line.verb}</strong>
        {!own && line.object && !line.object.startsWith('{') && !step.app && <span className="fs-prc__object">{line.object}</span>}
        {app && <span className="fs-prc__muted">{app}</span>}
        {step.effect === 'external' && <span className="fs-prc__effect">{t('cannot be undone')}</span>}
        {step.effect === 'write' && <span className="fs-prc__effect">{t('writes')}</span>}
        {step.confirm && <span className="fs-prc__effect">{t('asks first')}</span>}
        <span className="fs-prc__grow" />
        <Button variant="ghost" size="sm" icon={Pencil} label={draft === null ? t('Edit') : t('Close')}
          onClick={() => setDraft(draft === null ? JSON.stringify({ tool: step.tool, args: step.args, checks: step.checks, effect: step.effect, timeout_s: step.timeout_s, ...(step.when ? { when: step.when } : {}), ...(step.unless ? { unless: step.unless } : {}), label: step.label }, null, 2) : null)} />
      </div>
      {draft === null ? (
        <dl className="fs-prc__args">
          {step.when && <div className="fs-prc__pair"><dt>{t('Only if')}</dt><dd>{say.condition(step.when)}</dd></div>}
          {step.unless && <div className="fs-prc__pair"><dt>{t('Except if')}</dt><dd>{say.condition(step.unless)}</dd></div>}
          {changes.map((c, i) => (
            <div key={i} className="fs-prc__change">
              <p>{c.from && <del>{c.from}</del>} {c.to && <ins>{c.to}</ins>}</p>
              {c.why && <p className="fs-prc__muted">{c.why}</p>}
            </div>
          ))}
          {!changes.length && !saidAbove && say.args(step).map(([name, pieces]) => <div key={name} className="fs-prc__pair"><dt>{name}</dt><dd><Pieces pieces={pieces} /></dd></div>)}
          {step.tool === 'page_fields' && say.pageRules(step).map((f) => <div key={f.name} className="fs-prc__pair"><dt>{say.words(f.name)}</dt><dd>{f.rules.map((x, i) => <span key={i} className="fs-prc__line">{i ? t('or {rule}', { rule: x }) : x}</span>)}</dd></div>)}
          {step.checks.length > 0 && <div className="fs-prc__pair"><dt>{t('Checks')}</dt><dd>{step.checks.map((c) => <span key={c.key} className="fs-prc__line">{say.check(c)}</span>)}</dd></div>}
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
  async function go(answer?: string, allow?: boolean | 'task') {
    setBusy(true);
    setError('');
    try {
      onRun(await (allow === undefined ? api.resume(run.run_id, answer) : api.allowRun(run.run_id, allow)));
      setReply('');
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="fs-prc__report" data-state={run.state} data-testid="procedure-report" aria-live="polite">
      <p><strong>{(RUN_STATE[run.state] ?? (() => run.state))()}</strong> <span className="fs-prc__muted">{t('{s} s, version {n}', { s: secs(run.seconds), n: run.version })}</span></p>
      {run.answer && <div className="fs-prc__answer"><Rich text={run.answer} /></div>}
      <ol className="fs-prc__ran">
        {run.steps.map((s) => (
          <li key={s.id} data-state={s.state}>
            <details open={(s.state === 'paused' && Boolean(run.approval_id)) || undefined}>
              <summary>
                <span>{say.toolName(s.tool)}</span> <span className="fs-prc__muted">{(STEP_STATE[s.state] ?? (() => s.state))()}{s.ms ? `, ${s.ms} ms` : ''}</span>
                {s.state === 'failed' && run.failed?.checks?.length
                  ? run.failed.checks.map((c) => <span key={c.key} className="fs-prc__error fs-prc__line">{t('Expected: {check}. Found: {found}', { check: say.check(c), found: say.found(c.found) })}</span>)
                  : s.note && <span className="fs-prc__error">{s.note}</span>}
              </summary>
              <pre>{JSON.stringify(s.args ?? {}, null, 1)}</pre>
              {s.result !== undefined && s.result !== null && !(s.state === 'paused' && run.approval_id) && <pre>{typeof s.result === 'string' ? s.result : JSON.stringify(s.result, null, 1)}</pre>}
            </details>
          </li>
        ))}
      </ol>
      {run.state === 'paused' && run.approval_id && (
        <div className="fs-prc__row" data-testid="procedure-permission">
          <span className="fs-prc__grow">{t(run.question ?? '')}</span>
          <Button variant="primary" size="sm" label={t('Allow once')} loading={busy} onClick={() => void go(undefined, true)} />
          <Button variant="secondary" size="sm" label={t('Allow for this task')} disabled={busy} onClick={() => void go(undefined, 'task')} />
          <Button variant="secondary" size="sm" label={t('Deny')} disabled={busy} onClick={() => void go(undefined, false)} />
        </div>
      )}
      {run.state === 'paused' && !run.approval_id && (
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
            <span>{say.words(p.name)}</span>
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
  const other = proc.answer.else;
  const [otherwise, setOtherwise] = useState(other?.text ?? '');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const lines = phrases.split('\n').map((l) => l.trim()).filter(Boolean);
  const changes = {
    ...(name.trim() !== proc.name ? { name: name.trim() } : {}),
    ...(lines.join('\n') !== proc.phrases.join('\n') ? { phrases: lines } : {}),
    ...(answer !== (proc.answer.text ?? '') || otherwise !== (other?.text ?? '')
      ? { answer: { ...proc.answer, ...(answer !== (proc.answer.text ?? '') ? { write: undefined, text: answer } : {}), ...(other ? { else: { ...other, ...(otherwise !== (other.text ?? '') ? { write: undefined, text: otherwise } : {}) } } : {}) } } : {}),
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
      <label className="fs-prc__field"><span>{t('Asked as, one per line')}</span><textarea className="fs-field" rows={Math.max(1, Math.min(8, phrases.split('\n').length))} value={phrases} onChange={(e) => setPhrases(e.target.value)} /></label>
      <label className="fs-prc__field">
        <span>{proc.answer.write ? t('Answer (now the model writes it)') : proc.answer.when ? t('Answer if {condition}', { condition: say.condition(proc.answer.when) }) : t('Answer')}</span>
        <textarea className="fs-field" rows={Math.max(1, Math.min(10, answer.split('\n').length))} value={answer} onChange={(e) => setAnswer(e.target.value)} />
      </label>
      {other && (
        <label className="fs-prc__field">
          <span>{other.write ? t('Otherwise (now the model writes it)') : t('Otherwise')}</span>
          <textarea className="fs-field" rows={Math.max(1, Math.min(10, otherwise.split('\n').length))} value={otherwise} onChange={(e) => setOtherwise(e.target.value)} />
        </label>
      )}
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
  const notice = proc.meta.notice;
  const at = notice ? (notice.step ? say.words(notice.step) : notice.where) : '';
  const why = notice ? (notice.said?.length ? notice.said.map(say.phrase).join('; ') : notice.why) : '';
  return (
    <div className="fs-prc__detail" data-testid="procedure-detail">
      <div className="fs-prc__row">
        <h2>{proc.name}</h2>
        <span className="fs-prc__grow" />
        <Button variant="secondary" size="sm" icon={Power} label={proc.status === 'active' ? t('Disable') : t('Enable')} onClick={() => void act(api.setStatus(id, proc.status === 'active' ? 'disabled' : 'active'))} />
        <Button variant="ghost" size="sm" icon={Trash2} label={t('Delete')} onClick={() => { if (window.confirm(t('Delete “{name}” with its versions, cases and runs?', { name: proc.name }))) void api.remove(id).then(onGone).catch((e) => setError(message(e))); }} />
      </div>
      <Facts proc={proc} />
      {notice && (
        <p className="fs-prc__note" data-kind={notice.kind}>
          {notice.kind === 'corrected' ? t('It stopped at {where}. The model solved it and version {n} includes the correction: {why}', { where: at, n: notice.version ?? '', why })
            : notice.kind === 'disputed' ? t('The answer to “{where}” was called wrong. The model solves the next request and the two are compared.', { where: notice.where })
              : t('It stops at {where}. No correction was found: {why}', { where: at, why })}
        </p>
      )}
      {(proc.meta.notes ?? []).map((x, i) => <p key={i} className="fs-prc__muted">{say.phrase(x)}</p>)}
      {error && <p className="fs-prc__error" role="alert">{error}</p>}

      <RunForm key={`${proc.id}:${proc.version}`} proc={proc} onDone={() => { void load(); onChanged(); }} />

      <Section title={t('Steps')}>
        <ol className="fs-prc__steps">{proc.steps.map((s, i) => <StepRow key={`${proc.version}:${s.id}`} step={s} n={i + 1} onSave={(step) => save({}, step)} />)}</ol>
      </Section>

      <Texts key={`t${proc.id}:${proc.version}`} proc={proc} onSave={(c) => save(c)} />

      <Section title={t('Versions')}>
        <table className="fs-prc__table">
          <tbody>
            {versions.map((v) => (
              <tr key={v.version} data-active={v.current}>
                <td className="fs-prc__n">{v.version}</td>
                <td>{v.made_by === 'person' ? v.note || t('Edited by hand') : v.tested.changes?.length ? v.tested.changes.map((c, i) => <span key={i} className="fs-prc__line">{say.phrase(c)}</span>) : v.note || v.made_by}</td>
                <td className="fs-prc__muted fs-prc__date">{v.tested.total ? t('{passed} of {total} cases', { passed: v.tested.passed ?? 0, total: v.tested.total }) : ''}</td>
                <td className="fs-prc__muted fs-prc__date">{when(v.created_at)}</td>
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
                  <td className="fs-prc__n">{secs(r.seconds)} s</td>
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
          <ul className="fs-prc__cases">{proc.cases.map((c) => <li key={c.id}><span>{c.request}</span><span className="fs-prc__muted">{c.answer.replace(/\*\*|`/g, '')}</span></li>)}</ul>
        </Section>
      )}
    </div>
  );
}

/** Room for the list and the open one side by side. */
function useWide(): boolean {
  const [wide, setWide] = useState(() => window.matchMedia('(min-width: 1100px)').matches);
  useEffect(() => {
    const media = window.matchMedia('(min-width: 1100px)');
    const seen = () => setWide(media.matches);
    media.addEventListener('change', seen);
    return () => media.removeEventListener('change', seen);
  }, []);
  return wide;
}

export function ProceduresScreen() {
  const [params, setParams] = useSearchParams();
  const chosen = params.get('p') ?? '';
  const wide = useWide();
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

  const openId = chosen || (wide ? rows?.[0]?.id ?? '' : '');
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
        ...(got.not_compiled ?? []).map((r) => `${r.last}: ${r.said ? say.phrase(r.said) : r.why}`),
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
      {rows && (rows.length > 0 || repeated.length > 0) && (
        <div className="fs-prc__two" data-open={chosen !== ''}>
          <div className="fs-prc__side">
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
          </div>
          {openId && (
            <div className="fs-prc__main">
              <div className="fs-prc__back"><Button variant="ghost" size="sm" icon={ArrowLeft} label={t('All procedures')} onClick={() => open('')} /></div>
              <Detail key={openId} id={openId} onChanged={() => void load()} onGone={() => { open(''); void load(); }} />
            </div>
          )}
        </div>
      )}
    </div>
  );
}
