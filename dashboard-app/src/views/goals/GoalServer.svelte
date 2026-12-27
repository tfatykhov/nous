<script lang="ts">
  import { untrack } from 'svelte';
  import type { ServerOptions, ServerChoice } from '../../lib/goals';

  let { options, team = false, initial = null, choice = $bindable(null), disabled = false }: {
    team?: boolean; initial?: ServerChoice | null;
    options: ServerOptions; choice: ServerChoice | null; disabled?: boolean;
  } = $props();
  const draft = untrack(() => initial);
  let dollars = $state(String((draft?.cents ?? 0) / 100));
  let needed = $state(draft?.needed.filter(k => !options.keys.includes(k)).join(', ') ?? '');
  let enabled = $state(!!draft);
  let memories = $state(draft?.memories ?? false);
  const required = $derived((team ? options.team : options.solo) ?? []);
  let companies = $derived<string[]>(draft?.memories ? [...draft.companies] : [...required]);
  let keys = $state([...(draft?.keys ?? []), ...(draft?.needed.filter(k => options.keys.includes(k)) ?? [])]);
  const missing = $derived(needed.trim().split(/[ ,]+/).filter(Boolean));
  const cents = $derived(Math.round(Number(dollars) * 100));
  const problem = $derived(!/^\d+(\.\d{1,2})?$/.test(dollars) || cents > 100000000
    ? 'Enter a dollar amount from zero to one million, with up to two decimal places.'
    : keys.some(name => !options.keys.includes(name)) ? 'A selected key is no longer released. Uncheck it or ask for it below.'
    : memories && !options.reader ? 'The read-only memory login is unavailable.'
    : memories && required.some(name => !companies.includes(name)) ? 'Include the companies for this goal: ' + required.join(', ')
    : missing.some(name => !/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(name) || options.keys.includes(name))
      ? 'Enter only missing names. Choose released keys from the list.'
      : memories && !companies.length ? 'Choose which companies can receive private text.' : '');
  $effect(() => {
    choice = enabled && options.available ? { keys, needed: [...new Set(missing)], cents,
      memories, companies: memories ? companies : [], problem } : null;
  });
</script>

<fieldset disabled={disabled} class="scope">
  <legend>This goal may do without asking</legend>
  <label><input type="checkbox" bind:checked={enabled} disabled={!options.available} /> Run programs on the server until the goal deadline</label>
  {#if !options.available}<p>{options.reason}</p>{/if}
  {#if enabled}
    <p>{options.rules}</p>
    <p>{options.stop}</p>
    <h4>Keys for programs</h4>
    {#each [...new Set([...options.keys, ...keys])] as key}
      <label><input type="checkbox" value={key} bind:group={keys} /> {key}</label>
    {:else}
      <p>No keys are released for scripts.</p>
    {/each}
    <p>{options.keys_note}</p>
    <label class="field">Still needed, names only<input type="text" bind:value={needed} autocomplete="off" /></label>
    <label class="field">Outside spending for the whole goal in dollars<input type="text" inputmode="decimal" bind:value={dollars} /></label>
    <p>{options.money}</p>
    <label><input type="checkbox" bind:checked={memories} disabled={!memories && (!options.reader || !options.companies.length)}/> Read private memories</label>
    {#if memories}
      <p>{options.memory}</p>
      <h4>Companies that may receive private text</h4>
      {#each options.companies as company}
        <label><input type="checkbox" value={company} bind:group={companies} /> {company}</label>
      {/each}
      <p>{options.providers}</p>
    {/if}
    {#if problem}<p role="alert">{problem}</p>{/if}
  {/if}
</fieldset>

<style>
  .scope { min-width: 0; border: 0; margin: 1rem 0; padding: 0; font-size: .875rem; overflow-wrap: anywhere; }
  legend, h4 { padding: 0; margin: .75rem 0 .25rem; font-weight: 600; }
  label { display: flex; align-items: center; gap: .5rem; min-height: 2rem; }
  .field { display: grid; margin-top: .75rem; max-width: 24rem; }
  input[type="text"] { font: inherit; color: inherit; background: var(--surface); border: 1px solid var(--field-border);
    padding: .5rem; border-radius: var(--radius-sm); min-width: 0; width: 100%; }
  p { font-size: .8125rem; color: var(--muted); line-height: 1.5; margin: .375rem 0; max-width: 70ch; }
  [role="alert"] { color: var(--warn-text); }
  @media (max-width: 768px) { label { min-height: 2.75rem; } }
</style>
