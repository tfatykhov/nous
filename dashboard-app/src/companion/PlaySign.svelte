<script lang="ts">
  import IconView from './catalog/IconView.svelte';

  let { label }: { label?: string } = $props();
</script>

<span class="sign" aria-hidden="true">
  <IconView surfaceId="" comp={{ id: 'play', component: 'Icon', name: { svgPath: 'M5 0 23 12 5 24Z' } }} />
</span>
{#if label}<span class="time" aria-hidden="true">{label}</span>{/if}

<style>
  .sign { display: grid; place-items: center; width: 48px; height: 48px; color: var(--surface); background: var(--text); border-radius: 50%; }
  :global(button:hover) .sign { background: var(--muted); }
  .time {
    position: absolute;
    right: 0.5rem;
    bottom: 0.5rem;
    color: var(--surface); background: var(--text);
    border-radius: var(--radius-sm);
    padding: 0.125rem 0.375rem;
    font-size: 0.875rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
  }
</style>
