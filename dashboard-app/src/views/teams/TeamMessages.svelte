<script lang="ts">
  import { tick, untrack } from 'svelte';
  import FilterBar from '../../lib/ui/FilterBar.svelte';
  import {
    ASKS_NOTE, FILTERS, NO_KIND_TEXT, NO_MESSAGES_TEXT, lineText, lineTime, shownMessages, type TeamMessage,
  } from '../../lib/teams';

  // What was said, the newest first. A line is cut to a few rows until it is chosen; choosing it marks it in the
  // picture too. The lines after the one being replayed are faded.
  let {
    messages,
    started,
    step = $bindable(null),
    selected = $bindable(null),
  }: {
    messages: TeamMessage[];
    started: string;
    step?: number | null;
    selected?: number | null;
  } = $props();

  let filter = $state('all');
  let shown = $derived(shownMessages(messages, filter));
  let later = $derived(new Set(step === null ? [] : messages.slice(step).map((m) => m.id)));
  let list = $state<HTMLElement | null>(null);

  function choose(m: TeamMessage) {
    if (selected === m.id) {
      selected = null;
      return;
    }
    selected = m.id;
    const at = messages.findIndex((line) => line.id === m.id);
    if (step !== null && step <= at) step = at + 1 >= messages.length ? null : at + 1;
  }

  // A line chosen in the picture comes into view in the list, which alone scrolls.
  $effect(() => {
    const id = selected;
    if (id === null) return;
    untrack(() => void tick().then(() => {
      const line = list?.querySelector<HTMLElement>(`[data-line="${id}"]`);
      if (!list || !line) return;
      const top = line.offsetTop - list.offsetTop;
      if (top < list.scrollTop || top + line.offsetHeight > list.scrollTop + list.clientHeight) list.scrollTop = top;
    }));
  });
</script>

<section class="card" aria-labelledby="team-log">
  <div class="head">
    <h3 id="team-log">Messages</h3>
    <div class="filters"><FilterBar options={FILTERS} bind:value={filter} required label="Which messages to show" /></div>
  </div>
  {#if filter === 'ask'}<p class="note">{ASKS_NOTE}</p>{/if}
  {#if shown.length === 0}
    <p class="empty">{filter === 'all' ? NO_MESSAGES_TEXT : NO_KIND_TEXT[filter]}</p>
  {:else}
    <ul bind:this={list}>
      {#each [...shown].reverse() as m (m.id)}
        <li data-line={m.id}>
          <button type="button" class="line" class:on={m.id === selected} class:later={later.has(m.id)} aria-pressed={m.id === selected} onclick={() => choose(m)}>
            <time datetime={m.at}>{lineTime(m.at, started)}</time>
            <span class="what">
              <span class="who"><b>{m.sender}</b> to <b>{m.recipient}</b></span>
              <span class="text" class:cut={m.id !== selected} class:gone={m.cleared}>{lineText(m)}</span>
              {#if m.files.length}<span class="files">{m.files.join(', ')}</span>{/if}
            </span>
          </button>
        </li>
      {/each}
    </ul>
  {/if}
</section>

<style>
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; margin-bottom: 1rem; min-width: 0; }
  .head { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem 0.75rem; flex-wrap: wrap; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0; }
  .filters { display: flex; background: var(--wash); border-radius: var(--ctl-radius); }
  .note { font-size: 0.75rem; color: var(--muted); margin: 0.625rem 0 0; max-width: 72ch; }
  .empty { color: var(--muted); font-size: 0.875rem; margin: 0.75rem 0 0; }
  ul { list-style: none; margin: 0.625rem 0 0; padding: 0; max-height: 32rem; overflow-y: auto; }
  li { border-top: 1px solid var(--border); }
  li:first-child { border-top: 0; }
  .line { display: grid; grid-template-columns: minmax(3.25rem, auto) minmax(0, 1fr); gap: 0.625rem; width: 100%; text-align: left;
    background: none; border: 0; border-radius: var(--radius-sm); padding: 0.625rem 0.5rem; font: inherit; color: var(--text); cursor: pointer;
    transition: background var(--transition); }
  .line:hover { background: var(--wash); }
  .line.on { background: var(--accent-glow); }
  .line.later { opacity: 0.45; }
  .line:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: -2px; }
  time { font-size: 0.8125rem; color: var(--muted); }
  .what { min-width: 0; }
  .who { display: block; font-size: 0.8125rem; color: var(--muted); }
  .who b { font-weight: 600; color: var(--text); }
  .text { display: block; margin-top: 0.125rem; font-size: 0.875rem; max-width: 72ch; white-space: pre-line; overflow-wrap: anywhere; }
  .cut { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 4; line-clamp: 4; overflow: hidden; }
  .gone { color: var(--muted); }
  .files { display: block; margin-top: 0.25rem; font-family: var(--font-mono); font-size: 0.78125rem; color: var(--muted); overflow-wrap: anywhere; }
  @media (max-width: 768px) {
    .line { min-height: 2.75rem; }
    .head { align-items: flex-start; }
    .filters { border-radius: var(--card-radius-sm); }
  }
</style>
