import { isFiniteNumber, niceTicks, yDomain } from './chart';
import type { TableBlock } from './markdown';

export function measureWidth(node: HTMLElement, setWidth: (width: number) => void) {
  if (typeof ResizeObserver !== 'function') return;
  const observer = new ResizeObserver(() => setWidth(node.clientWidth));
  observer.observe(node);
  return { destroy: () => observer.disconnect() };
}

export interface Plot {
  kind: 'bar' | 'line';
  title: string;
  unit: string;
  labels: string[];
  series: { name: string; values: (number | null)[] }[];
}
export type Chart = Plot | {
  kind: 'figures';
  title: string;
  items: { label: string; value: string; delta?: string; tone?: string }[];
};

const shortDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
export function day(label: string): string {
  // ISO days are calendar labels. They never shift into yesterday in a western time zone.
  if (!/^\d{4}-\d{2}-\d{2}$/.test(label)) return label;
  const date = new Date(label);
  return Number.isFinite(date.getTime()) ? shortDate.format(date) : label;
}

export function axis(chart: Plot) {
  const values = chart.series.flatMap((s) => s.values.filter(isFiniteNumber));
  if (!values.length) return null;
  const nice = niceTicks(yDomain(values, chart.kind === 'bar'));
  return Number.isFinite(nice.domain.max - nice.domain.min) && nice.domain.max > nice.domain.min ? nice : null;
}

export function reading(value: number | null, unit: string): string {
  return value === null ? 'no reading' : String(value) + (unit ? ' ' + unit : '');
}

export function sentence(chart: Chart): string {
  const words = [chart.title || (chart.kind === 'line' ? 'Line chart' : 'Bar chart')];
  if (chart.kind === 'figures') {
    words.push(...chart.items.map((it) => it.label + ' ' + it.value + (it.delta ? ' (' + it.delta + ')' : '')));
  } else if (chart.kind === 'bar') {
    words.push(...chart.labels.map((label, i) => label + ' ' + reading(chart.series[0].values[i], chart.unit)));
  } else {
    const indices = chart.labels.map((_, i) => i).filter((i) => chart.series.some((s) => isFiniteNumber(s.values[i])));
    if (!indices.length) return words[0] + ', no readings.';
    const first = day(chart.labels[indices[0]]);
    words.push(indices.length === 1 ? first : first + ' to ' + day(chart.labels[indices.at(-1)!]));
    for (const s of chart.series) {
      const v = s.values.filter(isFiniteNumber);
      const prefix = chart.series.length > 1 ? s.name + ' ' : '';
      if (v.length <= 1) words.push(prefix + reading(v[0] ?? null, chart.unit));
      else words.push(prefix + 'from ' + v[0] + ' to ' + reading(v.at(-1)!, chart.unit),
        'lowest ' + Math.min(...v), 'highest ' + Math.max(...v));
    }
  }
  return words.join(', ') + '.';
}

export function numbers(chart: Chart): TableBlock {
  const header = chart.kind === 'figures' ? ['Figure', 'Value', 'Change'] :
    ['Label', ...chart.series.map((s) => s.name + (chart.unit ? ' (' + chart.unit + ')' : ''))];
  const cells = chart.kind === 'figures'
    ? chart.items.map((it) => [it.label, it.value, it.delta ?? ''])
    : chart.labels.map((label, i) => [label, ...chart.series.map((s) => String(s.values[i] ?? '–'))]);
  return { type: 'table', header, cells, alignment: header.map((_, i) => i ? 'right' : 'left') };
}
