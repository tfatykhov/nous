<script lang="ts">
  // One picture on a dark ground over the whole page. It opens with show().
  import type { Snippet } from 'svelte';

  let { src, alt, name, onclose, children }: {
    src: string; alt: string; name: string; onclose: () => void; children: Snippet;
  } = $props();

  let dialog = $state<HTMLDialogElement>();
  let open = $state(false);

  export function show() {
    open = true;
    dialog?.showModal();
  }
</script>

<dialog bind:this={dialog} aria-label={name} onclose={() => { open = false; onclose(); }}
  onclick={(event) => { if (event.target === dialog) dialog?.close(); }}>
  {#if open}<img {src} {alt} />{/if}
  <div class="controls">
    <span>{name}</span>
    {@render children()}
    <button class="action" onclick={() => dialog?.close()}>Close</button>
  </div>
</dialog>

<style>
  dialog {
    padding: 1rem;
    margin: auto;
    border: 0;
    width: 100%;
    max-width: 100%;
    height: 100%;
    max-height: 100%;
    box-sizing: border-box;
    background: light-dark(var(--accent), var(--video-bg));
    color: light-dark(var(--on-accent), var(--text));
  }
  dialog[open] { display: grid; grid-template: minmax(0, 1fr) auto / minmax(0, 1fr); gap: 1rem; }
  dialog::backdrop { background: var(--scrim); }
  img { place-self: center; max-width: 100%; max-height: 100%; }
  .controls { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 0.75rem; align-items: center; }
  .controls span { flex: 1; min-width: 0; max-height: 25dvh; overflow: auto; overflow-wrap: anywhere; font-size: 0.875rem; }
  /* Also the Save of a file, inside the dialog and in the reply. */
  :global(.chat .action) {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    box-sizing: border-box;
    min-height: 44px;
    min-width: 44px;
    padding: 0 1rem;
    color: var(--text);
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 999px;
    font: inherit;
    font-size: 0.875rem;
    font-weight: 600;
    text-decoration: none;
    cursor: pointer;
  }
  :global(.chat .action:hover) { background: var(--nested-bg); }
  :global(.chat .action:focus-visible) { outline: 2px solid var(--text); outline-offset: 2px; }
  :global(.chat .action[aria-disabled='true']) { opacity: 0.5; cursor: not-allowed; }
  :global(.chat dialog .action:focus-visible) { outline-color: light-dark(var(--on-accent), var(--text)); }
</style>
