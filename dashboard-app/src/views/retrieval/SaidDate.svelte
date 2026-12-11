<script lang="ts">
  import { onMount } from 'svelte';
  import { apiRequest, type ApiAnswerError } from '../../lib/api';
  import { problemText } from '../../lib/autonomy_settings';
  import { routeHref } from '../../lib/router';
  import { Button } from '../../lib/ui/button';

  // The owner's said-date setting (GET and POST /admin/said-date, nous/api/rest.py). With the settings store on
  // (``settings_page``) the Settings page holds it, with its record and undo, and this card only shows it. Off, this card
  // is its switch: it applies from the next recall, with no restart; the dashboard sends no secret, the login proxy adds it.
  // ``persisted`` (POST only): false when the server could not store the change, so it holds only until a restart.
  interface Answer { enabled: boolean; render_enabled: boolean; settings_page?: boolean; persisted?: boolean }

  const LABEL = 'Date facts by when they were said';
  let answer = $state<Answer | null>(null);
  let readError = $state(false);
  let busy = $state(false);
  // The radios' value: set back to the saved one when a change is refused.
  let chosen = $state(false);
  let note = $state<{ text: string; ok: boolean } | null>(null);
  // The live value was set but the server could not store it: "Save again" sends it once more.
  let unsaved = $state(false);

  onMount(async () => {
    try {
      answer = await apiRequest<Answer>('/admin/said-date');
      chosen = answer.enabled;
    } catch {
      readError = true;
    }
  });

  async function choose(on: boolean, again = false) {
    if (!answer || busy || (answer.enabled === on && !again)) return;
    busy = true;
    note = null;
    try {
      answer = await apiRequest<Answer>('/admin/said-date', 'POST', { enabled: on });
      chosen = answer.enabled;
      unsaved = answer.persisted === false;
      const word = on ? 'On' : 'Off';
      note = answer.persisted === false
        ? { text: `${word} now, but not saved for the next restart. Try again.`, ok: false }
        : { text: on ? 'On. The next recall shows said dates.' : 'Off. The next recall shows no said dates.', ok: true };
    } catch (err) {
      chosen = answer.enabled;
      // The server's own words when it sent some (a 403 reads differently from a lost answer), as the Limits screen does.
      const why = (err as ApiAnswerError).status === 404 ? 'This server has no said-date setting.' : problemText(err, 'change');
      note = { text: `Not saved. ${why}`, ok: false };
    } finally {
      busy = false;
    }
  }
</script>

{#if readError}
  <p class="read-error" role="alert">Could not read the said-date setting.</p>
{:else if answer}
  <section class="card" aria-labelledby="said-title">
    <div class="row">
      <h2 id="said-title">{LABEL}</h2>
      {#if answer.settings_page}
        <p class="state" class:on={answer.enabled}>{answer.enabled ? 'On' : 'Off'}</p>
      {:else}
        <fieldset class="choice" disabled={busy}>
          <legend class="sr-only">{LABEL}</legend>
          {#each [false, true] as on (on)}
            <label class="opt opt-{on ? 'on' : 'off'}" class:on={answer.enabled === on}>
              <input type="radio" name="said-date" value={on} bind:group={chosen} disabled={busy} aria-describedby="said-d"
                onchange={() => void choose(on)} />
              <span>{on ? 'On' : 'Off'}</span>
            </label>
          {/each}
        </fieldset>
      {/if}
      <div class="more">
        <p class="description" id="said-d">A fact with no date of its own shows the day it was mentioned, marked 'said'.</p>
        {#if answer.render_enabled}
          <p class="line">Fact dates are shown on this server, so this applies from the next recall.</p>
        {:else}
          <p class="line needs">Fact dates are not shown on this server (NOUS_TEMPORAL_RENDER_ENABLED is off), so this changes
            nothing until they are.</p>
        {/if}
        {#if answer.settings_page}
          <p class="line"><a href={routeHref('settings')}>Change it on the Settings page</a>, where each change is kept and
            can be undone.</p>
        {/if}
        {#if note}<p class="note" class:note-err={!note.ok} role="status">{note.text}</p>{/if}
        {#if unsaved}
          <Button variant="outline" size="sm" class="mt-2 max-md:min-h-11 max-md:px-4" disabled={busy}
            onclick={() => void choose(chosen, true)}>{busy ? 'Saving…' : 'Save again'}</Button>
        {/if}
      </div>
    </div>
  </section>
{/if}

<style>
  h2 { font-size: 0.875rem; font-weight: 600; margin: 0; overflow-wrap: anywhere; }
  .read-error { font-size: 0.8125rem; color: var(--warn-text); margin: 0 0 1rem; }
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1rem 1.25rem; margin: 0 0 1rem; min-width: 0; }
  /* Its words at the left, its switch or value at the right, the rest under both (as on the Limits screen). */
  .row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.25rem 1rem; min-width: 0; }
  .more { grid-column: 1 / -1; min-width: 0; }
  .description { font-size: 0.8125rem; margin: 0; max-width: 72ch; }
  .line { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; max-width: 72ch; overflow-wrap: anywhere; }
  .needs { color: var(--warn-text); }
  .choice { display: inline-flex; border: 0; margin: 0; padding: 2px; border-radius: var(--ctl-radius); background: var(--wash);
    min-width: 0; }
  .choice:disabled { opacity: 0.7; }
  .opt { position: relative; display: inline-flex; align-items: center; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius);
    font-size: 0.8125rem; color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: background var(--transition), color var(--transition); }
  .choice:disabled .opt { cursor: default; }
  .opt input { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; }
  .opt:has(input:focus-visible) { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .opt-on.on { background: var(--ok-bg); color: var(--ok-text); font-weight: 600; }
  .opt-off.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  /* The value as a word on a tint, as the chosen option of the switch shows it. */
  .state { margin: 0; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius); background: var(--wash); color: var(--text);
    font-size: 0.8125rem; font-weight: 600; white-space: nowrap; }
  .state.on { background: var(--ok-bg); color: var(--ok-text); }
  .note { font-size: 0.8125rem; color: var(--save-ok); margin: 0.5rem 0 0; overflow-wrap: anywhere; }
  .note-err { color: var(--save-err); }
  @media (max-width: 768px) {
    .opt { min-height: 2.75rem; padding: 0 1rem; }
  }
</style>
