<script lang="ts">
  // A quote keeps its formatting until the clipboard fallback needs the plain words.
  // `open`: it is still being written, so nobody copies half a draft.
  import type { Snippet } from 'svelte';
  import CopyButton from './CopyButton.svelte';
  import { ALIGNED } from './markdown';

  let { value, lang = '', text = false, open = false, children }: {
    value: string; lang?: string; text?: boolean; open?: boolean; children?: Snippet;
  } = $props();

  let body: HTMLElement | null = $state(null);
  let note = $state('');
</script>

<div class={children ? 'quoted' : 'block'} class:text class:aligned={!children && ALIGNED.test(value)}>
  <div class="head">
    <span class="lang">{note || (text ? '' : lang)}</span>
    <CopyButton {value} {open} {body} bind:note />
  </div>
  {#if children && !note}
    {@render children()}
  {:else}
    <!-- prettier-ignore -->
    <pre bind:this={body} dir={text ? 'auto' : undefined}>{#if text}{value}{:else}<code>{value}</code>{/if}</pre>
  {/if}
</div>

<style>
  .block, .quoted { position: relative; }
  .quoted { display: flex; flex-direction: column; gap: 0.5rem; }
  .quoted pre { padding: 0; }
  .block {
    min-width: 0;
    background: var(--surface-hover);
    border-radius: var(--radius-md);
  }
  .head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding-inline-start: 1rem;
  }
  .lang {
    min-width: 0;
    color: var(--muted);
    font-size: 0.75rem;
    line-height: 1.35;
    overflow-wrap: anywhere;
  }
  pre {
    margin: 0;
    padding: 0 1rem 1rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  .text pre {
    font: inherit;
  }
  .aligned pre {
    white-space: pre;
    overflow-x: auto;
    scrollbar-width: thin;
    scrollbar-color: var(--muted) transparent;
  }
  code {
    font-family: var(--font-mono);
    font-size: 0.85rem;
  }
</style>
