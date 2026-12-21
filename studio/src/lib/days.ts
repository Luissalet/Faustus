import { locale, t } from '../i18n';

/**
 * A list by day, the way one remembers it: today, yesterday, this week, last
 * week, and then the month. Pure over the clock it is given.
 */
export interface DayGroup<T> { key: string; label: string; items: T[] }

const startOfDay = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
const DAY = 86_400_000;

/** Monday first, as a week is written here. */
const weekday = (d: Date) => (d.getDay() + 6) % 7;

export function dayKey(at: number, now = Date.now()): { key: string; label: string } {
  const today = startOfDay(new Date(now));
  const days = Math.round((today - startOfDay(new Date(at))) / DAY);
  if (days <= 0) return { key: 'today', label: t('Today') };
  if (days === 1) return { key: 'yesterday', label: t('Yesterday') };
  const sinceMonday = weekday(new Date(now));
  if (days <= sinceMonday) return { key: 'week', label: t('This week') };
  if (days <= sinceMonday + 7) return { key: 'last', label: t('Last week') };
  const d = new Date(at);
  const sameYear = d.getFullYear() === new Date(now).getFullYear();
  const name = d.toLocaleDateString(locale(), sameYear ? { month: 'long' } : { month: 'long', year: 'numeric' });
  return { key: `${d.getFullYear()}-${d.getMonth()}`, label: name.charAt(0).toUpperCase() + name.slice(1) };
}

export function byDay<T>(items: T[], at: (item: T) => number, now = Date.now()): DayGroup<T>[] {
  const groups: DayGroup<T>[] = [];
  for (const item of items) {
    const { key, label } = dayKey(at(item), now);
    let group = groups.find((g) => g.key === key);
    if (!group) groups.push(group = { key, label, items: [] });
    group.items.push(item);
  }
  return groups;
}

/** The time as short as the day around it allows: `03:12`, `mié`, `12 nov`. */
export function shortWhen(at: number, now = Date.now()): string {
  if (!at) return '';
  const { key } = dayKey(at, now);
  const d = new Date(at);
  if (key === 'today' || key === 'yesterday') return d.toLocaleTimeString(locale(), { hour: '2-digit', minute: '2-digit' });
  if (key === 'week' || key === 'last') return d.toLocaleDateString(locale(), { weekday: 'short' });
  return d.toLocaleDateString(locale(), { day: 'numeric', month: 'short' });
}
