<script lang="ts">
  import type { Snippet } from 'svelte';
  import type { Message, Step } from './talk.svelte';
  import WorkSign from './WorkSign.svelte';

  /** `word` stands beside the sign until the first step is there, `meta` once a reply without steps has ended. */
  let { steps, live, word, writing, canStop, now, meta }: {
    steps: Message['steps']; live: boolean; word: string; writing: boolean; canStop: boolean; now: number; meta?: Snippet;
  } = $props();

  let expanded = $state(false);
  let earlier = $state(false);
  const received = $derived.by(() => {
    void steps;
    return performance.now();
  });
  const elapsed = $derived(live ? Math.max(0, now - received) / 1000 : 0);
  const items = $derived(steps?.items ?? []);
  const total = $derived(steps?.seconds ?? 0);
  const hidden = $derived(Math.max(0, items.length - (items.at(-1)?.state === 'running' ? 4 : 3)));
  const failures = $derived(items.filter((item) => item.state === 'failed').length);
  // Subtract what the reader sees, so fractional seconds never leave a gap in the total.
  const rest = $derived(Math.max(0,
    Math.floor(total) - items.reduce((sum, item) => sum + Math.floor(item.seconds), 0),
  ));
  const longest = $derived(Math.max(rest, ...items.map((item) => item.seconds)));
  const summary = $derived(
    `${items.length} ${items.length === 1 ? 'step' : 'steps'}, ${duration(total)}.` +
      (failures ? ` ${failures} did not work.` : ''),
  );

  function duration(seconds: number): string {
    const whole = Math.floor(seconds);
    if (!whole) return 'under 1 sec';
    const minutes = Math.floor(whole / 60);
    const secs = whole % 60;
    return minutes ? `${minutes} min${secs ? ' ' + secs + ' sec' : ''}` : `${secs} sec`;
  }

  function words(step: Step): string {
    if (step.state === 'failed') return step.label + '. It did not work.';
    if (step.state === 'stopped') return step.label + '. Stopped.';
    return step.label;
  }
</script>

{#snippet bar(seconds: number)}
  <span class="track" aria-hidden="true"><span style:width={longest ? 100 * seconds / longest + '%' : '0'}></span></span>
{/snippet}

<section aria-label={items.length ? 'Reply steps' : undefined} class:live>
  <!-- One sign for the whole reply, so that the moving one can become the still one. -->
  <div class="head">
    <WorkSign kind={items.findLast((item) => item.state === 'running')?.kind} {writing} still={!live} />
    {#if live}
      <strong>{items.length ? 'Nous is working' : word}</strong>
      {#if items.length}<span class="time">{duration(total + elapsed)}</span>{/if}
    {:else if items.length}
      <span class="summary">{summary}</span>
      <button aria-expanded={expanded} onclick={() => expanded = !expanded}>{expanded ? 'Hide steps' : 'Show steps'}</button>
    {:else}
      {@render meta?.()}
    {/if}
  </div>
  {#if live && hidden}
    <button aria-expanded={earlier} onclick={() => earlier = !earlier}>
      {earlier ? 'Hide' : 'Show'} {hidden} earlier {hidden === 1 ? 'step' : 'steps'}
    </button>
  {/if}
  {#if live || (expanded && items.length)}
    <ol>
      {#each items.slice(live && !earlier ? hidden : 0) as step}
        {@const active = step.state === 'running'}
        {@const seconds = step.seconds + (active ? elapsed : 0)}
        <li class:active class:failed={step.state === 'failed'}>
          {#if live}<span class="mark" aria-hidden="true"></span>{/if}
          <span>{words(step)}</span>
          {#if !live}{@render bar(seconds)}{/if}
          <span class="time">{duration(seconds)}</span>
          {#if active && step.detail}<span class="detail">{step.detail}</span>{/if}
          {#if active && seconds >= 60}
            <span class="slow">This step is taking long.{canStop ? ' You can wait or press Stop.' : ''}</span>
          {/if}
        </li>
      {/each}
      {#if !live}
        <li><span>Thinking and writing</span>{@render bar(rest)}<span class="time">{duration(rest)}</span></li>
      {/if}
    </ol>
  {/if}
</section>

<style>
  section {
    width: min(100%, 38rem);
    container-type: inline-size;
    color: var(--muted);
    font-size: 0.875rem;
    overflow-wrap: anywhere;
    font-variant-numeric: tabular-nums;
    line-height: 1.45;
  }
  .head {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0 0.7rem;
    min-height: 44px; /* while Nous works and after: the sign keeps its centre line */
  }
  .head strong, .summary { flex: 1 1 8em; }
  strong, .active { color: var(--text); font-weight: 600; }
  button {
    background: none;
    border: none;
    font: inherit;
    font-weight: 600;
    color: var(--text);
    min-height: var(--tap-min);
    padding: 0;
    text-decoration: underline;
    text-underline-offset: 0.2em;
    cursor: pointer;
  }
  /* In line with the words of the steps: the list's indent, a step's dot and its gap. */
  .live button { display: block; margin-left: calc(40px + 0.7rem + 1rem + 0.55rem); text-align: left; }
  button:focus-visible { outline: var(--field-focus); }
  ol { list-style: none; padding: 0; margin: 0; }
  .live ol { padding-left: calc(40px + 0.7rem); margin-top: 0.6rem; }
  li {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(1rem, 32%) min(25%, 6.5rem);
    gap: 0.2rem 0.55rem;
    padding: 0.24rem 0;
    align-items: baseline;
  }
  .live li { grid-template-columns: 1rem minmax(0, 1fr) fit-content(40%); }
  /* On a phone the label gets the room before the bar does. */
  @container (max-width: 28rem) {
    li { grid-template-columns: minmax(0, 1fr) minmax(1rem, 12%) min(25%, 6.5rem); }
  }
  /* At large text sizes move the duration below the label before words start breaking. */
  @container (max-width: 17rem) {
    li { grid-template-columns: minmax(0, 1fr) auto; }
    .live li { grid-template-columns: 1rem minmax(0, 1fr); }
    .live ol { padding-left: 0; }
    .live button { margin-left: 1.55rem; }
    .live li .time { grid-column: 2; }
    li > span:first-child:not(.mark) { grid-column: 1 / -1; }
  }
  .time { text-align: right; font-family: var(--font-numeric); font-stretch: var(--figure-stretch); }
  .failed { color: var(--crit); }
  .mark {
    grid-row: 1;
    justify-self: center;
    width: 0.42rem;
    height: 0.42rem;
    background: currentColor;
    border-radius: 50%;
    align-self: start;
    margin-top: 0.5em;
  }
  .detail, .slow { grid-column: 2 / -1; font-weight: 400; }
  .detail { color: var(--muted); }
  .track, .track span { height: 0.35rem; border-radius: var(--radius-sm); }
  .track { align-self: center; background: var(--border); }
  .track span { display: block; background: var(--accent); }
  .failed .track span { background: var(--crit); }
  li:last-child .track span { background: var(--muted); }
</style>
