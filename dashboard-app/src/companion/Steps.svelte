<script lang="ts">
  import { chat, type Message, type Step } from './talk.svelte';
  import type { Snippet } from 'svelte';
  import { pictures, pictureUrl, type Picture } from './BrowserView.svelte';
  import WorkSign from './WorkSign.svelte';

  // The line in the reply and the list in Details share the same clock.
  let { steps, live, word = '', writing = false, elapsed = 0, meta, copy, view, expanded = false,
    ondetails, onfailed, list = false, onpictures }: {
    steps: Message['steps']; live: boolean; word?: string; writing?: boolean; elapsed?: number;
    meta?: Snippet; copy?: Snippet; view?: Snippet; expanded?: boolean;
    ondetails?: () => void; onfailed?: () => void; list?: boolean;
    onpictures?: (kept: Picture[], opener: HTMLElement) => void;
  } = $props();

  const GONE = 'These pictures were kept for 7 days.';
  const FAILED = 'The pictures could not be loaded.';
  const items = $derived(steps?.items ?? []);
  const total = $derived(steps?.seconds ?? 0);
  const running = $derived(items.findLast((item) => item.state === 'running'));
  const slow = $derived(running && running.seconds + elapsed >= 60);
  const failures = $derived(items.filter((item) => item.state === 'failed'));
  // Named by its label: the reason of a step says why Nous took it, not why it failed.
  const failedLabel = $derived(failures[0]?.label?.trim());
  const failed = $derived(failures.length > 1 ? `${failures.length} steps did not work.`
    : `1 step did not work${failedLabel ? ': ' + failedLabel : ''}${/[.!?…]$/.test(failedLabel ?? '') ? '' : '.'}`);
  // Subtract what the reader sees, so fractional seconds never leave a gap in the total.
  const rest = $derived(Math.max(0,
    Math.floor(total) - items.reduce((sum, item) => sum + Math.floor(item.seconds), 0),
  ));
  const longest = $derived(Math.max(live ? 0 : rest, ...items.map((item) => item.seconds + (item === running ? elapsed : 0))));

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

{#if list}
  <ol aria-label="Steps">
    {#each items as step}
      {@const active = step.state === 'running'}
      {@const seconds = step.seconds + (active ? elapsed : 0)}
      {@const kept = pictures([step])}
      <li class:active class:failed={step.state === 'failed'}>
        {#each step.notes ?? [] as note}<p class="note" dir="auto">{note}</p>{/each}
        <span class="label">{words(step)}</span>
        {@render bar(seconds)}
        <span class="time">{duration(seconds)}</span>
        {#if active && step.detail}<span class="detail">{step.detail}</span>{/if}
        {#if kept.length && !active}
          {@const why = missing[pictureUrl(kept[0])]}
          <div class="kept">
            {#if why !== GONE}
              <button aria-haspopup="dialog" onclick={(e) => show(step, e.currentTarget)}>Show {kept.length} {kept.length === 1 ? 'picture' : 'pictures'}</button>
            {/if}
            {#if why}<span role="status">{why}</span>{/if}
          </div>
        {/if}
      </li>
    {/each}
    {#if !live}
      <li class="rest"><span class="label">Thinking and writing</span>{@render bar(rest)}<span class="time">{duration(rest)}</span></li>
    {/if}
  </ol>
{:else}
  <section aria-label={items.length ? 'Reply steps' : undefined}>
    <div class="head" class:live>
      <WorkSign kind={running?.kind} {writing} still={!live} />
      {#if live}
        <span class="progress">
          <strong>{running?.label ?? (items.length ? 'Nous is working' : word)}</strong>
          {#if steps || elapsed}<span class="time">{duration(total + elapsed)}</span>{/if}
        </span>
        {#if slow}<span class="slow">This step is taking long.</span>{/if}
      {:else if items.length}
        <span class="summary">
          {items.length} {items.length === 1 ? 'step' : 'steps'}, <span>{duration(total)}.</span>
        </span>
        {@render copy?.()}
      {:else}
        {@render meta?.()}
        {@render copy?.()}
      {/if}
      {#if items.length}
        <button aria-expanded={expanded} aria-controls={expanded ? 'reply-details' : undefined}
          onclick={ondetails}>Details</button>
      {/if}
      {#if !live && failures.length}
        <button class="failed" onclick={onfailed}>{failed}</button>
      {/if}
    </div>
    {#if live && view}
      <div class="now">{@render view()}<span>What Nous sees now</span></div>
    {/if}
  </section>
{/if}

<style>
  section, ol {
    container-type: inline-size;
    color: var(--muted);
    font-size: 0.875rem;
    overflow-wrap: anywhere;
    font-variant-numeric: tabular-nums;
    line-height: 1.45;
  }
  section { width: min(100%, 38rem); }
  .head {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0 0.7rem;
    min-height: 44px;
  }
  .live { display: grid; grid-template-columns: 40px minmax(0, 1fr) auto auto auto; }
  .progress { display: contents; }
  .slow { grid-column: 3; grid-row: 1; }
  .live strong { white-space: nowrap; text-overflow: ellipsis; overflow: hidden; }
  .live .time { white-space: nowrap; grid-column: 4; }
  .live button { grid-column: 5; }
  @container (max-width: 33rem) {
    .live { grid-template-columns: 40px minmax(0, 1fr) auto; gap: 0 0.5rem; }
    .progress { display: flex; flex-direction: column; min-width: 0; }
    .live .time { text-align: left; }
    .live button { grid-column: 3; grid-row: 1; }
    .slow { grid-column: 2 / -1; grid-row: 2; }
  }
  .summary { flex: 1 1 6em; }
  .summary span { display: inline-block; max-width: 100%; }
  strong, .active { color: var(--text); font-weight: 600; }
  button {
    background: none;
    border: none;
    font: inherit;
    font-weight: 600;
    color: var(--text);
    min-height: 44px;
    min-width: 44px;
    padding: 0;
    text-decoration: underline;
    text-underline-offset: 0.2em;
    cursor: pointer;
  }
  button:focus-visible { outline: var(--field-focus); }
  button:hover { text-decoration-thickness: 2px; }
  ol { list-style: none; padding: 0; margin: 0; }
  li {
    display: grid;
    grid-template-columns: minmax(0, 1fr) 18% minmax(5rem, 25%);
    gap: 0.25rem 0.6rem;
    padding: 0.75rem 0;
    align-items: baseline;
  }
  li + li { border-top: 1px solid var(--border); }
  @container (max-width: 18rem) {
    li { grid-template-columns: minmax(0, 1fr) auto; }
    .label { grid-column: 1 / -1; }
  }
  .time { text-align: right; font-family: var(--font-numeric); font-stretch: var(--figure-stretch); }
  .failed { color: var(--crit); }
  /* A line of its own, level with the summary beside the still sign: a long label leaves Copy and Details in place. */
  .head .failed { flex: 0 1 100%; padding-left: calc(24px + 0.7rem); font-weight: 400; text-align: left; }
  .note { margin: 0; color: var(--text); font-weight: 400; }
  .note, .detail, .kept { grid-column: 1 / -1; }
  .detail, .kept { font-weight: 400; color: var(--muted); }
  .now :global(.view) { border-color: var(--muted); }
  .now { display: grid; gap: 0.3rem; width: min(100%, 280px); padding-top: 0.35rem; }
  .kept { display: flex; flex-wrap: wrap; align-items: center; gap: 0 0.75rem; }
  .track, .track span { height: 0.35rem; border-radius: var(--radius-sm); }
  .track { align-self: center; background: var(--border); }
  .track span { display: block; background: var(--accent); }
  .failed .track span { background: var(--crit); }
  .rest .track span { background: var(--muted); }
</style>
