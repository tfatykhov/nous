<script module lang="ts">
  import { chat, type Part } from './talk.svelte';

  export interface FilePart extends Part {
    type: 'file' | 'image' | 'video';
    id: string;
    name: string;
    size: number;
    media_type: string;
    width: number | null;
    height: number | null;
    caption?: string | null;
    preview?: boolean;
    seconds?: number;
  }

  export function fileInfo(file: Pick<FilePart, 'size' | 'media_type'>) {
    const kinds: Record<string, string> = {
      'image/png': 'PNG', 'image/jpeg': 'JPEG', 'image/webp': 'WebP', 'image/gif': 'GIF', 'application/pdf': 'PDF',
      'text/plain': 'Text', 'video/mp4': 'MP4', 'video/webm': 'WebM',
    };
    const n = file.size;
    const size = n < 1000 ? n + (n === 1 ? ' byte' : ' bytes') :
      n < 1000000 ? Number((n / 1000).toFixed(1)) + ' KB' : Number((n / 1000000).toFixed(1)) + ' MB';
    return (kinds[file.media_type] ?? 'File') + ', ' + size;
  }
</script>

<script lang="ts">
  import { tick } from 'svelte';
  import IconView from './catalog/IconView.svelte';

  let { file }: { file: FilePart } = $props();
  const url = $derived('/conversation/files/' + encodeURIComponent(file.id));
  const description = $derived(file.caption || file.name);
  const letters = $derived([...file.name]);
  const duration = $derived.by(() => {
    if (!file.seconds) return;
    const minutes = Math.floor(file.seconds / 60);
    const seconds = file.seconds % 60;
    const words = [minutes && minutes + (minutes === 1 ? ' minute' : ' minutes'),
      seconds && seconds + (seconds === 1 ? ' second' : ' seconds')].filter(Boolean).join(' ');
    return { clock: minutes + ':' + String(seconds).padStart(2, '0'), words };
  });
  const label = $derived(description + (duration ? ', ' + duration.words : ''));
  let video = $state<HTMLVideoElement>();
  let started = $state(false);

  async function play() {
    if (!video) return;
    started = true;
    // Keep the native controls available if the browser declines scripted playback.
    video.play().catch(() => {});
    await tick();
    video?.focus();
  }

  let dialog = $state<HTMLDialogElement>();
  let opener = $state<HTMLButtonElement>();
  let failed = $state(false);
  let gone = $state(false);
  let attempt = $state(0);
  let open = $state(false);
  const source = $derived(url + (attempt ? '?retry=' + attempt : ''));

  // A media error can also mean a lost connection. Only a 404 establishes that the copy is gone.
  $effect(() => {
    if (file.type !== 'file' && !failed) return;
    const controller = new AbortController();
    chat.fileStatus(file.id, controller.signal)
      .then((status) => { if (!controller.signal.aborted && status === 404) gone = true; })
      .catch(() => {});
    return () => controller.abort();
  });
</script>

{#snippet save()}
  <a class="action" href={url + '?download=1'} download={file.name}>Save</a>
{/snippet}

{#if gone}
  <p class="notice">No longer kept</p>
{:else if file.type === 'video'}
  <figure>
    {#if failed}
      <p class="notice" role="status">This video cannot be played here.</p>
    {:else}
      <div class="player" style:width={file.preview && file.width && file.height
        ? 320 * file.width / file.height + 'px' : undefined}>
        <!-- The reply supplies a description, without a timed captions track. -->
        <!-- svelte-ignore a11y_media_has_caption -->
        <video bind:this={video} src={url} controls={!file.preview || started} playsinline
          poster={file.preview ? url + '?preview=1' : undefined}
          preload={file.preview ? 'none' : 'metadata'} aria-label={label}
          style:aspect-ratio={file.width && file.height ? file.width + ' / ' + file.height : '16 / 9'}
          onerror={() => failed = true}></video>
        {#if file.preview && !started}
          <button class="play" aria-label={'Play ' + label} onclick={play}>
            <span class="sign">
              <IconView surfaceId="" comp={{ id: 'play', component: 'Icon', name: { svgPath: 'M5 0 23 12 5 24Z' } }} />
            </span>
            {#if duration}<span class="time">{duration.clock}</span>{/if}
          </button>
        {/if}
      </div>
    {/if}
    <figcaption class="controls">
      <span>{description}</span>
      {@render save()}
    </figcaption>
  </figure>
{:else if file.type === 'image' && file.width && file.height}
  {#if failed}
    <div class="notice" role="status">
      This picture could not be loaded.
      <button class="action" onclick={() => { attempt++; failed = false; }}>Try again</button>
    </div>
  {:else}
    <figure>
      <button class="picture" bind:this={opener} onclick={() => { open = true; dialog?.showModal(); }} aria-haspopup="dialog"
        style:width={Math.min(file.width, 320 * file.width / file.height) + 'px'}>
        <img src={source} alt={description}
          width={file.width} height={file.height} onerror={() => failed = true} />
      </button>
      {#if file.caption}<figcaption>{file.caption}</figcaption>{/if}
    </figure>
    <dialog bind:this={dialog} aria-label={file.name} onclose={() => { open = false; opener?.focus({ preventScroll: true }); }}
      onclick={(event) => { if (event.target === dialog) dialog?.close(); }}>
      {#if open}<img src={source} alt={description} />{/if}
      <div class="controls">
        <span>{file.name}</span>
        {@render save()}
        <button class="action" onclick={() => dialog?.close()}>Close</button>
      </div>
    </dialog>
  {/if}
{:else}
  <div class="file">
    <div class="details">
      <div class="name" title={file.name}>
        <span>{letters.slice(0, -12).join('')}</span><span>{letters.slice(-12).join('')}</span>
      </div>
      <div class="meta">{fileInfo(file)}</div>
    </div>
    {@render save()}
  </div>
{/if}

<style>
  figure, .notice { margin: 0; }
  .player { position: relative; max-width: 100%; }
  .play {
    position: absolute;
    inset: 0;
    display: grid;
    place-items: center;
    background: transparent;
    padding: 0;
    border: 0;
    border-radius: var(--radius-md);
    color: var(--surface);
    cursor: pointer;
  }
  .sign { display: grid; place-items: center; width: 48px; height: 48px; background: var(--text); border-radius: 50%; }
  .play:hover .sign { background: var(--muted); }
  .play:focus-visible { outline: 2px solid var(--text); outline-offset: 2px; }
  .play .time {
    position: absolute;
    right: 0.5rem;
    bottom: 0.5rem;
    background: var(--text);
    border-radius: var(--radius-sm);
    padding: 0.125rem 0.375rem;
    font-size: 0.875rem;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
  }
  video {
    display: block;
    width: 100%;
    max-height: 320px;
    border-radius: var(--radius-md);
    background: var(--video-bg);
    object-fit: contain;
  }
  .picture {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    place-items: center;
    max-width: 100%;
    min-width: 44px;
    min-height: 44px;
    padding: 0;
    background: none;
    border: none;
    cursor: zoom-in;
  }
  .picture img { display: block; max-width: 100%; max-height: 320px; height: auto; object-fit: contain; border-radius: var(--radius-md); }
  figcaption, .meta, .notice { color: var(--muted); font-size: 0.875rem; overflow-wrap: anywhere; }
  figcaption { margin-top: 0.375rem; }
  .file, .controls { display: flex; gap: 0.75rem; align-items: center; }
  .file { max-width: 100%; padding: 0.625rem 0; border-block: 1px solid var(--border); }
  .details, .controls span { min-width: 0; flex: 1; overflow-wrap: anywhere; }
  .name { display: flex; font-weight: 600; }
  .name span:first-child { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
  .name span:last-child { flex: none; max-width: 100%; }
  .action {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    box-sizing: border-box;
    min-height: 44px;
    min-width: 44px;
    padding: 0 1rem;
    color: var(--text);
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 999px;
    font: inherit;
    font-size: 0.875rem;
    font-weight: 600;
    text-decoration: none;
    cursor: pointer;
  }
  .action:hover { background: var(--nested-bg); }
  .picture:focus-visible, .action:focus-visible { outline: 2px solid var(--text); outline-offset: 2px; }
  dialog {
    padding: 1rem;
    margin: auto;
    border: 0;
    width: 100%;
    max-width: 100%;
    height: 100%;
    max-height: 100%;
    box-sizing: border-box;
    background: light-dark(var(--accent), var(--video-bg));
    color: light-dark(var(--on-accent), var(--text));
  }
  dialog[open] { display: grid; grid-template: minmax(0, 1fr) auto / minmax(0, 1fr); gap: 1rem; }
  dialog::backdrop { background: var(--scrim); }
  dialog img { place-self: center; max-width: 100%; max-height: 100%; }
  dialog .action:focus-visible { outline-color: light-dark(var(--on-accent), var(--text)); }
  .controls span { max-height: 25dvh; overflow: auto; font-size: 0.875rem; }
</style>
