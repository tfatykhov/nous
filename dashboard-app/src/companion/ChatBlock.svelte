<script lang="ts">
  // F127: a fenced block of a chat reply, words to use elsewhere or code, with its Copy button. The reader
  // (markdown.ts) says which of the two it is.
  // `open`: it is still being written, so nobody copies half a draft.
  import { ALIGNED } from './markdown';

  let { value, lang = '', text = false, open = false }: { value: string; lang?: string; text?: boolean; open?: boolean } = $props();

  let body: HTMLElement | null = $state(null);
  let copied = $state(false);
  let note = $state('');
  let timer = 0;

  async function copy() {
    if (open) return;
    clearTimeout(timer);
    note = '';
    try {
      await navigator.clipboard.writeText(value);
      copied = true;
    } catch {
      // The clipboard needs a secure context, and the LAN host serves plain http: select the text instead.
      copied = false;
      getSelection()?.selectAllChildren(body!);
      note = 'Selected. Copy it with the keyboard or the menu.';
    }
    clearTimeout(timer); // of a second press that came while the first one waited
    timer = window.setTimeout(() => ((copied = false), (note = '')), copied ? 2000 : 8000);
  }
</script>

<div class="block" class:text class:aligned={ALIGNED.test(value)}>
  <div class="head">
    <span class="lang">{note || (text ? '' : lang)}</span>
    <button type="button" aria-disabled={open} onclick={copy}>{copied ? 'Copied' : 'Copy'}</button>
  </div>
  <!-- One line: a <pre> shows every space of its markup. -->
  <!-- prettier-ignore -->
  <pre bind:this={body} dir={text ? 'auto' : undefined}>{#if text}{value}{:else}<code>{value}</code>{/if}</pre>
  <span class="sr" role="status">{copied ? 'Copied' : note}</span>
</div>

<style>
  .block {
    position: relative; /* holds .sr */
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
