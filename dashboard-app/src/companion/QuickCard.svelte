<script module lang="ts">
  import type { CardAnswer, Part } from './talk.svelte';

  export interface CardPart extends Part {
    type: 'card';
    id: string;
    title: string;
    fields: {
      id: string;
      kind: 'date' | 'text' | 'choice' | 'ticks';
      label: string;
      options?: string[];
      start?: string | number | number[];
    }[];
    buttons: { id: string; label: string }[];
    state: 'open' | 'answered' | 'closed';
    answer?: string;
    open_until: string;
  }
</script>

<script lang="ts">
  import { chat } from './talk.svelte';

  let { card, message, answer }: { card: CardPart; message: number; answer?: string } = $props();
  let form = $state<HTMLFormElement>();
  let sending = $state(false);
  let accepted = $state('');
  let closed = $state(false);
  let problem = $state('');
  const label = $derived(answer || card.answer || accepted);

  $effect(() => {
    if (label || card.state !== 'open') return;
    const end = Date.parse(card.open_until);
    const wait = end - Date.now();
    if (wait <= 0) closed = true;
    else if (wait <= 2147483647) {
      const timer = setTimeout(() => (closed = true), wait);
      return () => clearTimeout(timer);
    }
  });

  async function send(button: CardPart['buttons'][number]) {
    if (sending || !form?.reportValidity()) return;
    const data = new FormData(form);
    const values: CardAnswer['values'] = {};
    for (const { kind, id } of card.fields) {
      if (kind === 'ticks') values[id] = data.getAll(id).map(Number);
      else if (kind === 'choice') values[id] = Number(data.get(id));
      else values[id] = String(data.get(id));
    }
    problem = '';
    sending = true;
    try {
      await chat.answerCard({ message, id: card.id, button: button.id, values });
      accepted = button.label;
    } catch (err) {
      const error = (err as { body?: { error?: { message?: string; code?: string } } }).body?.error;
      if (error?.code === 'CARD_CLOSED') closed = true;
      else if (error?.code === 'CARD_ANSWERED') accepted = 'on another device';
      else problem = error?.message || 'No answer. Try again.';
    } finally {
      sending = false;
    }
  }
</script>

{#if label || closed || card.state !== 'open'}
  <div class="summary">
    <strong>{card.title}</strong>
    <p role="status">{label ? 'Answered: ' + label : 'No longer open'}</p>
  </div>
{:else}
  <form bind:this={form} aria-label={card.title} aria-busy={sending} onsubmit={(e) => e.preventDefault()}>
    <strong>{card.title}</strong>
    {#if card.text}<p>{card.text}</p>{/if}
    {#each card.fields as field (field.id)}
      {#if field.kind === 'ticks'}
        <fieldset disabled={sending}>
          <legend>{field.label}</legend>
          {#each field.options ?? [] as option, i}
            <label class="tick">
              <input type="checkbox" name={field.id} value={i} checked={Array.isArray(field.start) && field.start.includes(i)} />
              {option}
            </label>
          {/each}
        </fieldset>
      {:else}
        <label>
          {field.label}
          {#if field.kind === 'choice'}
            <select name={field.id} required disabled={sending} value={field.start ?? ''}>
              <option disabled value="">Choose one</option>
              {#each field.options ?? [] as option, i}
                <option value={i}>{option}</option>
              {/each}
            </select>
          {:else}
            <input type={field.kind} name={field.id} value={field.start ?? ''} maxlength="200" required disabled={sending} />
          {/if}
        </label>
      {/if}
    {/each}
    <div class="buttons">
      {#each card.buttons as button}
        <button type="button" disabled={sending} onclick={() => send(button)}>{button.label}</button>
      {/each}
    </div>
    {#if sending}<p role="status">Sending…</p>{/if}
    {#if problem}<p role="alert">{problem}</p>{/if}
  </form>
{/if}

<style>
  form {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.875rem;
    width: min(100%, 28rem);
    box-sizing: border-box;
    padding: 1rem;
    background: var(--surface);
    border: var(--card-border);
    box-shadow: var(--card-shadow);
    border-radius: var(--radius);
    overflow-wrap: anywhere;
  }
  strong { font-size: 1.125rem; line-height: 1.3; }
  p { margin: 0; white-space: pre-line; overflow-wrap: anywhere; }
  form strong + p { margin-top: -0.5rem; }
  .summary { display: grid; gap: 0.375rem; overflow-wrap: anywhere; }
  p { color: var(--muted); font-size: 0.9375rem; }
  p[role='alert'] { color: var(--text); }
  label, legend { font-size: 0.9375rem; font-weight: 500; }
  legend, fieldset { margin: 0; border: 0; padding: 0; min-width: 0; }
  .tick, .buttons { display: flex; align-items: center; gap: 0.5rem; }
  .tick { min-height: 44px; font-weight: 400; }
  input[type='checkbox'] { margin: 0; width: 1.125rem; height: 1.125rem; accent-color: var(--accent); }
  input:not([type='checkbox']), select {
    display: block;
    width: 100%;
    box-sizing: border-box;
    min-width: 0;
    min-height: 44px;
    padding: 0.5rem 0.625rem;
    margin-top: 0.375rem;
    font: inherit;
    font-size: 1rem;
    font-weight: 400;
    color: var(--text);
    background: var(--field-bg);
    border: 1px solid var(--field-border);
    border-radius: var(--radius-sm);
  }
  .buttons { flex-wrap: wrap; }
  button {
    min-height: 44px;
    max-width: 100%;
    padding: 0.5rem 1rem;
    font: inherit;
    font-size: 0.9375rem;
    font-weight: 500;
    background: var(--ctl-bg);
    border: 1px solid var(--ctl-border);
    border-radius: var(--ctl-radius);
    color: var(--text);
    cursor: pointer;
    overflow-wrap: anywhere;
  }
  button:first-child { background: var(--accent); border-color: var(--accent); color: var(--on-accent); }
  button:hover:enabled { border-color: var(--accent); }
  button:first-child:hover:enabled { background: var(--accent-dim); }
  button:disabled { opacity: 0.55; cursor: wait; }
  :is(button, select, input):focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
</style>
