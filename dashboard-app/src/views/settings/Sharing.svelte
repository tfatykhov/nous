<script lang="ts">
  import { untrack } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import { problemText } from '../../lib/autonomy_settings';
  import { changeSharing, type SharingState } from '../../lib/settings';

  let { initial }: { initial: SharingState } = $props();
  let shared = $state(untrack(() => initial));
  let name = $state(untrack(() => initial.name));
  let busy = $state(false);
  let note = $state('');

  async function save(change: { name: string } | { withdraw: string }) {
    if (busy) return;
    busy = true;
    note = '';
    try {
      shared = await changeSharing(change);
      name = shared.name;
      note = 'name' in change ? 'Name saved.' : 'Item taken back.';
    } catch (error) {
      note = problemText(error, 'change');
    } finally {
      busy = false;
    }
  }
</script>

<section aria-labelledby="sharing-title">
  <h2 id="sharing-title">{shared.items.length ? `Sharing with ${shared.name}` : 'Sharing'}</h2>
  {#if shared.warning}<p class="warning" role="alert">{shared.warning}</p>{/if}
  {#if note}<p role="status">{note}</p>{/if}
  {#if shared.items.length}
    <p>Taking an item back leaves past messages intact. Take back all items to change the name.</p>
    <ul>
      {#each shared.items as item (item.id)}
        <li>
          <div><p>{item.text}</p><time datetime={item.date}>{item.date}</time></div>
          <Button variant="outline" size="sm" class="max-md:min-h-11" disabled={busy} onclick={() => void save({ withdraw: item.id })}>Take back</Button>
        </li>
      {/each}
    </ul>
  {:else}
    <p>Ask in chat to share something or make a first list. Review each item before you say yes.</p>
    <form onsubmit={(event) => { event.preventDefault(); void save({ name: name.trim() }); }}>
      <label>Member name <input bind:value={name} maxlength="60" disabled={busy} /></label>
      <Button type="submit" size="sm" class="max-md:min-h-11" disabled={busy || !name.trim() || name.trim() === shared.name}>Save name</Button>
    </form>
    {#if !shared.warning}<p>Nothing shared yet.</p>{/if}
  {/if}
</section>

<style>
  section { max-width: 56rem; overflow-wrap: anywhere; border-top: 1px solid var(--border); padding-top: 0.75rem; font-size: 0.8125rem; }
  h2 { font-size: 0.9375rem; font-weight: 650; }
  section > p, time { color: var(--muted); }
  section > .warning { color: var(--warn-text); }
  form, label, li { display: flex; flex-wrap: wrap; align-items: center; gap: 0.625rem; }
  form { margin: 0.75rem 0; }
  input { max-width: 100%; padding: 0.5rem; border: 1px solid var(--border); border-radius: var(--radius-sm); }
  ul { max-height: 16rem; overflow-y: auto; }
  li { padding: 0.625rem 0; border-bottom: 1px solid var(--border); }
  li div { flex: 1 1 14rem; overflow-wrap: anywhere; white-space: pre-wrap; }
</style>
