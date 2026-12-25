<script lang="ts">
  import { aloud } from './aloud.svelte';

  // Chat.svelte ends the reading: this button can be drawn again elsewhere while its reply is read.
  let { id, texts, onstart }: { id: number; texts: string[]; onstart: () => void } = $props();

  const on = $derived(aloud.id === id);
  const note = $derived(aloud.note.of === id ? aloud.note.text : '');

  function press() {
    if (on) return aloud.stop();
    onstart();
    void aloud.start(id, texts);
  }
</script>

<button type="button" aria-label={on ? 'Stop reading' : 'Read aloud'} onclick={press}>{on ? 'Stop' : 'Read aloud'}</button>
{#if note}<span class="note">{note}</span>{/if}

<style>
  /* As Copy beside it. */
  button {
    flex: none;
    min-width: 5rem; /* Read aloud and Stop keep one width */
    min-height: 44px;
    padding: 0;
    text-align: start;
    font: inherit;
    font-size: 0.875rem;
    font-weight: 600;
    color: var(--text);
    background: none;
    border: 0;
    border-radius: var(--radius-sm);
    text-decoration: underline;
    text-underline-offset: 0.2em;
    cursor: pointer;
  }
  button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: -4px;
  }
  .note {
    order: 1;
    flex: 0 0 100%;
    padding-bottom: 0.5rem;
    font-size: 0.875rem;
    font-weight: 400;
    color: var(--text);
  }
</style>
