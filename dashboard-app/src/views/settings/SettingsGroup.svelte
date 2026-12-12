<script lang="ts">
  import type { Snippet } from 'svelte';

  // One group of settings on the Settings screen: a heading that is one button, with the title, a summary in words and
  // the word Show or Hide (as views/goals/Fold.svelte does). The panel stays in the page while hidden, so what it holds
  // keeps its state. Whether it is open belongs to the screen, which keeps it for the tab and never stores it. Ids:
  // `set-g.<id>` (the button), `set-gl.<id>` (its title) and `set-gb.<id>` (the panel).
  let {
    id,
    title,
    summary = '',
    open,
    ontoggle,
    children,
  }: {
    id: string;
    title: string;
    summary?: string;
    open: boolean;
    ontoggle: () => void;
    children: Snippet;
  } = $props();
</script>

<section class="group" aria-labelledby="set-gl.{id}">
  <h3>
    <button type="button" class="toggle" id="set-g.{id}" aria-expanded={open} aria-controls="set-gb.{id}" onclick={ontoggle}>
      <span class="title" id="set-gl.{id}">{title}</span>
      {#if summary}<span class="summary">{summary}</span>{/if}
      <span class="act">{open ? 'Hide' : 'Show'}</span>
    </button>
  </h3>
  <div class="panel" id="set-gb.{id}" hidden={!open}>
    {@render children()}
  </div>
</section>

<style>
  .group { border-top: 1px solid var(--border); padding: 0.75rem 0; min-width: 0; }
  .group:first-of-type { border-top: 0; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0; }
  /* The whole heading row is the button: the title, the summary beside it, and the word at the right. */
  .toggle { display: flex; align-items: baseline; flex-wrap: wrap; gap: 0.25rem 0.75rem; width: calc(100% + 1rem);
    padding: 0.25rem 0.5rem; margin: -0.25rem -0.5rem; border: 0; background: none; color: inherit; font: inherit;
    text-align: left; cursor: pointer; border-radius: var(--radius-sm); }
  .summary { font-size: 0.8125rem; font-weight: 400; color: var(--muted); }
  .act { margin-left: auto; font-size: 0.8125rem; font-weight: 500; color: var(--muted); transition: color var(--transition); }
  .toggle:hover .act { color: var(--text); }
  .toggle:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  @media (max-width: 768px) {
    .toggle { min-height: 2.75rem; align-items: center; }
    .title { flex: 1 1 100%; }
  }
</style>
