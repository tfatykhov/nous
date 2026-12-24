<script lang="ts">
  import { onDestroy, tick } from 'svelte';

  // Blocks select their existing body. A whole reply needs a plain copy below the controls.
  let { value, open = false, announce, body, note = $bindable('') }: {
    value: string; open?: boolean; announce?: (message: string) => void; body?: HTMLElement | null; note?: string;
  } = $props();

  const reply = $derived(!!announce);
  let fallback = $state<HTMLElement>();
  let copied = $state(false);
  let timer = 0;

  async function copy() {
    if (open) return;
    clearTimeout(timer);
    note = '';
    announce?.('');
    try {
      await navigator.clipboard.writeText(value);
      copied = true;
    } catch {
      // The clipboard needs a secure context, and the LAN host serves plain http: select the text instead.
      copied = false;
      note = 'Selected. Copy it with the keyboard or the menu.';
      await tick();
      const target = reply ? fallback : body;
      if (target) getSelection()?.selectAllChildren(target);
    }
    clearTimeout(timer); // of a second press that came while the first one waited
    announce?.(copied ? 'Copied' : note);
    timer = window.setTimeout(() => {
      copied = false;
      note = '';
      announce?.('');
    }, copied ? 2000 : 8000);
  }

  onDestroy(() => clearTimeout(timer));
</script>

<button type="button" class:whole={reply} aria-disabled={open} aria-label={reply ? 'Copy reply' : undefined}
  onclick={copy}>{copied ? 'Copied' : 'Copy'}</button>
{#if !reply}<span class="sr" role="status">{copied ? 'Copied' : note}</span>{/if}
{#if reply && note}
  <div class="fallback">
    <span>{note}</span>
    <pre bind:this={fallback} dir="auto">{value}</pre>
  </div>
{/if}

<style>
  button {
    flex: none;
    min-width: 5rem; /* Copy and Copied keep one width */
    min-height: 44px;
    padding: 0 1rem;
    font: inherit;
    font-size: 0.8125rem;
    font-weight: 600;
    text-align: end;
    color: var(--accent);
    background: none;
    border: 0;
    border-radius: var(--radius-sm);
    cursor: pointer;
  }
  button[aria-disabled='true'] {
    opacity: 0.5;
    cursor: default;
  }
  button:hover:not([aria-disabled='true']) {
    text-decoration: underline;
    text-underline-offset: 2px;
  }
  button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: -4px;
  }
  button.whole {
    min-width: 3.75rem;
    text-align: center;
    padding: 0;
    font-size: 0.875rem;
    color: var(--text);
    text-decoration: underline;
    text-underline-offset: 0.2em;
  }
  .fallback {
    order: 1;
    flex: 0 0 100%;
    min-width: 0;
    box-sizing: border-box;
    padding: 1rem;
    background: var(--surface-hover);
    border-radius: var(--radius-md);
    color: var(--muted);
    font-size: 0.8125rem;
    overflow-wrap: anywhere;
  }
  pre {
    margin: 0.5rem 0 0;
    white-space: pre-wrap;
    color: var(--text);
    font: 1rem/1.5 var(--font-ui);
  }
  .sr {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: -1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
</style>
