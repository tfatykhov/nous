<script lang="ts">
  import { onMount, tick } from 'svelte';
  import { apiRequest } from '../lib/api';
  import { fmtWhen } from '../lib/harness';
  import { Button } from '../lib/ui/button';

  type Saved = { name: string; purpose: string; unattended: boolean; added: string; last_used: string | null };
  type Listing = { available: boolean; isolated?: boolean; keys: Saved[] };
  const base = '/integrations/keys';
  let data = $state<Listing>();
  let busy = $state(false);
  let error = $state('');
  let message = $state('');
  let editing = $state<Saved | 'new' | null>(null);
  let removing = $state('');
  let name = $state('');
  let purpose = $state('');
  let unattended = $state(false);
  let editor = $state<HTMLFormElement>();
  let heading: HTMLHeadingElement;

  async function request(method = 'GET', body?: unknown) {
    busy = true;
    error = message = '';
    try {
      const id = encodeURIComponent(removing || name);
      if (method === 'POST') data = await apiRequest<Listing>(`${base}/${id}`, 'POST', body);
      else if (method === 'PUT') data = await apiRequest<Listing>(`${base}/${id}`, 'PUT', body);
      else if (method === 'DELETE') data = await apiRequest<Listing>(`${base}/${id}`, 'DELETE', body);
      else data = await apiRequest<Listing>(base);
      if (method !== 'GET') {
        message = method === 'DELETE' ? 'Key deleted.' : 'Key saved.';
        close();
      }
    } catch (e) {
      const problem = (e as { body?: { error?: string } }).body?.error;
      error = problem || 'Could not update the key list. Refresh and try again.';
    } finally {
      busy = false;
    }
  }

  onMount(() => { void request(); });

  function close() {
    editing = null;
    removing = '';
    error = '';
    heading?.focus();
  }

  async function edit(row?: Saved) {
    editing = row ?? 'new';
    removing = error = message = '';
    name = row?.name ?? '';
    purpose = row?.purpose ?? '';
    unattended = row?.unattended ?? false;
    await tick();
    editor?.querySelector<HTMLInputElement>('input:not([readonly])')?.focus();
  }

  function save(event: SubmitEvent) {
    event.preventDefault();
    const input = editor!.querySelector<HTMLInputElement>('input[type=password]')!;
    const value = input.value;
    input.value = '';
    void request(editing === 'new' ? 'POST' : 'PUT', { purpose, unattended, ...(value ? { value } : {}) });
  }
</script>

<header class="view-head">
  <div>
    <h1 class="page-h1" tabindex="-1" bind:this={heading}>Keys</h1>
    <p class="subtitle">A command that uses a key can read it. Add only keys Nous may really use.</p>
  </div>
  {#if !editing}
    <Button class="max-md:min-h-11" disabled={busy} variant="outline" onclick={() => void request()}>Refresh</Button>
    <Button class="max-md:min-h-11" disabled={busy || !data?.available} onclick={() => void edit()}>Add key</Button>
  {/if}
</header>

{#if error}<p class="mb-4 text-[var(--err-text)]" role="alert">{error}</p>{/if}
{#if message}<p class="mb-4" role="status">{message}</p>{/if}
{#if !data && busy}<p role="status">Loading keys…</p>{/if}
{#if data && !data.available}
  <p class="mb-4" role="status">To save keys, configure the host credential key file in NOUS_MCP_CLIENT_KEY_FILE.</p>
{/if}
{#if data?.isolated === false}
  <p class="mb-4" role="status">This installation cannot use keys yet. Start Nous as root in the current Linux image with NOUS_COMMAND_USER set to nous-shell.</p>
{/if}
{#if editing}
  {#key editing}
    <form class="panel grid gap-4 max-w-xl" bind:this={editor} onsubmit={save} autocomplete="off">
      <h2 class="font-semibold">{editing === 'new' ? 'Add key' : 'Edit key'}</h2>
      <label>Name
        <input type="text" bind:value={name} required pattern={'[A-Z][A-Z0-9_]{1,63}'} readonly={editing !== 'new'}
          spellcheck="false" aria-describedby="name-help" />
      </label>
      <p id="name-help" class="help">Use 2 to 64 uppercase letters, numbers or underscores. Start with a letter.</p>
      <label>{editing === 'new' ? 'Value' : 'Replacement value'}
        <input type="password" autocomplete="new-password" minlength="8" maxlength="8192" required={editing === 'new'}
          aria-describedby="value-help" />
      </label>
      <p id="value-help" class="help">{editing === 'new' ? 'At least eight characters. You cannot view it after saving.' : 'Leave blank to keep the current value.'}</p>
      <label>What is it for?
        <input type="text" bind:value={purpose} required maxlength="240" />
      </label>
      <p class="help">Nous sees the name and purpose. Keep secrets out of both.</p>
      <label class="flex items-center gap-2 min-h-11"><input type="checkbox" bind:checked={unattended} /> May be used without me</label>
      <p class="help">When off, only commands in your chat may use this key. When on, jobs, schedules and goals can use it too.</p>
      <div class="flex gap-2">
        <Button class="max-md:min-h-11" type="submit" disabled={busy}>Save key</Button>
        <Button class="max-md:min-h-11" type="button" variant="outline" disabled={busy} onclick={close}>Cancel</Button>
      </div>
    </form>
  {/key}
{:else if data}
  {#if !data.keys.length && data.available}
    <p class="panel">No keys saved. Add a key to make it available to a command by name.</p>
  {/if}
  <ul class="grid gap-3">
    {#each data.keys as key (key.name)}
      <li class="panel flex flex-wrap items-center gap-4 justify-between">
        <div class="min-w-0">
          <h2 class="font-mono font-medium">{key.name}</h2>
          <p>{key.purpose}</p>
          <p class="text-sm text-[var(--muted)]">{key.unattended ? 'Chat and background work' : 'Chat only'}</p>
          <p class="text-sm text-[var(--muted)]">Added {fmtWhen(key.added)}. Last used {key.last_used ? fmtWhen(key.last_used) : 'never'}.</p>
        </div>
        {#if removing === key.name}
          <div class="flex flex-wrap items-center gap-2">
            <p>Delete {key.name}?</p>
            <Button class="max-md:min-h-11" variant="destructive" disabled={busy} onclick={() => void request('DELETE', {})}>Yes, delete</Button>
            <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={close}>Cancel</Button>
          </div>
        {:else}
          <div class="flex flex-wrap gap-2">
            <Button class="max-md:min-h-11" variant="outline" disabled={busy || !data.available} onclick={() => void edit(key)}>Edit or replace</Button>
            <Button class="max-md:min-h-11" variant="outline" disabled={busy} onclick={() => { removing = key.name; message = ''; }}>Delete</Button>
          </div>
        {/if}
      </li>
    {/each}
  </ul>
{/if}

<style>
  .panel { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius);
    box-shadow: var(--card-shadow); padding: 1rem; overflow-wrap: anywhere; }
  input:not([type=checkbox]) { display: block; width: 100%; min-width: 0; padding: 0.5rem;
    height: 2.75rem; border-radius: var(--ctl-radius); border: 1px solid var(--field-border); background: var(--surface); }
  input:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .help { margin-top: -0.65rem; font-size: 0.8125rem; color: var(--muted); }
</style>
