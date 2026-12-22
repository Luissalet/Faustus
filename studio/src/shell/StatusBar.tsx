import { CloudOff, Hourglass, ListChecks, Moon } from 'lucide-react';
import { useEffect, useState } from 'react';
import { Link, NavLink } from 'react-router';
import { nightPlan, type NightPlan } from '../adapters/nightTurn';
import { locale, t, tn } from '../i18n';
import { SparkVitals } from '../screens/studio/SparkVitals';
import { SphereChip } from '../screens/studio/SphereChip';
import { Vitals } from '../screens/studio/Vitals';
import { relativeTime } from '../adapters/home';
import { sessionActivity, useChatActivity, waitsForModel } from './activity';
import { useLine } from './useLine';

/**
 * The line at the foot of the window: what is running, when the night turn
 * starts and how loaded each machine is. The same on every screen, so nobody
 * has to go anywhere to know.
 */
export function StatusBar({ sphere }: { sphere: boolean }) {
  const activity = useChatActivity();
  const held = activity.running.filter((id) => waitsForModel(activity, id));
  const chats = activity.running.filter((id) => !held.includes(id) && sessionActivity(activity, id) !== 'waiting').length;
  const automationsHeld = Math.min(activity.waitingAutomations ?? 0, activity.activeAutomations ?? 0);
  const forModel = held.length + automationsHeld;
  const others = Object.keys(activity.workers ?? {}).length + (activity.backgroundJobs?.filter((job) => job.active).length ?? 0)
    + (activity.activeAutomations ?? 0) - automationsHeld + (activity.agoraWorkers ?? 0);
  const waiting = activity.awaiting.length;
  const parts = [
    chats ? tn(chats, '{n} conversation working', '{n} conversations working') : '',
    others ? tn(others, '{n} task running', '{n} tasks running') : '',
  ].filter(Boolean);
  return (
    <footer className="fs-status-bar" aria-label={t('Status')} data-testid="status-bar">
      <NavLink to="/activity" className="fs-status-bar__item" title={t('Activity')} data-testid="status-running">
        {parts.length > 0 && <span className="fs-live" data-state="running"><span className="fs-live__dot" aria-hidden="true" /></span>}
        <span>{parts.length ? parts.join(', ') : t('Nothing running')}</span>
      </NavLink>
      {forModel > 0 && (
        <Link to="/activity" className="fs-status-bar__item" title={activity.details[held[0]]?.detail || undefined} data-testid="status-for-model">
          <Hourglass size={12} aria-hidden="true" /><span>{tn(forModel, '{n} waits for the model', '{n} wait for the model')}</span>
        </Link>
      )}
      {waiting > 0 && (
        <Link to="/approvals" className="fs-status-bar__item" data-lit="" data-testid="status-waiting">
          <ListChecks size={13} aria-hidden="true" /><span>{tn(waiting, '{n} waits for your answer', '{n} wait for your answer')}</span>
        </Link>
      )}
      <span className="fs-spacer" />
      {sphere && <SphereChip />}
      <NightTurnNote />
      <Vitals busy={chats > 0} />
      <SparkVitals />
    </footer>
  );
}

/** Said only while there is no line: what is on screen was kept on this device, and when. */
export function LineNote() {
  const { off, kept } = useLine();
  if (!off) return null;
  return (
    <p className="fs-line-note" role="status" data-testid="line-note">
      <CloudOff size={13} aria-hidden="true" />
      <span>{kept ? t('No line. Kept {when}', { when: relativeTime(new Date(kept).toISOString()) }) : t('No line')}</span>
    </p>
  );
}

const NIGHT_EVERY_MS = 10 * 60_000;

/** «Night turn at 01:30», or how it is going; nothing at all when it is off. */
function NightTurnNote() {
  const [plan, setPlan] = useState<NightPlan | null>(null);
  useEffect(() => {
    let alive = true;
    const read = () => { if (!document.hidden || !plan) void nightPlan().then((next) => { if (alive) setPlan(next); }).catch(() => undefined); };
    read();
    const timer = window.setInterval(read, NIGHT_EVERY_MS);
    return () => { alive = false; window.clearInterval(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  if (!plan?.settings?.enabled || !plan.next?.start) return null;
  const at = new Date(plan.next.start * 1000).toLocaleTimeString(locale(), { hour: 'numeric', minute: '2-digit' });
  const label = plan.running ? t('Night turn working') : plan.next.skipped ? t('No night turn tonight') : t('Night turn at {time}', { time: at });
  return (
    <Link to="/settings?s=agent" className="fs-status-bar__item fs-status-bar__night" data-lit={plan.running || undefined} data-testid="status-night">
      <Moon size={12} aria-hidden="true" /><span>{label}</span>
    </Link>
  );
}
