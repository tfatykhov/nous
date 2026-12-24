/** The calendar uses local civil days. UTC midnight can fall on a different day. */
export function dayKey(date: Date): string {
  return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, '0'), String(date.getDate()).padStart(2, '0')].join('-');
}

export function dayName(date: Date): string {
  return date.toLocaleDateString('en-US', {
    weekday: 'long', month: 'long', day: 'numeric',
    year: date.getFullYear() === new Date().getFullYear() ? undefined : 'numeric',
  });
}

export type Range = { from: string; to: string };

export function rangeName({ from, to }: Range): string {
  const label = (day: string) => dayName(new Date(day + 'T12:00:00'));
  return from === to ? label(from) : label(from) + ' to ' + label(to);
}
