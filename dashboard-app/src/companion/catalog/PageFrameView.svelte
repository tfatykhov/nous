<script module lang="ts">
  // Different copies of a card can be mounted in the feed and chat.
  let active = $state<symbol | null>(null);
</script>

<script lang="ts">
  import { onDestroy } from 'svelte';
  import { store, type A2uiComponent } from '../store.svelte';
  import { chat } from '../talk.svelte';
  import { transport } from '../transport';
  import { connectPage, dataAge, pageLink, supportsPage, type PageStatus, type PageLink, type Question } from '../page';

  let { surfaceId, comp }: { surfaceId: string; comp: A2uiComponent } = $props();
  const owner = Symbol();
  const supported = supportsPage(navigator.userAgent);
  const surface = $derived(store.surfaces[surfaceId]);
  const title = $derived(surface?.title || 'Page');
  const meta = $derived(surface?.dataModel.meta as { live?: boolean; composedAt?: string } | undefined);
  const shell = $derived('/a2ui/pages/' + encodeURIComponent(surfaceId) + '/' + Number(comp.version) + '/shell');
  let status = $state<PageStatus>('loading');
  let full = $state(false);
  const minimum = $derived(Number(comp.minHeight) || 320);
  let height = $state(320);
  let error = $state('');
  let busy = $state(false);
  let failed = $state(false);
  let checkedAt = $state('');
  let reads: ReturnType<typeof connectPage>['reads'];
  let reload = $state(0);
  let link = $state<PageLink | null>(null);
  let question = $state<Question | null>(null);
  let askLine = $state('');
  let canSend = $state(false);
  let more = $state(false);
  let lastPress = -Infinity;
  function rememberPress() { lastPress = performance.now(); }

  function present(dialog: HTMLDialogElement) {
    const text = dialog.querySelector('p')!;
    const current = question!;
    const key = crypto.randomUUID();
    history.pushState({ ...history.state, pageQuestion: key }, '');
    const back = () => current.decide(false);
    window.addEventListener('popstate', back);
    dialog.showModal();
    dialog.querySelector('button')!.focus();
    let timer: ReturnType<typeof setTimeout>;
    let frame = 0;
    function visible() {
      canSend = false;
      clearTimeout(timer);
      cancelAnimationFrame(frame);
      if (document.hidden) return;
      frame = requestAnimationFrame(() => {
        frame = requestAnimationFrame(() => timer = setTimeout(() => canSend = true, 700));
      });
    }
    const check = () => more = text.scrollTop + text.clientHeight < text.scrollHeight - 1;
    const resize = new ResizeObserver(check);
    resize.observe(text);
    text.addEventListener('scroll', check);
    document.addEventListener('visibilitychange', visible);
    check();
    visible();
    return { destroy() {
      clearTimeout(timer);
      cancelAnimationFrame(frame);
      resize.disconnect();
      text.removeEventListener('scroll', check);
      document.removeEventListener('visibilitychange', visible);
      window.removeEventListener('popstate', back);
      dialog.close();
      if (history.state?.pageQuestion === key) history.back();
    } };
  }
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
    failed = false;
    askLine = '';
    question = null;
    checkedAt = '';
    height = minimum;
    link = null;
    const channel = connectPage(frame, {
      asks: comp.asks === true ? {
        surface: surfaceId,
        version: Number(comp.version),
        lastPress: () => lastPress,
        available: () => chat.available && chat.status !== 'off' && chat.status !== 'signin',
        busy: () => !!link || chat.starting,
        online: () => store.connection === 'live' && chat.status !== 'offline',
        show: value => {
          question = value;
          if (!value) void Promise.resolve().then(() => frame.focus({ preventScroll: true }));
        },
        status: line => askLine = line,
      } : undefined,
      reads: {
        interval: Number(comp.refreshSeconds || 0) * 1000,
        composedAt: meta?.composedAt,
        queries: Array.isArray(comp.queries) ? comp.queries : [],
        call: (name, args, signal) => transport.callAgentFunction(surfaceId, name, args, signal),
        checked: (failure, at) => {
          failed = failure;
          if (at) checkedAt = at;
        },
      },
      status: value => {
        if (value === 'stopped') error = '';
        status = value;
      },
      height: value => { if (!full) height = Math.max(minimum, value); },
      link: id => { if (!link) link = pageLink(comp.links, id); },
      error: message => error = message,
    });
    reads = channel.reads;
    $effect(() => channel.reads?.connected(store.connection === 'live'));
    $effect(() => channel.update($state.snapshot(surface.dataModel)));
    return { destroy: channel.destroy };
  }

  async function control(close: boolean) {
    if (busy) return;
    error = store.justMoved();
    if (error) return;
    busy = true;
    const opening = reads;
    if (!close && askLine !== 'Nous is answering') askLine = '';
    if (!close) opening?.manual();
    try {
      const response = close
        ? await transport.postAction(surfaceId, 'app.close', comp.id, {})
        : await transport.callAgentFunction(surfaceId, 'app.refresh', {});
      if (!close) opening?.manual(response);
      if (opening !== reads) return;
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

<svelte:window onpointerdowncapture={rememberPress} onkeydowncapture={rememberPress} onkeydown={(e) => {
  if (running && e.key === 'Escape') {
    if (question) { e.preventDefault(); question.decide(false); }
    else if (link) link = null;
    else if (full) full = false;
    else leave();
  }
}} />

<section class="page" class:full={running && full} aria-label={title}>
  <header>
    <div>
      <span class="byline">Page made by Nous</span>
      <h2>{title}</h2>
      {#if running}
        <small>{comp.asks && (store.connection !== 'live' || chat.status === 'offline')
          ? 'Offline' : askLine || dataAge(meta, checkedAt, failed)}</small>
      {/if}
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
    {#if Array.isArray(comp.reads) && comp.reads.length}
      <small>Reads: {comp.reads.join('; ')}</small>
    {/if}
    {#if comp.asks === true}<small>Can ask Nous. You see each message before it is sent.</small>{/if}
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
    {#if question}
      <dialog use:present aria-label="Send this to Nous?" oncancel={e => { e.preventDefault(); question?.decide(false); }}>
        <h2>Send this to Nous?</h2>
        <small>Written by the page &ldquo;{title}&rdquo;. It goes into your chat.</small>
        <p dir="auto">{question.text}</p>
        <div class="actions">
          {#if more}<small>More below</small>{/if}
          <button onclick={() => question?.decide(false)}>Cancel</button>
          <button class="primary" disabled={!canSend} onclick={() => canSend && question?.decide(true)}>Send</button>
        </div>
      </dialog>
    {:else if link}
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
  dialog[open] {
    display: flex; flex-direction: column; gap: 12px; width: min(460px, calc(100% - 32px));
    max-height: calc(100dvh - 40px); box-sizing: border-box; padding: 20px; margin: auto;
    color: var(--text); background: var(--surface); border: var(--card-border); border-radius: var(--radius-md);
  }
  dialog::backdrop { background: color-mix(in srgb, var(--text) 40%, transparent); }
  dialog p { white-space: pre-wrap; overflow: auto; overflow-wrap: anywhere; padding: 12px; background: var(--bg);
    border-radius: var(--radius-sm); line-height: 1.5; }
  .actions { display: flex; align-items: center; gap: 8px; justify-content: flex-end; }
  .actions small { margin-right: auto; }
  .actions button:disabled { opacity: 0.5; cursor: default; }
  .confirm { padding: 14px; width: 100%; background: var(--bg); border-radius: var(--radius-md); }
  .confirm p { margin: 8px 0 14px; }
  .confirm a { margin-left: 8px; }
  iframe { width: 100%; border: 0; display: block; }
  .full { position: fixed; inset: 0; z-index: 100; padding: max(14px, env(safe-area-inset-top)) 14px max(14px, env(safe-area-inset-bottom)); background: var(--surface); overflow: auto; }
  .full iframe { flex: 1; min-height: 120px; }
</style>
