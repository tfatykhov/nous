<script lang="ts">
  import { chat, type Message, type Step } from './talk.svelte';
  import type { Snippet } from 'svelte';
  import { pictures, pictureUrl, shows, type Picture } from './BrowserView.svelte';
  import WorkSign from './WorkSign.svelte';

  /** `word` stands beside the sign until the first step is there, `meta` once a reply without steps has ended. `view` is
   * what Nous sees now: it stands under the last step with pictures, unless `beside` says that it stands beside the chat. */
  let { steps, live, word, writing, canStop, now, meta, copy, view, beside = false, onpictures }: {
    steps: Message['steps']; live: boolean; word: string; writing: boolean; canStop: boolean; now: number; meta?: Snippet; copy?: Snippet;
    view?: Snippet; beside?: boolean; onpictures?: (kept: Picture[], opener: HTMLElement) => void;
  } = $props();

  let expanded = $state(false);
  let earlier = $state(false);
  const GONE = 'These pictures were kept for 7 days.';
  const FAILED = 'The pictures could not be loaded.';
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

  const viewed = $derived(live && view ? items.findLast(shows) : undefined);
  /** Why the pictures of a step cannot be shown, by their first address. */
  let missing = $state<Record<string, string>>({});

  /** Joined runs can go one by one: what is left of them is shown. */
  async function show(step: Step, opener: HTMLElement) {
    const all = pictures([step]);
    const first = all.filter((picture) => picture.n === 1);
    const key = pictureUrl(all[0]);
    try {
      const found = await Promise.all(first.map((picture) => chat.viewStatus(picture)));
      const kept = all.filter((picture) => found[first.findIndex((p) => p.run === picture.run)] === 200);
      missing[key] = kept.length ? '' : found.some((status) => status >= 500) ? FAILED : GONE;
      if (kept.length) onpictures?.(kept, opener);
    } catch {
      missing[key] = FAILED;
    }
  }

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
      <span class="summary">
        {items.length} {items.length === 1 ? 'step' : 'steps'}, <span>{duration(total)}.</span>{#if failures}{' '}<span>{failures} did not work.</span>{/if}
      </span>
      {@render copy?.()}
      <button aria-expanded={expanded} onclick={() => expanded = !expanded}>{expanded ? 'Hide steps' : 'Show steps'}</button>
    {:else}
      {@render meta?.()}
      {@render copy?.()}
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
          {#if step === viewed}
            {#if !beside}
              <div class="now">{@render view?.()}<span>What Nous sees now</span></div>
            {/if}
          {:else if pictures([step]).length && !active}
            {@const count = pictures([step]).length}
            {@const why = missing[pictureUrl(pictures([step])[0])]}
            <div class="kept">
              {#if why !== GONE}
                <button aria-haspopup="dialog" onclick={(e) => show(step, e.currentTarget)}>Show {count} {count === 1 ? 'picture' : 'pictures'}</button>
              {/if}
              {#if why}<span role="status">{why}</span>{/if}
            </div>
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
  .head strong { flex: 1 1 8em; }
  .summary { flex: 1 1 6em; }
  .summary span { display: inline-block; max-width: 100%; }
  strong, .active { color: var(--text); font-weight: 600; }
  .head button, .live > button, .kept button {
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
  .live > button { display: block; margin-left: calc(40px + 0.7rem + 1rem + 0.55rem); text-align: left; }
  .head button:focus-visible, .live > button:focus-visible, .kept button:focus-visible { outline: var(--field-focus); }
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
    .live > button { margin-left: 1.55rem; }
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
  .now, .kept { grid-column: 1 / -1; font-weight: 400; color: var(--muted); }
  .live .now, .live .kept { grid-column: 2 / -1; }
  .now { display: grid; gap: 0.3rem; width: min(100%, 280px); padding-top: 0.35rem; }
  .kept { display: flex; flex-wrap: wrap; align-items: center; gap: 0 0.75rem; }
  .detail { color: var(--muted); }
  .track, .track span { height: 0.35rem; border-radius: var(--radius-sm); }
  .track { align-self: center; background: var(--border); }
  .track span { display: block; background: var(--accent); }
  .failed .track span { background: var(--crit); }
  li:last-child .track span { background: var(--muted); }
</style>
