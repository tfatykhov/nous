<script lang="ts">
  let { label, value, delta = '', intent = 'neutral', grow }: {
    label: string; value: string; delta?: string; intent?: string; grow?: number | null;
  } = $props();

  // With no delta, the value's colour would be the only sign of the intent (and warn and bad text merge under
  // red-green colour blindness): say it in a word, in every theme.
  const INTENT_WORDS: Record<string, string> = { good: 'good', warn: 'warning', bad: 'bad' };
  const line = $derived(delta || (INTENT_WORDS[intent] ?? ''));
</script>

<div class="tile {intent}" style:flex-grow={grow}>
  <span class="label">{label}</span>
  <span class="value">{value}</span>
  {#if line}
    <span class="delta">{line}</span>
  {/if}
</div>

<style>
  .tile {
    display: flex;
    flex-direction: column;
    gap: 0.15rem;
    padding: 0.7rem min(0.85rem, 3vw);
    min-width: 0;
    overflow-wrap: anywhere;
    background: var(--nested-bg);
    border: var(--card-border);
    border-left: var(--tile-rule-width) solid var(--border);
    border-radius: var(--radius-md);
  }
  .label {
    color: var(--muted);
    font-size: 0.78rem;
    text-transform: var(--label-transform);
    letter-spacing: var(--label-tracking);
  }
  .value {
    font-size: 1.4rem;
    font-weight: 600;
    line-height: 1.15;
    overflow-wrap: anywhere;
    font-stretch: var(--figure-stretch);
  }
  .delta {
    color: var(--muted);
    font-size: 0.82rem;
  }
  .tile.good {
    border-left-color: var(--ok);
  }
  .tile.good .value {
    color: var(--ok);
  }
  .tile.bad {
    border-left-color: var(--crit);
  }
  .tile.bad .value {
    color: var(--crit);
  }
  .tile.warn {
    border-left-color: var(--warn);
  }
  .tile.warn .value {
    color: var(--warn);
  }
</style>
