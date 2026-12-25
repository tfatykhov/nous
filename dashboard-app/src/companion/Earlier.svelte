<script lang="ts">
  import { onDestroy, tick, untrack, type Snippet } from 'svelte';
  import ChatCalendar from './ChatCalendar.svelte';
  import { dayKey, dayName, rangeName, type Range } from './dates';
  import { chat, type Conversation, type Message, type SearchHit } from './talk.svelte';

  let { session: path, thread }: { session: string; thread: Snippet<[Message[]]> } = $props();
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
  let filter = $state<Range>();
  let calendar = $state(false);
  let items = $state<Conversation[]>([]);
  let more = $state(false);
  let loading = $state(false);
  let failed = $state(false);
  let list = $state<HTMLElement>();
  let reader = $state<HTMLElement>();
  let next = $state<HTMLButtonElement>();
  let listRequest: AbortController;
  let messageRequest: AbortController;
  let messages = $state<Message[]>([]);
  let older = $state(false);
  let waiting = $state(false);
  let offline = $state(false);
  const session = $derived(path.split('/')[0]);
  const target = $derived(Number(path.split('/')[2]) || 0);
  const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
  const through = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'long' });
  const labels = { name: 'File: ', caption: 'Caption: ', title: 'Title: ', text: '' };
  let field: HTMLInputElement;
  let query = $state('');
  // Paging and retries belong to the submitted words while the owner edits the field.
  let terms = $state('');
  const searching = $derived(!!terms);
  let busy = $state(false);
  let searchFailed = $state(false);
  let tooLong = $state(false);
  let hits = $state<SearchHit[]>([]);
  let cursor = $state<number | null>();
  let scanned = $state('');
  let searchRequest: AbortController | undefined;
  let lastHit = $state(0);
  let place = 0;
  let moreHits = $state<HTMLButtonElement>();
  let marked: HTMLElement | undefined;
  let position = 0;
  const opened = $derived(hits.find(h => h.id === target && h.session === session));
  const outcome = $derived.by(() => {
    if (tooLong) return 'Use up to 120 characters.';
    if (!searching) return '';
    // The field may hold other words by now.
    const what = ' for "' + terms + '"';
    if (searchFailed) return 'Could not search' + what + '.';
    if (busy) return 'Searching…';
    if (hits.length) {
      const count = hits.length + (hits.length === 1 ? ' message' : ' messages');
      return count + (cursor ? ' found so far' : ' found') + what + '.';
    }
    return cursor ? 'Nothing found' + what + ' back to ' + scanned + '.' : 'No messages found' + what + '.';
  });

  onDestroy(() => searchRequest?.abort());

  function reset() {
    searchRequest?.abort();
    terms = '';
    tooLong = busy = false;
    searchFailed = false;
    scanned = '';
    hits = [];
    cursor = undefined;
    lastHit = place = 0;
    if (target) location.replace('#/chat/earlier');
  }

  function clear() {
    reset();
    query = '';
    field.focus();
  }

  function submit(event: SubmitEvent) {
    event.preventDefault();
    const nextTerms = query.trim().replace(/\s+/gu, ' ').normalize();
    if (!nextTerms) return clear();
    tooLong = [...nextTerms].length > 120;
    if (tooLong) return;
    reset();
    terms = nextTerms;
    calendar = false;
    void find();
  }

  function edited() {
    tooLong = false;
    if (searching && !field.value.trim()) reset();
  }

  async function find(continuing = false) {
    if (busy) return;
    const { signal } = searchRequest = new AbortController();
    busy = true;
    searchFailed = false;
    const firstNew = hits.length;
    const total = firstNew + 20;
    try {
      for (let i = 0; i < 4; i++) {
        const page = await chat.search(terms, cursor ?? undefined, total - hits.length, signal);
        if (signal.aborted) return;
        hits = [...hits, ...page.hits];
        cursor = page.before;
        if (page.scanned_to) scanned = through.format(new Date(page.scanned_to));
        if (!cursor || hits.length >= total) break;
      }
    } catch (err) {
      if (!signal.aborted && !chat.ended(err)) searchFailed = true;
    } finally {
      if (!signal.aborted) busy = false;
    }
    if (continuing && !signal.aborted) {
      await tick();
      if (signal.aborted || (document.activeElement !== document.body && document.activeElement !== moreHits)) return;
      const added = list?.querySelectorAll<HTMLAnchorElement>('.hit')[firstNew];
      (added ?? moreHits)?.focus();
    }
  }

  function unmark() {
    marked?.removeAttribute('data-found');
    marked = undefined;
  }

  function reveal(id: number) {
    // The shared thread renders one list item per message, including user attachments.
    const index = messages.findIndex(message => message.id === id);
    const item = reader?.querySelector('ol.list')?.children[index] as HTMLElement | undefined;
    if (!item || !reader) return;
    item.tabIndex = -1;
    item.setAttribute('data-found', '');
    marked = item;
    item.focus({ preventScroll: true });
    item.scrollIntoView?.({ block: 'center', behavior: 'instant' });
    position = reader.scrollTop;
  }

  function remember(hit: SearchHit) {
    lastHit = hit.id;
    place = list?.scrollTop ?? 0;
    if (target === hit.id) reveal(hit.id);
  }

  const selected = $derived(items.find(item => item.session === session));

  function recent(start: number, end = start): Range {
    const date = new Date();
    const offset = (days: number) => dayKey(new Date(date.getFullYear(), date.getMonth(), date.getDate() - days));
    return { from: offset(start), to: offset(end) };
  }

  function choose(days?: Range) {
    calendar = false;
    filter = days;
    list?.scrollTo?.(0, 0);
  }

  $effect(() => {
    void filter;
    const ctl = listRequest = new AbortController();
    items = [];
    more = false;
    untrack(() => void loadList());
    return () => ctl.abort();
  });

  async function loadList() {
    const { signal } = listRequest;
    loading = true;
    failed = false;
    const params = new URLSearchParams({ tz, ...filter });
    const last = items.at(-1);
    if (last) params.set('before', String(last.first));
    try {
      const page = await chat.earlier(params, signal);
      if (signal.aborted) return;
      items = [...items, ...page.conversations];
      more = page.more;
    } catch (err) {
      if (!signal.aborted && !chat.ended(err)) failed = true;
    } finally {
      if (!signal.aborted) loading = false;
    }
  }

  $effect(() => {
    if (!next || !list || loading || failed || typeof IntersectionObserver !== 'function') return;
    const observe = new IntersectionObserver(entries => {
      if (entries[0].isIntersecting && !loading && more && !failed) void loadList();
    }, { root: list, rootMargin: '160px' });
    observe.observe(next);
    return () => observe.disconnect();
  });

  let missing = $state(false);
  let current = $state(false);
  $effect(() => {
    const key = session;
    const id = target;
    const ctl = messageRequest = new AbortController();
    messages = [];
    missing = current = older = offline = false;
    unmark();
    if (key) untrack(() => void loadMessages(id));
    void tick().then(() => {
      if (ctl.signal.aborted) return;
      if (key) {
        if (marked) return;
        reader?.scrollTo?.(0, 0);
        reader?.focus({ preventScroll: true });
      } else if (list) {
        if (lastHit) list.scrollTop = place;
        const row = list.querySelector<HTMLElement>('[data-last]') ?? list.querySelector('a');
        if (document.activeElement !== field) row?.focus({ preventScroll: true });
      }
    });
    return () => ctl.abort();
  });

  async function loadMessages(id = 0) {
    const { signal } = messageRequest;
    waiting = true;
    offline = false;
    const height = reader?.scrollHeight ?? 0;
    const earlier = !!messages.length;
    try {
      do {
        const before = messages[0]?.id;
        const page = await chat.conversation(session, signal, before);
        if (signal.aborted) return;
        if (id && page.start) current = id >= page.start;
        messages = [...page.messages, ...messages];
        older = page.more && !!page.messages.length && (!before || messages[0].id < before);
      } while (id && older && messages[0].id > id);
      missing = !!id && !messages.some(m => m.id === id);
      waiting = false;
      await tick();
      if (signal.aborted) return;
      if (id) reveal(id);
      else if (earlier && reader) reader.scrollTop += reader.scrollHeight - height;
    } catch (err) {
      if (!signal.aborted && !chat.ended(err)) offline = true;
    } finally {
      if (!signal.aborted) waiting = false;
    }
  }

  let lastSession = $state('');
</script>

<div class="history" class:chosen={!!session}>
  <section class="index" bind:this={list} aria-label="Earlier conversations">
    <div class="heading">
      <h1>Earlier</h1>
      <a href="#/chat">Back to chat</a>
    </div>
    <form role="search" onsubmit={submit}>
      <input type="search" aria-label="Search messages" placeholder="Search messages" autocomplete="off"
        enterkeyhint="search" bind:this={field} bind:value={query} oninput={edited} />
      <button type="submit">Search</button>
      {#if query || searching}<button type="button" onclick={clear}>Clear</button>{/if}
    </form>
    <div role="status">{outcome}</div>
    {#if searching}
      {#each hits as hit (hit.id)}
        <a class="hit" href={'#/chat/earlier/' + encodeURIComponent(hit.session) + '/message/' + hit.id}
          aria-current={opened === hit ? 'page' : undefined} data-last={lastHit === hit.id || undefined}
          onclick={() => remember(hit)}>
          <span><time datetime={hit.at}>{dateTime.format(new Date(hit.at))}</time> · {hit.role === 'user' ? 'You' : 'Nous'}</span>
          {#if hit.current}<span>Current conversation</span>{/if}
          <div dir="auto">{labels[hit.field]}{hit.left}<strong>{hit.match}</strong>{hit.right}</div>
        </a>
      {/each}
      {#if searchFailed || cursor}
        <button bind:this={moreHits} aria-disabled={busy} onclick={() => find(true)}>
          {searchFailed ? 'Try again' : 'Show older'}
        </button>
      {/if}
    {:else}
      <div class="filters">
        {#each [['Today', 0], ['Yesterday', 1], ['Last 7 days', 6]] as [name, n]}
          {@const range = recent(Number(n), n === 1 ? 1 : 0)}
          <button aria-pressed={filter?.from === range.from && filter.to === range.to} onclick={() => choose(range)}>{name}</button>
        {/each}
        <button aria-expanded={calendar} onclick={() => calendar = !calendar}>Choose dates</button>
      </div>
      {#if calendar}
        <ChatCalendar {tz} current={filter} apply={choose} />
      {/if}
      {#if filter}
        <div class="filter"><span>{rangeName(filter)}</span><button onclick={() => choose()}>Show all</button></div>
      {/if}
      {#each items as item, i (item.first)}
        {@const date = new Date(item.at)}
        {#if i === 0 || dayKey(date) !== dayKey(new Date(items[i - 1].at))}
          <h2>{dayName(date)}</h2>
        {/if}
        <a class="entry" href={'#/chat/earlier/' + encodeURIComponent(item.session)}
          data-last={lastSession === item.session || undefined} onclick={() => lastSession = item.session}
          aria-current={session === item.session ? 'page' : undefined}>
          <time datetime={item.at}>{clock.format(date)}</time>
          <strong dir="auto">{item.title}</strong>
          <span>{item.messages} {item.messages === 1 ? 'message' : 'messages'}{#if item.telegram}<span>Telegram</span>{/if}</span>
        </a>
      {/each}
      {#if failed}
        <p>Could not load earlier conversations. <button onclick={loadList}>Try again</button></p>
      {:else if loading}
        <p>Loading conversations.</p>
      {:else if more}
        <button bind:this={next} onclick={loadList}>Show more</button>
      {:else if !items.length}
        <p>{filter ? 'No conversations on these days.' : 'No earlier conversations yet.'}</p>
      {/if}
    {/if}
  </section>
  <section class="reader" aria-label="Conversation" tabindex="-1" bind:this={reader}
    onscroll={() => { if (reader?.scrollTop !== position) unmark(); }}>
    {#if session}
      <div class="heading">
        <a class="back" href="#/chat/earlier">Back to list</a>
        <h2>{opened?.current || current ? 'Current conversation' : selected?.title ?? 'Earlier conversation'}</h2>
      </div>
      {#if offline}
        <p>Could not load this conversation. <button onclick={() => loadMessages(target)}>Try again</button></p>
      {:else if missing}
        <p role="status">This message is no longer available.</p>
      {:else if older}
        <button disabled={waiting} onclick={() => loadMessages()}>Show older messages</button>
      {:else if waiting}
        <p>Loading messages.</p>
      {:else if !messages.length}
        <p>This conversation is unavailable.</p>
      {/if}
      {#if !missing}{@render thread(messages)}{/if}
    {:else if searching && hits.length}
      <p>Choose a message to read.</p>
    {:else if !searching && items.length}
      <p>Choose a conversation to read.</p>
    {/if}
  </section>
</div>

<style>
  :global([data-theme='nous-dark']) .history { --on-accent: var(--bg); }
  .history {
    display: grid; grid-template-columns: minmax(0, 1fr);
    height: calc(100dvh - var(--bar-h, 3.5rem) - 1rem); min-height: 15rem;
  }
  section {
    overflow: auto; overscroll-behavior: contain; min-width: 0; padding: 0 0.25rem 2rem;
    scrollbar-width: thin;
  }
  /* Contain the visually hidden speaker labels in the scrolling pane. */
  .reader { position: relative; display: none; overflow-anchor: none; }
  .chosen .reader { display: block; }
  .chosen .index { display: none; }
  .heading, .filter, .filters { display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; }
  .heading { justify-content: space-between; margin-bottom: 0.75rem; }
  .reader .heading { position: sticky; top: 0; z-index: 2; background: var(--bg); border-bottom: 1px solid var(--border); }
  h1, h2, p { margin: 0; }
  h1 { font-size: 1.375rem; }
  h2 { font-size: 1rem; margin: 1.5rem 0 0.25rem; line-height: 1.4; }
  .heading h2 { padding: 0.75rem 0; margin: 0; overflow-wrap: anywhere; flex: 1 1 10rem; }
  p, .filter { color: var(--muted); line-height: 1.5; font-size: 0.9375rem; margin-top: 1rem; }
  .filter { justify-content: space-between; }
  .filter span { flex: 1; }
  button, a {
    display: inline-flex; align-items: center; box-sizing: border-box; min-height: 44px;
    font: inherit; font-size: 0.875rem; font-weight: 600; color: var(--accent);
    border: none; background: none; padding: 0; cursor: pointer;
    text-decoration: underline; text-underline-offset: 0.2em;
  }
  form { display: flex; align-items: center; gap: 0.625rem; margin-bottom: 0.875rem; }
  input {
    font: inherit; font-size: 1rem; color: var(--text); caret-color: var(--accent); min-width: 0; flex: 1;
    background: var(--field-bg); border: 1px solid var(--field-border); border-radius: var(--ctl-radius);
    min-height: 44px; padding-inline: 0.625rem;
  }
  input::-webkit-search-cancel-button { display: none; }
  input::placeholder { color: var(--muted); opacity: 1; }
  input:focus { outline: var(--field-focus); outline-offset: 1px; }
  form button { min-width: 44px; }
  button[type=submit] {
    background: var(--accent); color: var(--on-accent); border-radius: var(--ctl-radius);
    text-decoration: none; padding: 0 0.875rem;
  }
  button[type=submit]:hover { background: var(--accent-dim); }
  button[type=submit]:focus-visible { outline-color: var(--on-accent); outline-offset: -4px; }
  [role=status], .hit span { font-size: 0.875rem; color: var(--muted); }
  [role=status] { overflow-wrap: anywhere; }
  .hit {
    display: grid; gap: 0.25rem; padding: 0.875rem 0.375rem; border-bottom: 1px solid var(--border);
    font-size: 1rem; font-weight: 400; line-height: 1.45; color: var(--text); overflow-wrap: anywhere;
    text-decoration: none;
  }
  .hit strong { font-weight: 700; text-decoration: underline; text-underline-offset: 0.15em; }
  .hit:hover { background: var(--surface-hover); }
  .hit[aria-current], .reader :global([data-found]) { background: var(--tab-active-bg); }
  .reader :global([data-found]) {
    outline: 2px solid var(--accent); outline-offset: 2px; border-radius: var(--radius-sm);
    scroll-margin-block: 5rem 1rem;
  }
  .reader :global([data-found] .meta) { padding-inline: 0.375rem; }
  .reader :global(.reply[data-found]) { padding-inline: 0.5rem; }
  .filters button {
    padding: 0.25rem 0.75rem; border: 1px solid var(--muted); border-radius: var(--ctl-radius);
    color: var(--text); text-decoration: none;
  }
  .filters button[aria-pressed=true], .filters button[aria-expanded=true] {
    background: var(--tab-active-bg); border-color: var(--accent);
  }
  .entry {
    display: grid; grid-template-columns: 5rem 1fr; gap: 0.25rem 0.5rem; width: 100%;
    padding: 0.875rem 0.375rem; text-decoration: none; border-bottom: 1px solid var(--border);
    line-height: 1.45;
  }
  .entry strong { color: var(--text); font-weight: 600; font-size: 1rem; overflow-wrap: anywhere; }
  time, .entry span { color: var(--muted); font-weight: 400; font-size: 0.875rem; }
  time { align-self: start; }
  .entry > span { grid-column: 2; display: flex; flex-wrap: wrap; column-gap: 0.875rem; }
  button:hover, .entry:hover { background: var(--surface-hover); }
  .entry[aria-current] { background: var(--tab-active-bg); }
  :is(button, a):focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
  .reader:focus { outline: none; }
  @media (min-width: 900px) {
    .history { grid-template-columns: minmax(23rem, 36%) minmax(0, 1fr); }
    .chosen .index, .reader { display: block; }
    .index { border-right: 1px solid var(--border); padding-right: 1rem; }
    .reader { padding-inline: 1.5rem; }
    .back { display: none; }
    .reader > p { text-align: center; margin-top: 3rem; }
  }
</style>
