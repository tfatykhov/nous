<script lang="ts">
  import { store } from '../store.svelte';
  import { resolveDynamic, toDisplayString } from '../functions';
  import { readSeries, isFiniteNumber, normalizeTone, toneVar } from '../chart';
  import BarPlot from './BarPlot.svelte';
  import type { Scope } from '../pointer';
  import type { A2uiComponent } from '../store.svelte';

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
  const labels = $derived(series.points.map((p) => toDisplayString(p.t)));
  const values = $derived(series.points.map((p) => isFiniteNumber(p.v) ? p.v : null));
  const emptyText = $derived(!series.ok ? 'not a series (' + series.shape + ')' :
    'no data' + (series.reason ? ' — ' + series.reason : ''));
</script>

<BarPlot chart={{kind: 'bar', title, labels, unit: series.unit, series: [{ name: title, values }]}}
  horizontal={comp.orientation === 'horizontal'} color={toneVar(normalizeTone(comp.tone))} {emptyText} />
