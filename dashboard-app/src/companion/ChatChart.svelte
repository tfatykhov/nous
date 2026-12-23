<script lang="ts">
  import { axis, numbers, sentence, type Chart } from './chartData';
  import LinePlot from './catalog/LinePlot.svelte';
  import BarPlot from './catalog/BarPlot.svelte';
  import StatTile from './catalog/StatTile.svelte';
  import ChatTable from './ChatTable.svelte';

  let { chart }: { chart: Chart } = $props();
  let open = $state(false);
  const drawable = $derived(chart.kind === 'figures' || axis(chart) !== null);
</script>

<figure>
  <figcaption>{chart.title}</figcaption>
  {#if chart.kind === 'figures'}
    <div class="figures" role="img" aria-label={sentence(chart)}>
      {#each chart.items as item}
        <StatTile label={item.label} value={item.value} delta={item.delta} intent={item.tone} />
      {/each}
    </div>
  {:else if !drawable}
    <span class="sr">{sentence(chart)}</span>
  {:else if chart.kind === 'line'}
    <LinePlot {chart} chat />
  {:else}
    <BarPlot {chart} chat />
  {/if}
  {#if drawable}
    <button aria-expanded={open} onclick={() => open = !open}>{open ? 'Hide' : 'Show'} numbers</button>
  {/if}
  {#if !drawable || open}
    <ChatTable table={numbers(chart)} plain />
  {/if}
</figure>

<style>
  :global([data-theme="nous-dark"]) figure { --chart-axis: var(--soft); }
  figure {
    margin: 0;
    width: min(100%, 560px);
    min-width: 0;
    overflow-wrap: anywhere;
    font-size: 0.875rem;
  }
  figcaption { font-size: 1rem; font-weight: 600; margin-bottom: 0.65rem; }
  .figures { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(8rem, 100%), 1fr)); gap: 0.5rem; }
  button {
    min-height: var(--tap-min);
    padding: 0;
    border: none;
    font: inherit;
    font-weight: 600;
    background: none;
    color: var(--text);
    cursor: pointer;
    text-decoration: underline;
    text-underline-offset: 0.2em;
  }
  button:focus-visible { outline: var(--field-focus); }
  .sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
</style>
