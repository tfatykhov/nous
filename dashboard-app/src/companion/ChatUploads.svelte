<script module lang="ts">
  import type { FilePart } from './ChatFile.svelte';

  export interface Upload {
    file: File;
    controller: AbortController;
    percent: number;
    error: string;
    saved?: FilePart;
  }

  export const MAX_FILES = 5;
</script>

<script lang="ts">
  import { chat } from './talk.svelte';
  import { fileInfo } from './ChatFile.svelte';

  let { uploads = $bindable(), note = $bindable(), field }: {
    uploads: Upload[];
    note: string;
    field: HTMLTextAreaElement | null;
  } = $props();
  let picker = $state<HTMLInputElement>();

  export function choose() {
    picker?.click();
  }

  async function upload(item: Upload) {
    item.error = '';
    item.percent = 0;
    try {
      const draft = uploads.flatMap((u) => u.saved ? [u.saved.id] : []);
      item.saved = await chat.upload(item.file, item.controller.signal, (percent) => item.percent = percent, draft);
    } catch (err) {
      item.error = (err as Error).message || 'The upload did not finish.';
    }
  }

  function add(files: FileList | null) {
    if (!files?.length || chat.status === 'signin' || chat.status === 'off') return;
    note = '';
    for (const file of Array.from(files)) {
      if (uploads.length === MAX_FILES) {
        note = 'Attach up to five files per message.';
        break;
      }
      uploads.push({ file, controller: new AbortController(), percent: 0, error: '' });
      void upload(uploads.at(-1)!);
    }
    field?.focus();
  }

  function remove(item: Upload) {
    item.controller.abort();
    uploads = uploads.filter((u) => u !== item);
    note = '';
    field?.focus();
  }

  function drag(e: DragEvent) {
    if (!e.dataTransfer?.types.includes('Files')) return;
    e.preventDefault();
    if (e.type === 'drop') add(e.dataTransfer.files);
  }

  function paste(e: ClipboardEvent) {
    // Spreadsheets often include a picture alongside the copied cells.
    if (!e.clipboardData?.files.length || e.clipboardData.types?.includes('text/plain')) return;
    e.preventDefault();
    add(e.clipboardData.files);
  }
</script>

<svelte:window ondragover={drag} ondrop={drag} onpaste={paste} />

{#if uploads.length}
  <ul class="uploads" aria-label="Attachments">
    {#each uploads as item (item)}
      <li>
        <div class="info">
          <bdi title={item.file.name}>{item.file.name}</bdi>
          <span>{fileInfo(item.saved ?? { size: item.file.size, media_type: item.file.type })}</span>
          {#if item.error}
            <span class="bad" role="alert">{item.error}</span>
          {:else if !item.saved}
            <progress aria-label={'Uploading ' + item.file.name} max="100" value={item.percent}></progress>
          {:else}
            <span class="ready" role="status">Ready</span>
          {/if}
        </div>
        {#if item.error}
          <button class="link" onclick={() => upload(item)}>Try again</button>
        {/if}
        <button class="link" onclick={() => remove(item)}>Remove</button>
      </li>
    {/each}
  </ul>
{/if}
<input type="file" bind:this={picker} hidden multiple
  accept="image/jpeg,image/png,image/gif,image/webp,application/pdf,text/*,.py,.js,.ts,.jsx,.tsx,.html,.css,.c,.cpp,.h,.java,.go,.rs,.rb,.php,.sh,.sql,.yaml,.yml,.toml,.json,.csv,.tsv,.xml,.txt,.md,.rst,.log,.env,.ini,.cfg"
  onchange={(e) => { add(e.currentTarget.files); e.currentTarget.value = ''; }}
/>

<style>
  .uploads {
    margin: 0;
    padding: 0;
    max-height: min(32dvh, 18rem);
    overflow-y: auto;
    list-style: none;
    font-size: 0.875rem;
  }
  .uploads li {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.25rem 0.5rem;
    padding: 0.25rem 0.5rem;
    background: var(--surface);
    border-radius: var(--radius-sm);
  }
  .uploads li + li { margin-top: 0.25rem; }
  .info {
    flex: 1 1 7rem;
    min-width: 0;
    color: var(--muted);
    line-height: 1.45;
    font-size: 0.8125rem;
    overflow-wrap: anywhere;
  }
  .info bdi {
    display: block;
    font-size: 0.875rem;
    font-weight: 600;
    color: var(--text);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .info progress {
    display: block;
    margin-top: 0.125rem;
    width: 100%;
    height: 0.375rem;
    accent-color: var(--accent);
  }
  .info .bad { display: block; color: var(--crit); font-weight: 600; }
  .ready { margin-left: 0.5rem; }
  .link:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  .link {
    font: inherit;
    font-weight: 600;
    color: var(--accent);
    background: none;
    border: 0;
    padding: 0 0.25rem;
    min-height: var(--tap-min);
    text-decoration: underline;
    text-underline-offset: 2px;
    cursor: pointer;
  }
</style>
