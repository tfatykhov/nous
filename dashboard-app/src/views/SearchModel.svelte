<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { Button } from '$lib/ui/button';
  import { apiRequest, type ApiAnswerError } from '$lib/api';
  import { fmtUtc } from '$lib/harness';
  import type { Server, SearchChoice, SearchSpec, SearchState } from '$lib/providers';

  let { initial, servers, revision, legacy }: {
    initial: SearchState; servers: Server[]; revision: number; legacy: string;
  } = $props();
  const endpoint = '/settings/models/search';
  const available = $derived(servers.filter(s => s.enabled));
  let status = $state(untrack(() => initial));
  let choice = $state<SearchChoice>({
    server: untrack(() => available[0]?.name ?? ''), model: '', limit: 512, query_prefix: '', document_prefix: ''
  });
  type Preview = { spec: SearchSpec; total: number; over: number };
  let preview = $state<Preview>();
  let busy = $state(false);
  let error = $state('');
  let message = $state('');
  let feedback: HTMLParagraphElement;
  const pause = 'Admission only observes. Nous keeps possible duplicates and pauses automatic merges, graph links, clusters, profile changes and reminder matches.';
  const name = (s: SearchSpec | { legacy:string }) => 'legacy' in s ? s.legacy + ' at OpenAI' : (s.server === '@environment' ? 'Environment' : s.server) + ' / ' + s.model;

  async function run(action: string) {
    if (busy) return;
    busy = true;
    message = error = '';
    try {
      if (action === 'preview') {
        preview = await apiRequest<Preview>(endpoint, 'POST', { action, revision, choice });
        message = 'Test passed. Check the destination and text count before starting.';
      } else {
        status = action === 'refresh' ? await apiRequest<SearchState>(endpoint) :
          await apiRequest<SearchState>(endpoint, 'POST', {
            action, revision, attempt: status.attempt, spec: preview?.spec, generation: status.generation, limits: status.limits
          });
        preview = undefined;
        message = action === 'stop' ? 'Change stopped. Search still uses the current model.' : action === 'confirm' ? 'Thresholds confirmed.' : action === 'remove' ?
          'Previous vectors removed.' : status.pending ? 'Preparing new vectors.' : 'Search settings updated.';
      }
    } catch (e) {
      error = ((e as ApiAnswerError).body as {error?: string})?.error ?? 'Could not check memory search. Try again.';
    } finally {
      busy = false;
      await tick();
      feedback?.focus();
    }
  }

  $effect(() => {
    if (!status.pending || status.error || busy) return;
    const attempt = status.attempt;
    const id = setTimeout(() => {
      void apiRequest<SearchState>(endpoint).then(next => {
        if (!busy && status.attempt === attempt) status = next;
      }).catch(() => { error = 'Could not refresh the progress. Try again.'; });
    }, 5000);
    return () => clearTimeout(id);
  });
</script>

{#if status.active}
  <p>Using {name(status.active)} at {status.active.address}. {status.active.width} numbers per vector.</p>
{:else if !status.textOnly}
  <p>Using {legacy} at OpenAI.</p>
{/if}
{#if status.textOnly}
  <p>Text search only. {status.active || legacy ? 'The embedding server is unavailable.' : 'No embedding model is connected.'}</p>
{/if}
{#if status.watching}
  <p class="notice">Thresholds unchecked since {fmtUtc(status.since)}. {pause}</p>
{/if}
<p tabindex="-1" role="status" bind:this={feedback}>{error || message || (busy ? 'Checking search…' : '')}</p>

<fieldset disabled={busy}>
  {#if status.pending}
    <p>Preparing {name(status.pending)}{'address' in status.pending ? ' at ' + status.pending.address : ''}. {status.built} of {status.total} texts ready.</p>
    <progress value={status.built} max={Math.max(status.total, 1)} aria-label="Prepared texts"></progress>
    <p>Keep both servers running. Nous retries failed batches three times before pausing. Search switches after all texts and indexes are ready.</p>
    <Button class="min-h-11" variant="outline" onclick={() => run('stop')}>Stop the change</Button>
  {/if}
  {#if status.error || error || status.pending || status.textOnly && status.active}
    {#if status.error}
      <p>{status.error}</p>
      <Button class="min-h-11" onclick={() => run('retry')}>Retry rebuild</Button>
    {/if}
    <Button class="min-h-11" variant="outline" onclick={() => run('refresh')}>Refresh search</Button>
  {/if}
  {#if !status.pending}
    {#if status.generation}
      <details>
        <summary>Review search thresholds</summary>
        <p>Check these values against your own examples before confirming. A low threshold can cause distinct memories to be merged or rejected.</p>
        <div class="fields">
          {#each Object.entries(status.labels) as [key, label]}
            {#if status.managed?.includes(key)}
              <p>{label} · {status.limits[key]} (edit in Settings)</p>
            {:else}
              <label>{label}<input type="number" min="0" max="1" step="any" bind:value={status.limits[key]} /></label>
            {/if}
          {/each}
        </div>
        <Button class="min-h-11" onclick={() => run('confirm')}>Confirm thresholds</Button>
      </details>
    {/if}
    {#if status.previous}
      {#if status.back}
        <p>{status.resend} texts would go to {'address' in status.back ? status.back.address : 'OpenAI'}. Only new or changed texts and texts missing a vector are sent. The previous thresholds will apply again.</p>
        <Button class="h-auto min-h-11 max-w-full whitespace-normal rounded-xl px-3 py-2" variant="outline" onclick={() => run('back')}>Go back to {name(status.back)}</Button>
      {/if}
      <details>
        <summary>Remove previous vectors</summary>
        <p>This permanently removes the old vectors. Your memories and current search stay in place. This frees the second column for another change.</p>
        <Button class="min-h-11" variant="outline" onclick={() => run('remove')}>Permanently remove old vectors</Button>
      </details>
    {:else if available.length || status.environment}
      <details>
        <summary>Choose an embedding model</summary>
        <p>Use a saved server. The test sends two invented texts. Search settings save separately.</p>
        <div class="fields" oninput={() => { preview = undefined; message = ''; }}>
          <label>Search server
            <select bind:value={choice.server}>
              {#each available as s}<option value={s.name}>{s.name} · {s.address}</option>{/each}
              {#if status.environment}<option value="@environment">Embedding server from environment</option>{/if}
            </select>
          </label>
          <label>Embedding model<input bind:value={choice.model} /></label>
          <label>Input limit in tokens<input type="number" min="8" max="16000" bind:value={choice.limit} /></label>
          <p>Use the model’s own limit. Some servers silently cut long texts. Nous estimates three bytes per token, including the prefix, and shortens a text if the server rejects its length.</p>
          <label>Question prefix (optional)<input bind:value={choice.query_prefix} /></label>
          <label>Stored text prefix (optional)<input bind:value={choice.document_prefix} /></label>
        </div>
        <Button class="min-h-11" variant="outline" disabled={!choice.model.trim() || !choice.server} onclick={() => run('preview')}>Test and count texts</Button>
        {#if preview}
          <p>{name(preview.spec)} returned {preview.spec.width} numbers per vector. {preview.over} of {preview.total} texts exceed the input limit.</p>
          <p>Starting sends all {preview.total} stored texts, including private memories and mail, to {preview.spec.address}.
            Future questions and stored texts go there too. The server may charge for each request.</p>
          <p>Keep both servers online until the switch. If the old server fails, only text search works.
            Allow about {Math.ceil(preview.total * 12288 / 1048576)} MiB for vectors and temporary table growth, plus space for indexes and logs. The old index and tables grow until the next cleanup.</p>
          <p class="notice">After the switch, until you confirm the thresholds, {pause[0].toLowerCase() + pause.slice(1)}</p>
          <Button class="min-h-11" onclick={() => run('start')}>{preview.total ? 'Send texts and rebuild' : 'Use this model'}</Button>
        {/if}
      </details>
    {:else}
      <p>Save a server above to choose an embedding model.</p>
    {/if}
  {/if}
</fieldset>

<style>
  p {margin:.4rem 0; font-size:.9rem; line-height:1.55; color:var(--muted);}
  p:empty {margin:0;}
  fieldset {border:none; margin:0; padding:0; min-width:0;}
  summary {padding:.75rem 0; font-weight:600; cursor:pointer; min-height:2.75rem; text-decoration:underline; text-underline-offset:.25em;}
  .fields {display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,17rem),1fr)); gap:.75rem; margin:.75rem 0;}
  label {display:grid; gap:.35rem; font-size:.9rem; min-width:0; color:var(--text);}
  input, select {width:100%; min-width:0; min-height:2.75rem; padding:.5rem .625rem; color:var(--text); background:var(--surface); border:1px solid var(--field-border); border-radius:var(--radius-sm);}
  .notice {color:var(--text); background:color-mix(in srgb,var(--action) 10%,var(--surface)); padding:.75rem; border-radius:var(--card-radius);}
  progress {width:100%;}
</style>
