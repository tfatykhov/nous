<script module lang="ts">
  import type { Step } from './talk.svelte';

  /** Picture `n` of one run of Nous's browser, or of a computer it uses. */
  export interface Picture {
    run: string;
    n: number;
    source?: 'computer';
  }

  /** What the pictures of a step show; undefined for a step without any. */
  export const shows = (step?: Step) =>
    step?.kind === 'browser' ? "Nous's browser" : step?.views?.some((view) => view.source) ? "Nous's computer" : undefined;

  export const pictureName = (picture?: Picture) => (picture?.source ? "Nous's computer" : "Nous's browser");

  /** The pictures of these steps in the order they were taken. */
  export const pictures = (steps: Step[]): Picture[] =>
    steps.flatMap((step) => step.views ?? []).flatMap(({ run, count, source }) => Array.from({ length: count }, (_, i) => ({ run, n: i + 1, source })));

  export const pictureUrl = (picture: Picture) => `/conversation/views/${encodeURIComponent(picture.run)}/${picture.n}`;
</script>

<script lang="ts">
  // The page or the screen that Nous sees now. It has its place before the first picture is there, and a picture stays until the
  // next one has loaded.
  // `shape` is the aspect ratio of a computer's screen; without it, it is the browser.
  let { seen, shape, onopen }: { seen: Picture[]; shape?: string; onopen: (e: MouseEvent) => void } = $props();

  const newest = $derived(seen.length ? pictureUrl(seen[seen.length - 1]) : '');
  /** The picture on show, last, and the one it is drawn over. */
  let shown = $state<{ url: string; alt: string }[]>([]);
  let asked = $state('');
  let tried = '';

  // One at a time: on a slow line the pictures in between are left out.
  $effect(() => {
    if (!newest || asked || newest === tried) return;
    const next = { url: newest, alt: `${pictureName(seen[seen.length - 1])}, picture ${seen.length}` };
    asked = tried = newest;
    const image = new Image();
    image.onload = () => {
      shown = [...shown.slice(-1), next];
      asked = '';
    };
    image.onerror = () => (asked = '');
    image.src = next.url;
  });
</script>

{#if shown.length}
  <button class="view" class:screen={shape} style:aspect-ratio={shape} aria-haspopup="dialog" onclick={onopen}>
    {#each shown as picture, i (picture.url)}
      <img src={picture.url} alt={i === shown.length - 1 ? picture.alt : ''} />
    {/each}
  </button>
{:else}
  <p class="view" style:aspect-ratio={shape}>{shape ? 'The screen' : 'The page'} will appear here.</p>
{/if}

<style>
  .view {
    position: relative;
    display: grid;
    place-items: center;
    box-sizing: border-box;
    width: 100%;
    aspect-ratio: 16 / 10;
    max-height: 70vh;
    margin: 0;
    padding: 0;
    overflow: hidden;
    font: inherit;
    font-size: 0.8125rem;
    font-weight: 400;
    color: var(--muted);
    background: var(--nested-bg);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
  }
  button.view { cursor: zoom-in; }
  button.view:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; object-position: top; }
  /* A screen has things at every edge, and its shape can change. */
  .screen img { object-fit: contain; object-position: center; }
  @media (prefers-reduced-motion: no-preference) {
    img { animation: appear 0.2s ease-out; }
  }
  @keyframes appear { from { opacity: 0; } }
</style>
