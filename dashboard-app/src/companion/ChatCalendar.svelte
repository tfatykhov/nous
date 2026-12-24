<script lang="ts">
  import { onMount } from 'svelte';
  import { chat } from './talk.svelte';
  import { dayKey, dayName, rangeName, type Range } from './dates';

  let { tz, current, apply }: { tz: string; current?: Range; apply: (value: Range) => void } = $props();
  let month = $state(new Date());
  let chosen = $state<Range>();
  let pickingEnd = $state(false);
  let counts = $state<Record<string, number>>({});
  let loading = $state(true);
  let failed = $state(false);
  let retry = $state(0);
  const year = $derived(month.getFullYear());
  const index = $derived(month.getMonth());
  const days = $derived(Array.from({ length: new Date(year, index + 1, 0).getDate() },
    (_, i) => new Date(year, index, i + 1, 12)));

  // Initialise once on opening, including a range that crosses a month.
  onMount(() => {
    if (current) {
      chosen = current;
      month = new Date(current.from + 'T12:00:00');
    }
  });

  $effect(() => {
    const ctl = new AbortController();
    void retry;
    loading = true;
    failed = false;
    counts = {};
    chat.days(tz, dayKey(month).slice(0, 7), ctl.signal).then(
      page => { if (!ctl.signal.aborted) counts = page.days; },
      () => { if (!ctl.signal.aborted) failed = true; },
    ).finally(() => { if (!ctl.signal.aborted) loading = false; });
    return () => ctl.abort();
  });

  function select(key: string) {
    if (chosen && pickingEnd) {
      const [from, to] = [chosen.from, key].sort();
      chosen = { from, to };
      pickingEnd = false;
    } else {
      chosen = { from: key, to: key };
      pickingEnd = true;
    }
  }

  function move(event: KeyboardEvent, n: number) {
    const step = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: 7, ArrowUp: -7 }[event.key];
    if (!step) return;
    event.preventDefault();
    const grid = (event.currentTarget as HTMLElement).parentElement!;
    const buttons = grid.querySelectorAll('button');
    for (let i = n + step; i >= 0 && i < days.length; i += Math.sign(step)) {
      if (!buttons[i].disabled) {
        buttons[i].focus();
        break;
      }
    }
  }
</script>

<section aria-label="Choose dates">
  <div class="months">
    <button onclick={() => month = new Date(year, index - 1, 1)} aria-label="Previous month">Previous</button>
    <strong aria-live="polite">{month.toLocaleDateString('en-US', { month: 'long', year: 'numeric' })}</strong>
    <button onclick={() => month = new Date(year, index + 1, 1)} aria-label="Next month">Next</button>
  </div>
  {#if failed}
    <p>Could not load the calendar. <button onclick={() => retry++}>Try again</button></p>
  {:else}
    <div class="days" aria-busy={loading}>
      {#each ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'] as name}<span aria-hidden="true">{name}</span>{/each}
      {#each days as day, i}
        {@const key = dayKey(day)}
        {@const count = counts[key] ?? 0}
        {@const selected = !!chosen && chosen.from <= key && key <= chosen.to}
        <button style:grid-column={i === 0 ? day.getDay() + 1 : undefined} disabled={!count}
          class:selected aria-pressed={selected && !!count}
          aria-label={dayName(day) + ', ' + count + (count === 1 ? ' conversation' : ' conversations')}
          onkeydown={e => move(e, i)} onclick={() => select(key)}>{i + 1}</button>
      {/each}
    </div>
    <p aria-live="polite">{chosen ? rangeName(chosen) : 'Choose a day or the first and last days.'}</p>
    {#if chosen}
      <button class="apply" onclick={() => chosen && apply(chosen)}>Show conversations</button>
    {/if}
  {/if}
</section>

<style>
  section { border-block: 1px solid var(--border); margin-block: 0.5rem; padding-bottom: 0.75rem; }
  .months { display: flex; align-items: center; justify-content: space-between; gap: 0.25rem; flex-wrap: wrap; }
  strong { font-size: 0.9375rem; }
  .days { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); text-align: center; }
  span, p { color: var(--muted); font-size: 0.875rem; }
  span { padding: 0.375rem 0; }
  p { line-height: 1.5; margin: 0.625rem 0 0; }
  button {
    min-height: 44px; min-width: 0; padding: 0;
    color: var(--text); font: inherit; font-size: 0.875rem; font-weight: 600;
    background: none; border: none; cursor: pointer; border-radius: var(--radius-sm);
  }
  .months button { min-width: 44px; color: var(--accent); }
  button:disabled { color: var(--muted); font-weight: 400; cursor: default; }
  .days button:enabled { text-decoration: underline; text-underline-offset: 0.3em; }
  button:hover:enabled { background: var(--surface-hover); }
  .days button.selected:disabled { background: var(--surface); }
  .days button.selected:enabled { color: var(--on-accent); background: var(--accent); }
  button:focus-visible { outline: 2px solid var(--text); outline-offset: -2px; }
  button.selected:focus-visible { outline-color: var(--on-accent); }
  @media (max-width: 347px) {
    .days { margin-inline: -0.875rem; }
  }
  .apply { border: 1px solid var(--muted); padding: 0 0.75rem; margin-top: 0.5rem; border-radius: var(--ctl-radius); }
</style>
