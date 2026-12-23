<script lang="ts">
  // nous-core StatTile — one labeled statistic. `value` and `delta` arrive
  // PREFORMATTED (the catalog says so): the agent has already decided how
  // many decimals and what unit, so the renderer must not reformat them.
  import StatTile from './StatTile.svelte';
  import { store } from '../store.svelte';
  import { flexGrow, resolveDynamic, toDisplayString } from '../functions';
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

  const INTENTS = ['neutral', 'good', 'bad', 'warn'];

  const ctx = $derived({ dataModel: store.surfaces[surfaceId]?.dataModel ?? {}, scope });
  const label = $derived(toDisplayString(resolveDynamic(comp.label, ctx)));
  const value = $derived(toDisplayString(resolveDynamic(comp.value, ctx)));
  const delta = $derived(toDisplayString(resolveDynamic(comp.delta, ctx)));
  const intent = $derived(
    typeof comp.intent === 'string' && INTENTS.includes(comp.intent) ? comp.intent : 'neutral',
  );
</script>

<StatTile {label} {value} {delta} {intent} grow={flexGrow(comp.weight)} />
