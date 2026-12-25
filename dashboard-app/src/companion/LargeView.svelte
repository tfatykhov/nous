<script lang="ts">
  // One picture on a dark ground over the whole page. It opens with show(). A press on a picture that had to be made
  // smaller shows it in its own size, to be scrolled; the next one makes it fit again.
  import { tick, type Snippet } from 'svelte';

  let { src, alt, name, onclose, children }: {
    src: string; alt: string; name: string; onclose: () => void; children: Snippet;
  } = $props();

  let dialog = $state<HTMLDialogElement>();
  let open = $state(false);
  let full = $state(false);
  let ground = $state<HTMLElement>();
  let image = $state<HTMLImageElement>();
  let smaller = $state(false);

  export function show() {
    open = true;
    full = false;
    dialog?.showModal();
  }

  const measure = () =>
    (smaller = !!image && !!ground && (image.naturalWidth > ground.clientWidth || image.naturalHeight > ground.clientHeight));

  async function resize(event: MouseEvent) {
    if (!ground || !image) return;
    const box = image.getBoundingClientRect();
    const [x, y] = [(event.clientX - box.x) / box.width, (event.clientY - box.y) / box.height];
    full = !full;
    await tick();
    // What was pressed stays in sight.
    if (full) ground.scrollTo(x * image.offsetWidth - ground.clientWidth / 2, y * image.offsetHeight - ground.clientHeight / 2);
  }
</script>

<svelte:window onresize={measure} />

<dialog bind:this={dialog} aria-label={name} onclose={() => { open = false; onclose(); }}
  onclick={(event) => { if (event.target === dialog || event.target === ground) dialog?.close(); }}>
  <div class="ground" class:full bind:this={ground}>
    {#if open}
      <button class="picture" disabled={!smaller} title={full ? 'Fit to the page' : smaller ? 'Show in its own size' : undefined} onclick={resize}>
        <img {src} {alt} bind:this={image} onload={measure} />
      </button>
    {/if}
  </div>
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
  .ground, .picture { display: grid; grid-template: minmax(0, 1fr) / minmax(0, 1fr); }
  .ground { overflow: hidden; }
  /* A press beside the picture closes the view. */
  .picture { padding: 0; border: 0; background: none; color: inherit; pointer-events: none; }
  .picture:enabled { cursor: zoom-in; }
  .picture:focus-visible { outline: 2px solid light-dark(var(--on-accent), var(--text)); outline-offset: -2px; }
  img { pointer-events: auto; place-self: center; max-width: 100%; max-height: 100%; }
  .full { display: flex; overflow: auto; }
  .full .picture { display: block; flex: none; margin: auto; cursor: zoom-out; }
  .full img { display: block; max-width: none; max-height: none; }
  .controls { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 0.75rem; align-items: center; }
  .controls span { flex: 1; min-width: 0; max-height: 25dvh; overflow: auto; overflow-wrap: anywhere; font-size: 0.875rem; }
  /* Also the Save of a file, inside the dialog, in the reply and in an update. */
  :global(:is(.chat, .updates) .action) {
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
  :global(:is(.chat, .updates) .action:hover) { background: var(--nested-bg); }
  :global(:is(.chat, .updates) .action:focus-visible) { outline: 2px solid var(--text); outline-offset: 2px; }
  :global(:is(.chat, .updates) .action[aria-disabled='true']) { opacity: 0.5; cursor: not-allowed; }
  :global(:is(.chat, .updates) dialog .action:focus-visible) { outline-color: light-dark(var(--on-accent), var(--text)); }
</style>
