import { Check, ChevronDown, CircleDashed, FileDiff, GitCommitHorizontal, History, ShieldAlert, ShieldCheck, Undo2 } from 'lucide-react';
import { useState } from 'react';
import { Button, IconButton } from '../../components';
import type { CanvasCheck, HarnessCheck, HarnessSummary } from '../../adapters/chat';
import { commitFiles, commitProposal, fileDiff, restoreCheckpoint, revertFile } from '../../adapters/workspace';
import { Rich } from '../rich';
import { t, tn } from '../../i18n';
import { harnessOutcomeWords, VERDICT_WORDS } from './harness-status';
import { SavedEvidence } from './SavedEvidence';

/**
 * The reliability harness, shown where it happened: the turn summary
 * (what the tools really did, against what the answer claimed), the checks
 * that ran, the files that changed with a diff and a revert each, and
 * the turn's checkpoint with "back to before this turn" and "commit".
 *
 * The legacy shows this as 🛡 cards under the reply; here it is the same
 * information on the same rail vocabulary, with the actions inline.
 */

const CHECK_WORDS: Record<string, string> = {
  checkpoint: 'Checkpoint saved',
  auto_continue: 'Continues on its own',
  think_cutoff: 'Reasoning cut off',
  unverified: 'Unverified claims',
  unknown_tool: 'Unknown tool',
  empty_round: 'Empty round',
  rejected: 'Reply rejected',
  target_substituted: 'File silently substituted',
  syntax_error: 'Syntax error after editing',
  static_analysis: 'Static analysis',
  tests_running: 'Running tests',
  tests_failed: 'Tests failed',
  review_running: 'Reviewing the diff',
  review_issues: 'The review found problems',
  verified: 'Checks completed',
  advisory: 'Evidence notice',
  model_notice: 'Model notice',
  ui_smoke_failed: 'UI smoke test failed',
  ui_smoke_ok: 'UI smoke test passed',
  completion_gated: 'Not sealed as complete',
  no_action: 'No action taken',
  rewrite_policy: 'Whole-file rewrite refused',
  plan_tracker: 'Implementation plan',
  plan_continue: 'Continues the plan on its own',
  plan_continue_stop: 'Plan pending',
  contract_criteria: 'Requirements of the task',
  compacted: 'Earlier part summarised to make room',
  loop_stopped: 'Stopped: it was repeating itself',
  plan_gap: 'Parts of the request missing from the plan',
  teacher_takeover: 'A stronger model takes over',
  teacher_failed: 'The stronger model did not solve it either',
  skill_not_saved: 'Nothing new learned from this',
  round_thinking: 'Reasoning changed for this step',
  hooks: 'Hooks run',
  recovery: 'Recovering from a failure',
  todo_stall: 'The task list is not moving',
  no_progress: 'No progress: it tries another way',
  web_read_streak: 'Many pages read in a row',
  empty_search: 'Searches with no results',
  required_action: 'An action was missing',
  thinking_length_recovery: 'The reasoning ran long: shorter from here',
  language_mismatch: 'Another language: it writes it again in yours',
  design_check: 'Design problems found',
  design_pass: 'Design checked',
  draft_first_requested: 'It writes a draft first',
  handoff_requested: 'It leaves notes to go on later',
};

/** Why a check spoke, when the server sends a code and not a sentence. */
const WHY_WORDS: Record<string, string> = {
  rounds: 'more steps needed',
  progress_continue: 'there is work left',
  length: 'the answer was cut for its length',
  stream_interrupted: 'the connection was cut',
  transport_retry: 'the connection failed',
  engine_lost_recovered: 'the model server came back',
  image_input_refused: 'this model takes no images',
  context_overflow_compact: 'the conversation did not fit',
  degenerate_output_retry: 'the answer came out garbled',
  approval_echo: 'it repeated the permission question',
  local_no_cost_stop: 'local model, no cost',
  completion_audit: 'it checks that nothing is missing',
  completion_verifier: 'the last check found something',
  contract_gap: 'a requirement is missing',
  reference_context_echo: 'it repeated the context instead of answering',
  reference_context_echo_clean_retry: 'it repeated the context instead of answering',
  no_workspace_action: 'it said it would act and did not',
  undelivered_message: 'a message it announced was not sent',
  project_objective_unavailable: 'the project objective is not available',
  loop_breaker_stall: 'it was going in circles',
  time_limit: 'time ran out',
};

const GATE_WORDS: Record<string, string> = {
  tests_failed: 'the tests fail',
  ui_smoke_failed: 'the UI smoke test fails',
  changeset_contradicted: 'the checkpoint contradicts what was claimed',
  changeset_unproved: 'nothing backs what was claimed',
  criteria_unverified: 'some requirements of the task have no evidence',
};

const REASON_WORDS: Record<string, string> = {
  claims_without_mutation: 'claims changes it did not make',
  fabricated_paths: 'names files that do not exist',
  claimed_paths_untouched: 'names files it did not touch',
  no_tools: 'used no tools',
  ui_unverified: 'UI changes not verified in the browser',
  plan_without_action: 'an active plan was to be executed, but no tool was called',
  wrong_calculation: 'the calculation does not match the checked result',
  saved_links_count: 'the saved-link count does not match the observed result',
  saved_links_count_missing: 'the answer did not confirm the saved-link total',
  saved_links_source_missing: 'no successful query supports the saved-link total',
  wrong_weekday: 'a weekday does not match its date',
  thinking_aloud: 'the report contains unresolved working reasoning',
  busy_slot: 'a proposed time overlaps an observed busy slot',
  ungrounded_figure: 'a figure is not backed by observed sources',
  image_claim_without_tool: 'says an image was edited, but no image tool ran',
  verifier_edited: 'edited the script it used to check its own work',
};

export function CheckList({ checks }: { checks: HarnessCheck[] }) {
  if (!checks.length) return null;
  return (
    <ul className="fs-harness__checks" aria-label={t('Harness checks')}>
      {checks.map((c, i) => {
        const checkpointRunning = c.status === 'checkpoint_running';
        if (checkpointRunning && i < checks.length - 1) return null;
        const bad = ['unverified', 'rejected', 'syntax_error', 'tests_failed', 'review_issues', 'target_substituted', 'unknown_tool', 'ui_smoke_failed', 'completion_gated', 'rewrite_policy', 'canvas_not_met', 'canvas_partial', 'loop_stopped', 'teacher_failed'].includes(c.status);
        const good = c.status === 'verified' || c.status === 'ui_smoke_ok' || c.status === 'canvas_met';
        // The design-canvas closure check (src/design_canvas_check.py) sends
        // its sentence already written in the turn's language.
        if (c.status.startsWith('canvas_') && c.label) {
          return (
            <li key={`${c.status}-${i}`} className="fs-harness__check" data-tone={bad ? 'danger' : good ? 'success' : 'info'} data-testid="canvas-check-event">
              {good ? <ShieldCheck size={13} aria-hidden="true" /> : bad ? <ShieldAlert size={13} aria-hidden="true" /> : <CircleDashed size={13} aria-hidden="true" />}
              <span>{c.label}</span>
              {c.round !== undefined && <span className="fs-trace__meta">{t('round {n}', {n: c.round})}</span>}
            </li>
          );
        }
        const words = c.detail && (GATE_WORDS[c.detail] ?? WHY_WORDS[c.detail] ?? REASON_WORDS[c.detail]);
        const detail = words ? t(words) : c.detail;
        return (
          <li key={`${c.status}-${i}`} className="fs-harness__check" data-tone={bad ? 'danger' : good ? 'success' : 'info'}>
            {good ? <ShieldCheck size={13} aria-hidden="true" /> : bad ? <ShieldAlert size={13} aria-hidden="true" /> : <CircleDashed size={13} aria-hidden="true" />}
            <span>
              {checkpointRunning ? c.label : (CHECK_WORDS[c.status] ? t(CHECK_WORDS[c.status]) : c.status.replace(/_/g, ' '))}
              {c.label && !checkpointRunning ? ` · ${c.label}` : ''}
              {c.model ? ` · ${c.model}` : ''}
              {c.reasons && c.reasons.length > 0 ? `: ${c.reasons.map((r) => (REASON_WORDS[r] ? t(REASON_WORDS[r]) : r)).join(', ')}` : ''}
              {detail ? ` · ${detail}` : ''}
            </span>
            {c.round !== undefined && <span className="fs-trace__meta">{t('round {n}', {n: c.round})}</span>}
          </li>
        );
      })}
    </ul>
  );
}

/** The design canvas against the finished work, item by item. */
export function CanvasCheckList({ check }: { check: CanvasCheck }) {
  return (
    <details className="fs-harness__canvas" open={check.overall !== 'met'} data-testid="canvas-check" data-verdict={check.overall}>
      <summary>
        {check.overall === 'met' ? <ShieldCheck size={13} aria-hidden="true" /> : check.overall === 'unverified' ? <CircleDashed size={13} aria-hidden="true" /> : <ShieldAlert size={13} aria-hidden="true" />}
        <span>{check.label}</span>
      </summary>
      <ul className="fs-harness__canvas-items">
        {check.items.map((item) => (
          <li key={item.id} data-verdict={item.verdict} data-testid="canvas-check-item">
            <strong className="fs-harness__canvas-verdict">{item.verdictLabel}</strong>
            <span> {item.text}</span>
            {item.evidence && <span className="fs-trace__meta"> — {item.evidence}</span>}
          </li>
        ))}
      </ul>
    </details>
  );
}

export function PlanCard({ plan }: { plan: string }) {
  const done = (plan.match(/- \[[xX]\]/g) ?? []).length;
  const total = done + (plan.match(/- \[ \]/g) ?? []).length;
  const pretty = plan.replace(/- \[[xX]\] /g, '- ✅ ').replace(/- \[ \] /g, '- ⬜ ');
  return (
    <details className="fs-harness fs-harness--plan" open data-testid="studio-plan">
      <summary>
        <span className="fs-harness__title">Plan</span>
        {total > 0 && (
          <span className="fs-trace__meta">
            {done}/{total}
          </span>
        )}
      </summary>
      <Rich text={pretty} />
    </details>
  );
}

function ChangedFile({ path, workspace, checkpoint, onNotice, onOpen }: { path: string; workspace?: string; checkpoint?: string; onOpen?: (path: string) => void; onNotice: (t: string, tone?: 'info' | 'warning' | 'danger') => void }) {
  const [diff, setDiff] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [gone, setGone] = useState(false);

  const showDiff = async () => {
    if (!workspace) return;
    setOpen((v) => !v);
    if (diff !== null) return;
    try {
      const result = await fileDiff(workspace, path, checkpoint);
      setDiff(result.diff || (result.git ? t('(no changes against the base)') : t('(the folder is not a repository and there is no checkpoint for this turn)')));
    } catch (error) {
      setDiff(`${t('Could not read the diff')}: ${(error as Error).message}`);
    }
  };

  const revert = async () => {
    if (!workspace) return;
    setBusy(true);
    try {
      const action = await revertFile(workspace, path, checkpoint);
      setGone(true);
      onNotice(action === 'deleted_new_file' || action === 'deleted_untracked' ? t('{path} was new and is gone.', { path }) : t('{path} is as it was.', { path }));
    } catch (error) {
      onNotice(`${t('Could not revert {path}', { path })}: ${(error as Error).message}`, 'danger');
    } finally {
      setBusy(false);
    }
  };

  return (
    <li className="fs-harness__file" data-gone={gone || undefined}>
      <div className="fs-harness__file-row">
        {onOpen
          ? <button type="button" className="fs-harness__path" title={t('See its changes beside the chat')} disabled={gone} onClick={() => onOpen(path)}>{path}</button>
          : <code className="fs-harness__path">{path}</code>}
        <span className="fs-harness__file-keys">
          <IconButton icon={FileDiff} label={open ? t('Hide diff') : t('Show diff')} size="sm" disabled={!workspace} onClick={() => void showDiff()} />
          <IconButton icon={Undo2} label={t('Revert this file')} size="sm" disabled={!workspace || busy || gone} onClick={() => void revert()} />
        </span>
      </div>
      {open && <pre className="fs-studio__out fs-harness__diff">{diff ?? t('Reading…')}</pre>}
    </li>
  );
}

export function HarnessCard({
  summary,
  checks,
  answer,
  onNotice,
  onOpenFile,
  permissionAnswered = false,
}: {
  summary: HarnessSummary;
  checks: HarnessCheck[];
  answer: string;
  permissionAnswered?: boolean;
  onOpenFile?: (path: string) => void;
  onNotice: (t: string, tone?: 'info' | 'warning' | 'danger') => void;
}) {
  const [committing, setCommitting] = useState(false);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [restored, setRestored] = useState(false);
  const verdict = summary.changeset?.verdict;
  const outcomeWords = harnessOutcomeWords(summary.stopReason, permissionAnswered);
  const grade = summary.verification?.outcome;
  const unverified = grade === 'unverified' || checks.some((c) => c.status === 'unverified') || summary.stopReason === 'complete_unverified';
  const verified = !unverified && (grade === 'verified' || (grade === undefined && summary.changeset?.verified === true));
  const tests = summary.tests;
  const testsLine = tests && typeof tests === 'object' && ('passed' in tests || 'failed' in tests || 'status' in tests)
    ? `tests: ${String(tests.status ?? '')} ${tests.passed !== undefined ? `${tests.passed} ok` : ''} ${tests.failed !== undefined ? t('{n} failed', { n: String(tests.failed) }) : ''}`.replace(/\s+/g, ' ').trim()
    : null;

  const startCommit = async () => {
    if (!summary.workspace) return;
    setCommitting(true);
    try {
      const proposal = await commitProposal(summary.workspace, summary.mutations, answer);
      if (!proposal.git) {
        onNotice(t('The folder is not a git repository: nowhere to commit.'), 'warning');
        setCommitting(false);
        return;
      }
      setMessage(proposal.message);
    } catch (error) {
      onNotice(`${t('Could not prepare the commit')}: ${(error as Error).message}`, 'danger');
      setCommitting(false);
    }
  };

  const doCommit = async () => {
    if (!summary.workspace || !message.trim()) return;
    setBusy(true);
    try {
      const sha = await commitFiles(summary.workspace, summary.mutations, message.trim());
      onNotice(t('Committed ({sha}).', { sha: sha.slice(0, 10) }));
      setCommitting(false);
    } catch (error) {
      onNotice(`${t('The commit failed')}: ${(error as Error).message}`, 'danger');
    } finally {
      setBusy(false);
    }
  };

  const restoreAll = async () => {
    if (!summary.workspace || !summary.checkpoint) return;
    setBusy(true);
    try {
      const res = await restoreCheckpoint(summary.workspace, summary.checkpoint);
      setRestored(true);
      onNotice(t('Back to before this turn: {r} restored, {d} deleted{f}.', { r: res.restored, d: res.deleted, f: res.failed ? t(', {n} failed', { n: res.failed }) : '' }));
    } catch (error) {
      onNotice(`${t('Could not restore')}: ${(error as Error).message}`, 'danger');
    } finally {
      setBusy(false);
    }
  };

  return (
    <details className="fs-harness" open={unverified || summary.mutations.length > 0} data-testid="studio-harness" data-verdict={unverified ? 'unverified' : verified ? 'verified' : 'plain'}>
      <summary>
        {unverified ? <ShieldAlert size={14} aria-hidden="true" /> : verified ? <ShieldCheck size={14} aria-hidden="true" /> : <History size={14} aria-hidden="true" />}
        <span className="fs-harness__title">
          {unverified ? t('Unverified') : verified ? t('Verified') : t('Turn summary')}
        </span>
        <span className="fs-trace__meta">
          {tn(summary.toolCalls, '{n} tool', '{n} tools')}
          {summary.failedCalls ? ` · ${outcomeWords.failed === '{n} failed' ? tn(summary.failedCalls, '{n} failed#step', '{n} failed#steps') : t(outcomeWords.failed, { n: summary.failedCalls })}` : ''}
          {summary.mutations.length ? ` · ${tn(summary.mutations.length, '{n} change', '{n} changes')}` : ''}
          {` · ${t(outcomeWords.stop)}`}
        </span>
        <ChevronDown size={13} aria-hidden="true" className="fs-harness__chev" />
      </summary>

      <CheckList checks={checks} />

      {summary.canvasCheck && <CanvasCheckList check={summary.canvasCheck} />}

      {summary.uiVerify === 'missing' && (
        <p className="fs-notice" data-tone="warning" data-testid="ui-verify-missing">
          {t('UI changes were not verified in the browser')}
        </p>
      )}
      {summary.uiVerify === 'ok_smoke' && (
        <p className="fs-notice" data-tone="info" data-testid="ui-verify-smoke">
          {t('UI checked by the harness smoke test (server, assets, console), not in a browser session')}
        </p>
      )}

      {(verdict || testsLine) && (
        <p className="fs-harness__line">
          {verdict && <span title={summary.changeset?.confidence !== undefined ? `${t('Changes against what was claimed')}: ${verdict} (${Math.round(summary.changeset.confidence * 100)} %)` : undefined}>{VERDICT_WORDS[verdict] ? t(VERDICT_WORDS[verdict]) : verdict} </span>}
          {testsLine && <span>{testsLine}. </span>}
        </p>
      )}
      {summary.changeset && summary.changeset.unsupported.length > 0 && (
        <p className="fs-notice" data-tone="warning" data-testid="changeset-unsupported">
          {t('Said it changed these, and the checkpoint did not see it: {files}', { files: summary.changeset.unsupported.join(', ') })}
        </p>
      )}
      {summary.changeset && summary.changeset.unclaimed.length > 0 && (
        <p className="fs-notice" data-tone="warning" data-testid="changeset-unclaimed">
          {t('Changed these without saying so: {files}', { files: summary.changeset.unclaimed.join(', ') })}
        </p>
      )}
      {summary.changeset && <SavedEvidence key={summary.changeset.id} evidence={summary.changeset} />}

      {summary.mutations.length > 0 && (
        <ul className="fs-harness__files" aria-label={t('Changed files')}>
          {summary.mutations.map((path) => (
            <ChangedFile key={path} path={path} workspace={summary.workspace} checkpoint={summary.checkpoint} onNotice={onNotice} onOpen={onOpenFile} />
          ))}
        </ul>
      )}

      {summary.workspace && summary.mutations.length > 0 && (
        <div className="fs-studio__ask-actions">
          {summary.checkpoint && (
            <Button variant="danger" icon={Undo2} label={t('Back to before this turn')} size="sm" disabled={busy || restored} onClick={() => void restoreAll()} />
          )}
          {!committing && <Button icon={GitCommitHorizontal} label={t('Commit to git…')} size="sm" disabled={busy} onClick={() => void startCommit()} />}
        </div>
      )}
      {committing && (
        <div className="fs-studio__edit">
          <textarea className="fs-studio__input fs-studio__edit-input" value={message} rows={3} aria-label={t('Commit message')} onChange={(e) => setMessage(e.target.value)} />
          <div className="fs-studio__ask-actions">
            <Button variant="primary" icon={Check} label="Commit" size="sm" loading={busy} disabled={!message.trim()} onClick={() => void doCommit()} />
            <Button variant="ghost" label={t('Cancel')} size="sm" onClick={() => setCommitting(false)} />
          </div>
        </div>
      )}
      {summary.notes.length > 0 && <p className="fs-harness__notes">{summary.notes.join(' · ')}</p>}
    </details>
  );
}

/** One lazy entry for the transcript: live pieces while streaming, the
 *  card once the turn has settled. */
export default function Harness(props: {
  mode: 'live' | 'final';
  plan?: string;
  checks: HarnessCheck[];
  summary?: HarnessSummary;
  permissionAnswered?: boolean;
  answer: string;
  onOpenFile?: (path: string) => void;
  onNotice: (t: string, tone?: 'info' | 'warning' | 'danger') => void;
}) {
  if (props.mode === 'live') {
    return (
      <>
        {props.plan && <PlanCard plan={props.plan} />}
        {props.checks.length > 0 && <CheckList checks={props.checks} />}
      </>
    );
  }
  if (props.summary) {
    return <HarnessCard summary={props.summary} checks={props.checks} answer={props.answer} onNotice={props.onNotice} onOpenFile={props.onOpenFile} permissionAnswered={props.permissionAnswered} />;
  }
  return <CheckList checks={props.checks} />;
}
