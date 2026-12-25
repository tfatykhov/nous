<script lang="ts">
  // Up to two things to say next, under the newest reply. A press is the owner's next message, sent by its reply's id.
  import { chat } from './talk.svelte';
  import type { ApiAnswerError } from '../lib/api';

  /** `ongone` gets the words of a step the server no longer takes: the owner can still send them as their own. */
  let { message, words, onpress, ongone }: {
    message: number; words: string[]; onpress: (e: MouseEvent) => void; ongone: (step: string) => void;
  } = $props();
  const shownAt = performance.now();
  let chosen = $state('');
  let closed = $state(false);
  let problem = $state('');

  async function press(step: string, e: MouseEvent) {
    // The buttons come up where the finger may already be on its way to something else.
    if (chosen || performance.now() - shownAt < 500) return;
    problem = '';
    chosen = step;
    onpress(e);
    try {
      await chat.takeStep(message, step);
    } catch (err) {
      const { status, body } = err as ApiAnswerError & { body?: { error?: { code?: string; message?: string } } };
      closed = status === 409;
      problem = body?.error?.message || 'No answer. Try again.';
      chosen = '';
      if (body?.error?.code === 'STEP_GONE') ongone(step);
    }
  }
</script>

<div class="next" role="group" aria-label="Next steps" aria-busy={!!chosen}>
  {#if !closed}
    <div class="buttons">
      {#each words as step (step)}
        <button type="button" dir="auto" disabled={!!chosen} onclick={(e) => press(step, e)}>{step}</button>
      {/each}
    </div>
  {/if}
  {#if chosen}<p role="status">Sending</p>{/if}
  {#if problem}<p role="alert">{problem}</p>{/if}
</div>

<style>
  .next { display: grid; gap: 0.375rem; }
  .buttons { display: flex; flex-wrap: wrap; gap: 0.5rem; }
  button {
    min-height: 44px;
    max-width: 100%;
    padding: 0.5rem 1rem;
    font: inherit;
    font-size: 0.9375rem;
    font-weight: 500;
    text-align: start;
    background: transparent;
    border: 1px solid var(--muted);
    border-radius: var(--ctl-radius);
    color: var(--text);
    cursor: pointer;
    overflow-wrap: anywhere;
  }
  button:hover:enabled { border-color: var(--text); }
  button:disabled { opacity: 0.55; cursor: wait; }
  button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  p { margin: 0; color: var(--muted); font-size: 0.875rem; }
  p[role='alert'] { color: var(--text); }
</style>
