<script lang="ts">
  import { tick, untrack } from 'svelte';
  import Text from './catalog/Text.svelte';
  import ChatChart from './ChatChart.svelte';
  import { chat, type Report, type UpdateItem } from './talk.svelte';

  let { id }: { id?: number } = $props();
  let items = $state<UpdateItem[]>([]);
  let report = $state<Report>();
  let more = $state(false);
  let loading = $state(true);
  let failed = $state(false);
  let readFailed = $state(false);
  let saving = $state(false);
  let retry = $state(0);
  let heading = $state<HTMLElement>();
  let controller: AbortController;

  const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
  const date = new Intl.DateTimeFormat(undefined, { dateStyle: 'long' });
  function day(at: string) {
    const then = new Date(at);
    const now = new Date();
    if (then.toDateString() === now.toDateString()) return 'Today';
    now.setDate(now.getDate() - 1);
    return then.toDateString() === now.toDateString() ? 'Yesterday' : date.format(then);
  }

  const selected = $derived(id);
  const denied = $derived(chat.status === 'signin' || chat.status === 'off');

  // A new chat revision for Updates refreshes only the list. Streaming text never triggers a feed request.
  $effect(() => {
    const key = selected;
    void retry;
    if (key == null) void chat.updatesRev;
    const request = new AbortController();
    controller = request;
    const signal = request.signal;
    if (denied) {
      items = [];
      report = undefined;
      return;
    }
    untrack(() => void load(key, signal));
    return () => request.abort();
  });

  async function load(key: number | undefined, signal: AbortSignal, older = false) {
    loading = true;
    failed = false;
    readFailed = false;
    if (report?.id !== key) report = undefined;
    try {
      if (key != null) {
        const detail = await chat.report(key, signal);
        if (signal.aborted) return;
        report = detail;
        if (!detail.read_at) void mark(key, true);
        await tick();
        if (signal.aborted) return;
        heading?.focus({ preventScroll: true });
        heading?.scrollIntoView?.({ block: 'start' });
      } else {
        const loaded = older ? [...items] : [];
        // Refresh as many rows as the owner loaded, including changes made on another device.
        do {
          const page = await chat.updates(loaded.at(-1)?.id, signal);
          if (signal.aborted) return;
          loaded.push(...page.updates);
          more = page.more;
          if (!more || !page.updates.length) break;
        } while (loaded.length < items.length);
        items = loaded;
      }
    } catch {
      if (!signal.aborted) failed = true;
    } finally {
      if (!signal.aborted) loading = false;
    }
  }

  async function mark(key: number, single = false) {
    saving = true;
    readFailed = false;
    try {
      await chat.markRead(single ? { ids: [key] } : { up_to: key });
      for (const item of items) {
        if (single ? item.id === key : item.id <= key) item.read_at ??= new Date().toISOString();
      }
    } catch {
      readFailed = true;
    } finally {
      saving = false;
    }
  }

  function ask(item: Report) {
    chat.about = { id: item.id, title: item.title };
    location.hash = '#/chat';
    document.getElementById('chat-field')?.focus();
  }
</script>

{#snippet metadata(item: UpdateItem, full = false)}
  <span class="details">
    <span>{item.source}</span>
    <time datetime={item.created_at}>{full ? day(item.created_at) + ', ' : ''}{clock.format(new Date(item.created_at))}</time>
    {#if item.kind === 'warning'}<strong class="warning">Warning</strong>{/if}
    {#if !full && !item.read_at}<strong class="unread">Unread</strong>{/if}
  </span>
{/snippet}

<section class="updates" aria-label="Updates">
  {#if chat.status === 'signin'}
    <p role="status">Sign in again to read updates.</p>
  {:else if chat.status === 'off'}
    <p role="status">Turn on chat to read updates.</p>
  {:else if id != null}
    <div class="actions">
      <a href="#/updates">All updates</a>
      {#if report}<button class="ask" onclick={() => ask(report!)}>Ask about this</button>{/if}
    </div>
    {#if report}
      <article>
        <h1 tabindex="-1" bind:this={heading} dir="auto">{report.title}</h1>
        {@render metadata(report, true)}
        {#each report.parts as part, i}
          {#if part.type === 'chart' && part.chart}
            <ChatChart chart={part.chart} />
          {:else}
            <Text surfaceId="" tables comp={{ id: 'update-' + report.id + '-' + i, component: 'Text', text: part.text ?? '' }} />
          {/if}
        {/each}
      </article>
    {/if}
  {:else}
    <div class="actions">
      <h1>Updates</h1>
      {#if items.some((item) => !item.read_at) || (items.length && chat.unread)}
        <button disabled={saving} onclick={() => mark(items[0].id)}>Mark all as read</button>
      {/if}
    </div>
    {#if !loading && !failed && items.length === 0}
      <p role="status">Nothing yet. Reports from background work appear here.</p>
    {/if}
    {#each items as item, i (item.id)}
      {#if !i || day(items[i - 1].created_at) !== day(item.created_at)}
        <h2>{day(item.created_at)}</h2>
      {/if}
      <a class="entry" href={'#/updates/' + item.id} class:new={!item.read_at}>
        <span class="title" dir="auto">{item.title}</span>
        {@render metadata(item)}
        <span class="preview" dir="auto">{item.preview}</span>
      </a>
    {/each}
    {#if more && !failed}
      <button class="older" disabled={loading} onclick={() => load(undefined, controller.signal, true)}>Load older updates</button>
    {/if}
  {/if}
  {#if failed}
    <p role="alert">Could not load updates. <button onclick={() => retry++}>Try again.</button></p>
  {:else if readFailed}
    <p role="alert">Could not mark as read. <button onclick={() => mark(id ?? items[0].id, id != null)}>Try again.</button></p>
  {:else if loading && !report && (id != null || !items.length)}
    <p role="status">Loading updates.</p>
  {/if}
</section>

<style>
  :global([data-theme='nous-dark']) .updates {
    --muted: var(--soft);
    --tap-min: 44px;
    --accent: color-mix(in srgb, var(--series-1), var(--text) 25%);
    --on-accent: var(--bg);
  }
  .updates {
    color: var(--text);
    max-width: 68ch;
    margin: 0 auto;
    overflow-wrap: anywhere;
    padding-bottom: env(safe-area-inset-bottom);
  }
  .actions, .details {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.25rem 0.75rem;
  }
  .actions {
    justify-content: space-between;
    min-height: var(--tap-min);
  }
  h1, h2 {
    margin: 0;
    color: var(--text);
    line-height: 1.25;
    text-wrap: balance;
  }
  h1 {
    font-size: 1.5rem;
    letter-spacing: -0.02em;
    scroll-margin-top: calc(var(--bar-h, 3.5rem) + 4.5rem);
  }
  h2 {
    font-size: 0.9375rem;
    margin: 1.75rem 0 0.25rem;
    color: var(--muted);
  }
  h2:first-of-type { margin-top: 0.875rem; }
  .entry {
    display: grid;
    gap: 0.375rem;
    padding: 1rem 0;
    border-bottom: 1px solid var(--border);
    color: inherit;
    text-decoration: none;
  }
  .title {
    font-size: 1.0625rem;
    font-weight: 500;
    line-height: 1.35;
  }
  .new .title { font-weight: 700; }
  .details {
    font-size: 0.8125rem;
    line-height: 1.5;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }
  .warning { color: var(--crit); }
  .unread { color: var(--accent); }
  .preview {
    display: -webkit-box;
    line-clamp: 2;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
    font-size: 0.9375rem;
    line-height: 1.5;
    color: var(--soft);
  }
  button, .actions a {
    display: inline-flex;
    align-items: center;
    min-height: var(--tap-min);
    padding: 0;
    font: inherit;
    font-weight: 600;
    font-size: 0.9rem;
    color: var(--accent);
    background: none;
    border: 0;
    text-decoration: none;
    cursor: pointer;
  }
  .older { margin-top: 1rem; }
  .ask {
    background: var(--accent);
    color: var(--on-accent);
    border-radius: var(--ctl-radius);
    padding: 0 1rem;
  }
  .ask:hover { text-decoration: underline; text-underline-offset: 0.2em; }
  h1:focus { outline: none; }
  .entry:hover .title, .actions a:hover, button:not(.ask):hover {
    text-decoration: underline;
    text-underline-offset: 0.2em;
  }
  button:disabled { color: var(--muted); cursor: default; }
  a:focus-visible, button:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 3px;
  }
  article {
    margin-top: 1rem;
    line-height: 1.55;
  }
  article .details { margin: 0.5rem 0 1.25rem; }
  article :global(.md h2), article :global(.md h3) { margin-top: 1.25rem; }
  article :global(.md) { margin-block: 1rem; }
  article :global(:is(ul, ol)) { padding-left: 1.4rem; }
  article :global(ul) { list-style: disc; }
</style>
