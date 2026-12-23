<script module lang="ts">
  import type { Step } from './talk.svelte';

  /** Picture `n` of one run of Nous's browser. */
  export interface Picture {
    run: string;
    n: number;
  }

  /** The pictures of these steps in the order they were taken. */
  export const pictures = (steps: Step[]): Picture[] =>
    steps.flatMap((step) => step.views ?? []).flatMap(({ run, count }) => Array.from({ length: count }, (_, i) => ({ run, n: i + 1 })));

  export const pictureUrl = (picture: Picture) => `/conversation/views/${encodeURIComponent(picture.run)}/${picture.n}`;
</script>

<script lang="ts">
  // The page Nous's browser shows now. It has its place before the first picture is there, and a picture stays until the
  // next one has loaded.
  let { seen, onopen }: { seen: Picture[]; onopen: (e: MouseEvent) => void } = $props();

  const newest = $derived(seen.length ? pictureUrl(seen[seen.length - 1]) : '');
  /** The picture on show, last, and the one it is drawn over. */
  let shown = $state<{ url: string; number: number }[]>([]);
  let asked = $state('');
  let tried = '';

  // One at a time: on a slow line the pictures in between are left out.
  $effect(() => {
    if (!newest || asked || newest === tried) return;
    const next = { url: newest, number: seen.length };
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
  <button class="view" aria-haspopup="dialog" onclick={onopen}>
    {#each shown as picture, i (picture.url)}
      <img src={picture.url} alt={i === shown.length - 1 ? `Nous's browser, picture ${picture.number}` : ''} />
    {/each}
  </button>
{:else}
  <p class="view">The page will appear here.</p>
{/if}

<style>
  .view {
    position: relative;
    display: grid;
    place-items: center;
    box-sizing: border-box;
    width: 100%;
    aspect-ratio: 16 / 10;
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
  @media (prefers-reduced-motion: no-preference) {
    img { animation: appear 0.2s ease-out; }
  }
  @keyframes appear { from { opacity: 0; } }
</style>
