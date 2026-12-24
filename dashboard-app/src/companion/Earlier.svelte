<script lang="ts">
  import { tick, untrack, type Snippet } from 'svelte';
  import ChatCalendar from './ChatCalendar.svelte';
  import { dayKey, dayName, rangeName, type Range } from './dates';
  import { chat, type Conversation, type Message } from './talk.svelte';

  let { session, thread }: { session: string; thread: Snippet<[Message[]]> } = $props();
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
    } catch {
      if (!signal.aborted) failed = true;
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

  $effect(() => {
    const key = session;
    const ctl = messageRequest = new AbortController();
    messages = [];
    older = offline = false;
    if (key) untrack(() => void loadMessages());
    void tick().then(() => {
      if (ctl.signal.aborted) return;
      if (key) {
        reader?.scrollTo?.(0, 0);
        reader?.focus({ preventScroll: true });
      } else {
        const row = list?.querySelector<HTMLElement>('[data-last]') ?? list?.querySelector('a');
        row?.focus({ preventScroll: true });
      }
    });
    return () => ctl.abort();
  });

  async function loadMessages() {
    const { signal } = messageRequest;
    waiting = true;
    offline = false;
    const before = messages[0]?.id;
    const height = reader?.scrollHeight ?? 0;
    try {
      const page = await chat.conversation(session, signal, before);
      if (signal.aborted) return;
      messages = [...page.messages, ...messages];
      older = page.more;
      await tick();
      if (before && reader && !signal.aborted) reader.scrollTop += reader.scrollHeight - height;
    } catch {
      if (!signal.aborted) offline = true;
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
  </section>
  <section class="reader" aria-label="Conversation" tabindex="-1" bind:this={reader}>
    {#if session}
      <div class="heading">
        <a class="back" href="#/chat/earlier">Back to list</a>
        <h2>{selected?.title ?? 'Earlier conversation'}</h2>
      </div>
      {#if offline}
        <p>Could not load this conversation. <button onclick={loadMessages}>Try again</button></p>
      {:else if older}
        <button disabled={waiting} onclick={loadMessages}>Show older messages</button>
      {:else if waiting}
        <p>Loading messages.</p>
      {:else if !messages.length}
        <p>This conversation is unavailable.</p>
      {/if}
      {@render thread(messages)}
    {:else if items.length}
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
  .filters button {
    padding: 0.25rem 0.75rem; border: 1px solid var(--muted); border-radius: var(--ctl-radius);
    color: var(--text); text-decoration: none;
  }
  .filters button[aria-pressed=true], .filters button[aria-expanded=true] {
    color: var(--on-accent); background: var(--accent); border-color: var(--accent);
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
  .entry[aria-current] { box-shadow: inset 3px 0 var(--accent); background: var(--surface); }
  button:hover, .entry:hover { background: var(--surface-hover); }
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
