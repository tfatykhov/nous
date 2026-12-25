<script lang="ts">
  import { onDestroy, tick, untrack } from 'svelte';
  import Text from './catalog/Text.svelte';
  import ChatChart from './ChatChart.svelte';
  import ChatFile, { type FilePart } from './ChatFile.svelte';
  import { chat, type Report, type UpdateGroup, type UpdateItem } from './talk.svelte';

  type Row = UpdateItem & { attention: boolean };
  let { id, wide, listReady }: { id?: number; wide: boolean; listReady: boolean } = $props();
  let items = $state<Row[]>([]);
  let report = $state<Report>();
  let more = $state(false);
  let loading = $state(true);
  let failed = $state(false);
  let detailFailed = $state(false);
  let totalUnread = $state(0);
  let readFailed = $state<number | 'all'>();
  let index = $state<HTMLElement>();
  let reader = $state<HTMLElement>();
  let saving = $state(false);
  let markedAll = $state(false);
  let retry = $state(0);
  let heading = $state<HTMLElement>();
  let listHeading = $state<HTMLElement>();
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

  const groups = [[undefined, 'All'], ['checks', 'Checks'], ['tasks', 'Tasks'], ['goals', 'Goals']] as const;
  const group = $derived(chat.updateGroup);
  const denied = $derived(chat.status === 'signin' || chat.status === 'off');
  const showList = $derived(wide || id == null);
  const sections = $derived.by(() => {
    const result = new Map<string, Row[]>([['Needs a look', []]]);
    for (const row of items) {
      const name = row.attention ? 'Needs a look' : day(row.created_at);
      if (!result.has(name)) result.set(name, []);
      result.get(name)!.push(row);
    }
    if (!result.get('Needs a look')!.length) result.delete('Needs a look');
    return result;
  });

  let listed: UpdateGroup | undefined;
  const cannotMark = $derived(!group && failed && !items.length);
  $effect(() => {
    if (denied) {
      controller?.abort();
      items = [];
      totalUnread = 0;
      markedAll = false;
      return;
    }
    // On a direct visit, the first chat check supplies the starting revision.
    if (!showList || !listReady) return;
    // A visible list follows arrivals and reads, including beside an open report.
    void chat.updatesRev;
    void group;
    untrack(() => void load());
  });
  $effect(() => {
    // A file of background work can arrive while its report is open.
    void chat.updatesRev;
    const request = new AbortController();
    untrack(() => void refresh(request.signal));
    return () => request.abort();
  });
  onDestroy(() => controller?.abort());

  async function load(older = false) {
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    if (listed !== group) {
      items = [];
      more = false;
      listed = group;
      markedAll = false;
      index?.scrollTo?.(0, 0);
    }
    loading = true;
    failed = false;
    try {
      const rows = older ? [...items] : [];
      // Marking a report read must not move its row while the reader is open.
      const attentionById = wide && id != null && !older ? new Map(items.map(row => [row.id, row.attention])) : undefined;
      // An arrival can push the selected report past a page boundary.
      const selected = id != null && attentionById?.has(id) ? id : undefined;
      do {
        const page = await chat.updates(rows.at(-1)?.id, signal, group);
        if (signal.aborted) return;
        // Older servers ignore the filter and omit the group.
        const incoming = group ? page.updates.filter(row => row.group === group) : page.updates;
        more = page.more && incoming.length > 0;
        totalUnread = page.unread;
        if (totalUnread) markedAll = false;
        for (const row of incoming) {
          const attention = attentionById?.get(row.id) ??
            ((row.needs_look ?? row.kind === 'warning') && (!row.read_at || day(row.created_at) === 'Today'));
          rows.push({ ...row, attention });
        }
      } while (more && (rows.length < items.length || (selected != null && rows.at(-1)!.id > selected)));
      // A deep link may finish marking the report before the first list request returns.
      const opened = rows.find(row => row.id === report?.id);
      if (opened && report?.read_at) opened.read_at = report.read_at;
      items = rows;
    } catch {
      if (!signal.aborted) failed = true;
    } finally {
      if (!signal.aborted) loading = false;
    }
  }

  let previous: number | undefined;
  $effect(() => {
    const key = id;
    void retry;
    report = undefined;
    detailFailed = false;
    readFailed = undefined;
    if (denied) return;
    const request = new AbortController();
    const last = previous;
    previous = key;
    if (key != null) {
      untrack(() => void open(key, request.signal));
    } else if (last != null) {
      void tick().then(() => {
        if (!request.signal.aborted) {
          const row = index?.querySelector<HTMLElement>('[href="#/updates/' + last + '"]');
          (row ?? index?.querySelector<HTMLElement>('[aria-pressed=true]'))?.focus({ preventScroll: true });
        }
      });
    }
    return () => request.abort();
  });

  async function open(key: number, signal: AbortSignal) {
    try {
      const detail = await chat.report(key, signal);
      if (signal.aborted) return;
      report = detail;
      if (!detail.read_at) void mark(key);
      await tick();
      if (signal.aborted) return;
      reader?.scrollTo?.(0, 0);
      heading?.focus({ preventScroll: true });
    } catch {
      if (!signal.aborted) detailFailed = true;
    }
  }

  async function refresh(signal: AbortSignal) {
    const key = report?.id;
    if (key == null) return;
    try {
      const detail = await chat.report(key, signal);
      if (signal.aborted || report?.id !== key || detail.parts.length === report.parts.length) return;
      report = detail;
      if (!detail.read_at) void mark(key);
    } catch {
      // The open report stays as it is.
    }
  }

  async function mark(single?: number) {
    saving = true;
    markedAll = false;
    readFailed = undefined;
    try {
      const key = single ?? items[0]?.id;
      if (key == null) {
        readFailed = 'all';
        return;
      }
      await chat.markRead(single ? { ids: [key] } : { up_to: key });
      totalUnread = chat.unread;
      if (single == null && !group) {
        markedAll = true;
        listHeading?.focus({ preventScroll: true });
      }
      if (report && (single ? report.id === key : report.id <= key)) report.read_at ??= new Date().toISOString();
      for (const item of items) {
        if (single ? item.id === key : item.id <= key) item.read_at ??= new Date().toISOString();
      }
    } catch {
      readFailed = single ?? 'all';
    } finally {
      saving = false;
    }
  }

  function choose(value?: UpdateGroup) {
    if (value === group) return;
    chat.updateGroup = value;
    if (id != null) location.hash = '#/updates';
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
  {:else}
    <div class="index" bind:this={index} hidden={!showList}>
      <div class="actions">
        <h1 tabindex="-1" bind:this={listHeading}>Updates</h1>
        <span role="status">{markedAll ? 'Updates marked as read.' : ''}</span>
        {#if !group && (items.some(item => !item.read_at) || totalUnread || chat.unread)}
          <button disabled={saving || cannotMark || (loading && !items.length)} onclick={() => mark()}>Mark all as read</button>
        {/if}
      </div>
      <div class="filters" role="group" aria-label="Show updates">
        {#each groups as [value, label]}
          <button aria-pressed={group === value} onclick={() => choose(value)}>{label}</button>
        {/each}
      </div>
      {#if !group && readFailed === 'all'}
        <p role="alert">Could not mark as read. <button onclick={() => mark()}>Try again.</button></p>
      {/if}
      {#if !loading && !failed && items.length === 0}
        <p role="status">{group ? 'No updates in this group.' : 'Nothing yet. Reports from background work appear here.'}</p>
      {/if}
      {#each sections as [label, rows] (label)}
        <h2>{label}</h2>
        <div class="rows">
          {#each rows as item (item.id)}
            <a class="entry" href={'#/updates/' + item.id} class:new={!item.read_at} aria-current={id === item.id ? 'true' : undefined}>
              <span class="title" dir="auto">{item.title}</span>
              {@render metadata(item)}
              <span class="preview" dir="auto">{item.preview}</span>
            </a>
          {/each}
        </div>
      {/each}
      {#if failed}
        <p role="alert">
          Could not load updates.
          {#if cannotMark && (totalUnread || chat.unread)}Load the list before marking all as read.{/if}
          <button onclick={() => load()}>Try again.</button>
        </p>
      {:else if loading}
        <p role="status">Loading updates.</p>
      {:else if more}
        <button class="older" onclick={() => load(true)}>Load older updates</button>
      {/if}
    </div>
    {#if id != null}
      <div class="reader" bind:this={reader}>
        <div class="actions">
          {#if !wide}<a href="#/updates">Back to updates</a>{/if}
          {#if report}<button class="ask" onclick={() => ask(report!)}>Ask about this</button>{/if}
        </div>
        {#if readFailed === id}
          <p role="alert">Could not mark as read. <button onclick={() => mark(id)}>Try again.</button></p>
        {/if}
        {#if detailFailed}
          <p role="alert">Could not load this update. <button onclick={() => retry++}>Try again.</button></p>
        {:else if report}
          <article>
            <h1 tabindex="-1" bind:this={heading} dir="auto">{report.title}</h1>
            {@render metadata(report, true)}
            {#each report.parts as part, i}
              {#if part.type === 'chart' && part.chart}
                <ChatChart chart={part.chart} />
              {:else if part.type === 'image' || part.type === 'video' || part.type === 'file'}
                <div class="attached"><ChatFile file={part as FilePart} /></div>
              {:else}
                <Text surfaceId="" tables comp={{ id: 'update-' + report.id + '-' + i, component: 'Text', text: part.text ?? '' }} />
              {/if}
            {/each}
          </article>
        {:else}
          <p role="status">Loading update.</p>
        {/if}
      </div>
    {:else if wide}
      <p class="prompt">Choose an update to read it here.</p>
    {/if}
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
    overflow-wrap: anywhere;
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    flex: 1;
    min-height: 15rem;
  }
  .index, .reader {
    min-width: 0;
    overflow: auto;
    scrollbar-width: thin;
    overscroll-behavior: contain;
    padding: 0 0.375rem calc(2rem + env(safe-area-inset-bottom));
  }
  .reader { overflow-anchor: none; }
  .prompt {
    margin: 3rem 1rem;
    color: var(--muted);
    text-align: center;
  }
  .filters {
    display: flex;
    flex-wrap: wrap;
    gap: 0.25rem;
    margin-block: 0.5rem 1rem;
  }
  .filters button {
    padding-inline: 0.75rem;
    border-radius: var(--ctl-radius);
    color: var(--text);
  }
  .filters button[aria-pressed=true], .entry[aria-current] {
    background: var(--mine, var(--accent-glow));
    box-shadow: var(--tab-active-shadow);
    color: var(--text);
  }
  .entry[aria-current] .details { color: var(--text); }
  .rows {
    background: var(--surface);
    border-radius: var(--radius);
    box-shadow: var(--card-shadow);
    overflow: hidden;
  }
  .entry:first-child { border-top-left-radius: inherit; border-top-right-radius: inherit; }
  .entry:last-child { border-bottom-left-radius: inherit; border-bottom-right-radius: inherit; }
  .entry + .entry { border-top: 1px solid var(--border); }
  .entry:not([aria-current]):hover, .filters button[aria-pressed=false]:hover { background: var(--surface-hover); }
  @media (min-width: 900px) {
    .updates { grid-template-columns: minmax(0, 36%) minmax(0, 1fr); }
    .index { border-right: 1px solid var(--border); padding-right: 1rem; }
    .reader { padding-inline: 1.5rem; }
    .reader .actions { justify-content: flex-end; }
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
  .actions [role=status] { font-size: 0.875rem; color: var(--muted); }
  .actions [role=status]:empty { position: absolute; }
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
    gap: 0.25rem;
    padding: 0.75rem 1rem;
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
  .entry:focus-visible { outline-offset: -3px; }
  article {
    max-width: 68ch;
    margin: 1rem auto 0;
    line-height: 1.55;
  }
  article .details { margin: 0.5rem 0 1.25rem; }
  article :global(.md h2), article :global(.md h3) { margin-top: 1.25rem; }
  article :global(.md), .attached { margin-block: 1rem; }
  article :global(:is(ul, ol)) { padding-left: 1.4rem; }
  article :global(ul) { list-style: disc; }
</style>
