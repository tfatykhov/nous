<script lang="ts">
  import { store } from '../store.svelte';
  import { resolveDynamic, toDisplayString } from '../functions';
  import { readSeries, isFiniteNumber, normalizeTone, toneVar, seriesVar } from '../chart';
  import LinePlot from './LinePlot.svelte';
  import type { Scope } from '../pointer';
  import type { A2uiComponent } from '../store.svelte';

  interface SeriesSpec {
    key: string;
    label?: string;
    tone?: string;
  }

  let {
    surfaceId,
    comp,
    scope = null,
  }: {
    surfaceId: string;
    comp: A2uiComponent;
    scope?: Scope | null;
    depth?: number;
    ancestors?: readonly string[];
  } = $props();

  const ctx = $derived({ dataModel: store.surfaces[surfaceId]?.dataModel ?? {}, scope });
  const series = $derived(readSeries(resolveDynamic({ path: String(comp.path ?? '') }, ctx)));
  const title = $derived(toDisplayString(comp.label));
  const yLabel = $derived(toDisplayString(comp.yLabel));
  const labels = $derived(series.points.map((p) => toDisplayString(p.t)));
  const specs = $derived(
    (Array.isArray(comp.series) ? (comp.series as SeriesSpec[]) : [])
      .filter((s) => s && typeof s.key === 'string')
      .slice(0, 4),
  );

  const lines = $derived(specs.map((spec) => ({
    name: spec.label ?? spec.key,
    values: series.points.map((p) => isFiniteNumber(p[spec.key]) ? p[spec.key] as number : null),
  })));
  const strokes = $derived(specs.map((s, i) =>
    s.tone && s.tone !== 'neutral' ? toneVar(normalizeTone(s.tone)) : seriesVar(i)));
  const emptyText = $derived(!series.ok ? 'not a series (' + series.shape + ')' :
    'no data' + (series.reason ? ' — ' + series.reason : ''));
</script>

<LinePlot chart={{kind: 'line', title, labels, unit: series.unit, series: lines}}
  {strokes} {yLabel} xLabel={toDisplayString(comp.xLabel)} {emptyText} />
