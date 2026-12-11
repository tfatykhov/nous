<script lang="ts">
  import { onMount } from 'svelte';
  import { apiRequest } from '../../lib/api';
  import { routeHref } from '../../lib/router';

  // The said-date setting as it is now (GET /admin/said-date, nous/api/rest.py). Since settings to UI, Phase 1b, it is
  // changed on the Settings page, which saves it with its record and undo; this card only shows it.
  interface Answer { enabled: boolean; render_enabled: boolean }

  const LABEL = 'Date facts by when they were said';
  let answer = $state<Answer | null>(null);
  let readError = $state(false);

  onMount(async () => {
    try {
      answer = await apiRequest<Answer>('/admin/said-date');
    } catch {
      readError = true;
    }
  });
</script>

{#if readError}
  <p class="read-error" role="alert">Could not read the said-date setting.</p>
{:else if answer}
  <section class="card" aria-labelledby="said-title">
    <div class="row">
      <h2 id="said-title">{LABEL}</h2>
      <p class="state" class:on={answer.enabled}>{answer.enabled ? 'On' : 'Off'}</p>
      <div class="more">
        <p class="description" id="said-d">A fact with no date of its own shows the day it was mentioned, marked 'said'.</p>
        {#if answer.render_enabled}
          <p class="line">Fact dates are shown on this server, so this applies from the next recall.</p>
        {:else}
          <p class="line needs">Fact dates are not shown on this server (NOUS_TEMPORAL_RENDER_ENABLED is off), so this changes
            nothing until they are.</p>
        {/if}
        <p class="line"><a href={routeHref('settings')}>Change it on the Settings page</a>, where each change is kept and
          can be undone.</p>
      </div>
    </div>
  </section>
{/if}

<style>
  h2 { font-size: 0.875rem; font-weight: 600; margin: 0; overflow-wrap: anywhere; }
  .read-error { font-size: 0.8125rem; color: var(--warn-text); margin: 0 0 1rem; }
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1rem 1.25rem; margin: 0 0 1rem; min-width: 0; }
  /* Its words at the left, its value at the right, the rest under both (as on the Limits screen). */
  .row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.25rem 1rem; min-width: 0; }
  .more { grid-column: 1 / -1; min-width: 0; }
  .description { font-size: 0.8125rem; margin: 0; max-width: 72ch; }
  .line { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; max-width: 72ch; overflow-wrap: anywhere; }
  .needs { color: var(--warn-text); }
  /* The value as a word on a tint, as the chosen option of the old switch showed it. */
  .state { margin: 0; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius); background: var(--wash); color: var(--text);
    font-size: 0.8125rem; font-weight: 600; white-space: nowrap; }
  .state.on { background: var(--ok-bg); color: var(--ok-text); }
</style>
