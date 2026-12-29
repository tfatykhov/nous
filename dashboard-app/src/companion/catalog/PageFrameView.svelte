<script module lang="ts">
  // Different copies of a card can be mounted in the feed and chat.
  let active = $state<symbol | null>(null);
</script>

<script lang="ts">
  import { onDestroy } from 'svelte';
  import { store, type A2uiComponent } from '../store.svelte';
  import { transport } from '../transport';
  import { connectPage, dataAge, pageLink, supportsPage, type PageStatus, type PageLink } from '../page';

  let { surfaceId, comp }: { surfaceId: string; comp: A2uiComponent } = $props();
  const owner = Symbol();
  const supported = supportsPage(navigator.userAgent);
  const surface = $derived(store.surfaces[surfaceId]);
  const title = $derived(surface?.title || 'Page');
  const meta = $derived(surface?.dataModel.meta as { live?: boolean } | undefined);
  const shell = $derived('/a2ui/pages/' + encodeURIComponent(surfaceId) + '/' + Number(comp.version) + '/shell');
  let status = $state<PageStatus>('loading');
  let full = $state(false);
  const minimum = $derived(Number(comp.minHeight) || 320);
  let height = $state(320);
  let error = $state('');
  let busy = $state(false);
  let reload = $state(0);
  let link = $state<PageLink | null>(null);
  const running = $derived(active === owner && (status === 'loading' || status === 'ready'));

  function open() {
    error = '';
    link = null;
    full = false;
    status = 'loading';
    active = owner;
  }

  function attach(frame: HTMLIFrameElement) {
    status = 'loading';
    error = '';
    height = minimum;
    link = null;
    const channel = connectPage(frame, {
      status: value => {
        if (value === 'stopped') error = '';
        status = value;
      },
      height: value => { if (!full) height = Math.max(minimum, value); },
      link: id => { if (!link) link = pageLink(comp.links, id); },
      error: message => error = message,
    });
    $effect(() => channel.update($state.snapshot(surface.dataModel)));
    return { destroy: channel.destroy };
  }

  async function control(close: boolean) {
    if (busy) return;
    error = store.justMoved();
    if (error) return;
    busy = true;
    try {
      const response = close
        ? await transport.postAction(surfaceId, 'app.close', comp.id, {})
        : await transport.callAgentFunction(surfaceId, 'app.refresh', {});
      if (!response.ok) error = response.message;
      else if (close) leave();
    } finally {
      busy = false;
    }
  }

  function leave() {
    if (active === owner) active = null;
  }
  onDestroy(leave);
</script>

<svelte:window onkeydown={(e) => {
  if (running && e.key === 'Escape') {
    if (link) link = null;
    else if (full) full = false;
    else leave();
  }
}} />

<section class="page" class:full={running && full} aria-label={title}>
  <header>
    <div>
      <span class="byline">Page made by Nous</span>
      <h2>{title}</h2>
      {#if running}<small>{dataAge(meta)}</small>{/if}
    </div>
    {#if running}
      <div class="controls">
        <button disabled={busy} onclick={() => meta?.live ? control(false) : reload++}>Refresh</button>
        <button onclick={() => full = !full}>{full ? 'Exit full screen' : 'Full screen'}</button>
        <button onclick={leave}>Hide</button>
        <button disabled={busy} onclick={() => control(true)}>Close</button>
      </div>
    {/if}
  </header>
  {#if !running}
    <p>{String(comp.summary ?? '')}</p>
    {#if !supported}
      <small>Open this in Chrome or Edge</small>
    {:else if active === owner && status === 'unavailable'}
      <small>This page is unavailable.</small>
    {:else if active === owner && status === 'stopped'}
      <p role="status">This page stopped responding</p>
      <button class="primary" onclick={open}>Reload</button>
    {:else}
      <button class="primary" onclick={open}>{active === owner && status === 'late' ? 'Try again' : 'Open'}</button>
    {/if}
  {:else}
    {#if status === 'loading'}<small role="status">Opening page…</small>{/if}
    {#if link}
      <div class="confirm" role="group" aria-label="Open this link?">
        <strong>Open this link?</strong>
        <p>{link.url}</p>
        <button onclick={() => link = null}>Cancel</button>
        <a href={link.url} target="_blank" rel="noopener noreferrer" onclick={() => link = null}>Open link</a>
      </div>
    {/if}
    {#key shell + ":" + reload}
      <!-- The scriptless shell serves the inner opaque frame. Only the shell can use its own origin. -->
      <iframe title={title} src={shell} use:attach referrerpolicy="no-referrer"
        sandbox="allow-scripts allow-same-origin" style:height={height + 'px'}></iframe>
    {/key}
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
</section>

<style>
  .page { display: flex; flex-direction: column; gap: 14px; align-items: flex-start; min-width: 0; overflow-wrap: anywhere; }
  header { display: flex; width: 100%; gap: 12px; align-items: center; justify-content: space-between; flex-wrap: wrap; }
  .byline, small { color: var(--muted); font-size: 0.82rem; }
  h2 { margin: 4px 0; font-size: 1.2rem; line-height: 1.2; }
  p { margin: 0; }
  .controls { display: flex; flex-wrap: wrap; gap: 6px; }
  button, a { font: inherit; font-size: 0.88rem; font-weight: 600; border: 1px solid var(--border); background: var(--surface); color: var(--text); border-radius: var(--ctl-radius); padding: 10px 14px; cursor: pointer; }
  button:hover { background: var(--surface-hover); }
  button.primary, a { background: var(--accent); border-color: var(--accent); color: var(--surface); }
  @media (max-width: 480px) {
    .controls { gap: 4px; }
    .controls button { font-size: 0.8rem; padding: 10px 9px; min-height: 42px; }
  }
  .confirm { padding: 14px; width: 100%; background: var(--bg); border-radius: var(--radius-md); }
  .confirm p { margin: 8px 0 14px; }
  .confirm a { margin-left: 8px; }
  iframe { width: 100%; border: 0; display: block; }
  .full { position: fixed; inset: 0; z-index: 100; padding: max(14px, env(safe-area-inset-top)) 14px max(14px, env(safe-area-inset-bottom)); background: var(--surface); overflow: auto; }
  .full iframe { flex: 1; min-height: 120px; }
</style>
