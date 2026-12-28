<script lang="ts">
  import { untrack } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import { problemText } from '../../lib/autonomy_settings';
  import { fmtDay, fmtUtc } from '../../lib/harness';
  import { changeSharing, type SharingAction, type SharingState } from '../../lib/settings';

  let { initial }: { initial: SharingState } = $props();
  let shared = $state(untrack(() => initial));
  let name = $state('');
  let address = $state('');
  let code = $state('');
  let setup = $state('neither');
  let busy = $state(false);
  let problem = $state('');
  let removing = $state('');
  let current = $derived(shared.pending);

  async function save(change: SharingAction) {
    if (busy) return;
    busy = true;
    problem = '';
    try {
      shared = await changeSharing(change);
      if (change.action === 'offer' || change.action === 'join') {
        name = address = code = '';
        setup = 'neither';
      }
      removing = '';
    } catch (error) {
      problem = problemText(error, 'change');
    } finally {
      busy = false;
    }
  }
</script>

<section aria-labelledby="between-title">
  <header>
    <h2 id="between-title">Between the Nouses</h2>
    <Button class="max-md:min-h-11" variant="outline" size="sm" disabled={busy} onclick={() => void save({ action: 'list' })}>Check connections</Button>
  </header>
  <p>Only people connected here can exchange messages with this Nous. Send <code>/between</code> in the phone app to see the same list.</p>
  <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={() => void save({ action: 'mode', mode: shared.paused ? 'resume' : 'pause' })}>
    {shared.paused ? 'Resume connections' : 'Pause everything'}
  </Button>
  {#if shared.paused}<p role="status">All exchanges are paused.</p>{/if}
  {#if problem}<p class="warning" role="alert">{problem}</p>{/if}
  {#if current}
    <div class="invite" aria-live="polite">
      <h3>Connect with {current.name}</h3>
      <p>{current.address}</p>
      {#if current.stage === 'offer' && shared.code}
        <strong>{shared.code}</strong>
        <p>Enter this code on the other dashboard within five minutes. Then check connections here.</p>
      {:else if current.stage === 'confirm'}
        <p>Check that the name and address match the person who entered your code.</p>
        <Button class="max-md:min-h-11" disabled={busy} onclick={() => void save({ action: 'confirm', connection: current?.id })}>Confirm connection</Button>
      {:else if current.stage === 'waiting'}
        <p>Confirm on the other dashboard, then check connections here.</p>
      {:else}
        <p>Check connections when the code has been entered, or cancel and start again.</p>
      {/if}
      <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={() => void save({ action: 'cancel', connection: current?.id })}>Cancel</Button>
    </div>
  {:else if shared.people.filter(p => p.state !== 'disconnected').length < 10}
    <details>
      <summary>Connect another Nous</summary>
      <form onsubmit={(event) => {
        event.preventDefault();
        void save({ action: code.trim() ? 'join' : 'offer', name, address, setup, ...(code.trim() ? { code } : {}) });
      }}>
        <label>Person’s name<input required bind:value={name} maxlength="60" /></label>
        <label>Other Nous’s private HTTPS address<input required type="url" bind:value={address} placeholder="https://…" /></label>
        <label>Who set up this Nous for the other?
          <select bind:value={setup}>
            <option value="neither">Each person set up their own</option>
            <option value="here">I set up the other Nous</option>
            <option value="there">They set up this Nous</option>
          </select>
        </label>
        <p>{setup === 'here' ? 'Starts with Decides itself. Automatic checks can miss private details.' : 'Starts with Asks me first.'}</p>
        <label>Code from the other dashboard (optional)<input bind:value={code} maxlength="12" autocomplete="off" /></label>
        <Button class="max-md:min-h-11" type="submit" disabled={busy || !address.trim() || !name.trim()}>{code.trim() ? 'Use code' : 'Show a code'}</Button>
      </form>
    </details>
  {/if}
  {#each shared.people as person (person.id)}
    <article>
      <header>
        <h3>{person.name}</h3>
        <span>{person.state} · v{person.version} · {fmtDay(person.date)}</span>
      </header>
      {#if person.state === 'connected'}
        <fieldset disabled={busy}>
          <legend>Sending to {person.name}</legend>
          {#each [['auto', 'Decides itself'], ['ask', 'Asks me first'], ['off', 'Off']] as [mode, label]}
            <label>
              <input type="radio" name={'mode-' + person.id} checked={person.mode === mode}
                disabled={mode === 'auto' && person.invited}
                onclick={(event) => {
                  event.preventDefault();
                  if (mode !== person.mode) void save({ action: 'mode', connection: person.id, mode });
                }} />
              {label}
            </label>
          {/each}
        </fieldset>
        <p>Automatic checks can miss private details.</p>
        {#if person.invited}<p>Only the paired person can enable Decides itself in the app.</p>{/if}
        <p>Changes here appear in Updates.</p>
      {/if}
      {#if person.notice}
        <p class="warning">{person.notice}</p>
        {#if person.state === 'connected'}
          <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={() => void save({ action: 'retry', connection: person.id })}>Retry delivery</Button>
        {/if}
      {/if}
      {#if !person.items}
        <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={() => void save({ action: 'list', connection: person.id })}>Show history</Button>
      {:else}
        {#each person.items as item (item.id)}
          <div class="message">
            <b>{item.outgoing ? 'To' : 'From'} {person.name} · {item.reason}</b>
            <p dir="auto">{item.text || 'Taken back'}</p>
            <span>{fmtUtc(item.time)} · {item.status} · Topic {item.topic.slice(0, 8)} · {item.tokens} tokens</span>
          </div>
        {:else}
          <p>No messages yet.</p>
        {/each}
        {#if person.older}
          <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={() => void save({ action: 'list', connection: person.id, page: (person.page ?? 1) + 1 })}>Earlier</Button>
        {/if}
        {#if (person.page ?? 1) > 1}
          <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={() => void save({ action: 'list', connection: person.id, page: (person.page ?? 1) - 1 })}>Newer</Button>
        {/if}
      {/if}
      {#if person.state !== 'disconnected'}
        {#if removing === person.id}
          <p>Disconnect {person.name}? This cancels waiting messages and removes their notes from recall. Your history stays here.</p>
          <Button class="max-md:min-h-11" disabled={busy} onclick={() => void save({ action: 'disconnect', connection: person.id })}>Disconnect {person.name}</Button>
          <Button class="max-md:min-h-11" variant="outline" onclick={() => removing = ''}>Keep connected</Button>
        {:else}
          <Button class="max-md:min-h-11" variant="outline" size="sm" onclick={() => removing = person.id}>Disconnect</Button>
        {/if}
      {/if}
    </article>
  {/each}
</section>

<style>
  section { max-width: 56rem; overflow-wrap: anywhere; font-size: 0.875rem; }
  section, article, .invite { border-top: 1px solid var(--border); margin-top: 1rem; padding-top: 1rem; }
  header { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; justify-content: space-between; }
  h2, h3, summary { font-weight: 650; }
  h2 { font-size: 1rem; }
  summary { cursor: pointer; padding-block: .75rem; }
  p { margin: .5rem 0; }
  section > p, span { color: var(--muted); }
  span { font-size: .8125rem; }
  .warning { color: var(--warn-text); }
  form, label { display: grid; gap: .5rem; }
  form { max-width: 27rem; gap: .875rem; }
  fieldset { display: flex; gap: 1rem; flex-wrap: wrap; margin-block: .75rem; }
  legend { font-weight: 600; margin-bottom: .25rem; }
  fieldset label { display: flex; align-items: center; min-height: 2.75rem; }
  form input, select { padding: .625rem; min-width: 0; width: 100%; border: 1px solid var(--field-border); border-radius: var(--radius-sm); }
  strong { display: block; font: bold 1.375rem/1.6 monospace; letter-spacing: .08em; }
  .message { margin-block: .875rem; padding-inline-start: .75rem; border-inline-start: 2px solid var(--border); }
  .message p { white-space: pre-wrap; }
</style>
