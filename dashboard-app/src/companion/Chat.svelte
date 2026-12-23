<script module lang="ts">
  /** Where the reader was when the chat left the screen; null at its end. A card opened on its own comes back here. */
  let place: number | null = null;
</script>

<script lang="ts">
  // F127: the owner's chat, one conversation with the private Telegram chat. Reading and sending are in
  // chat.svelte.ts; this is the screen. The rules of the format are in docs/reference/companion-chat.md.
  import { onMount, tick, untrack, type Snippet } from 'svelte';
  import Text from './catalog/Text.svelte';
  import { chat, type Message, type Part, type Pending } from './chat.svelte';
  import { store } from './store.svelte';

  /** `card` draws one live card in its own frame: the frame's style belongs to the shell. */
  let { card }: { card: Snippet<[string]> } = $props();

  const MAX = 32000;
  const NEAR = 30000;
  const DRAFT = 'nous.chat.draft';

  const ACTIVITY: Record<string, string> = {
    waiting: 'Waiting its turn',
    thinking: 'Thinking',
    tool: 'Using a tool',
    writing: 'Writing',
  };
  const ENDED: Record<string, string> = { stopped: 'Stopped', failed: 'Failed', interrupted: 'Cut off' };
  const SAID: Record<string, string> = {
    stopped: 'Reply stopped',
    failed: 'Reply failed',
    interrupted: 'Reply was cut off',
  };

  /** The page's word for a value of the server, which may be one this page does not know. */
  const word = (words: Record<string, string>, value: string | undefined, other: string) =>
    value !== undefined && Object.hasOwn(words, value) ? words[value] : other;

  let text = $state('');
  let note = $state(''); // what went wrong with Stop or New chat
  let said = $state(''); // for a screen reader, one sentence at a time
  let field: HTMLTextAreaElement | null = $state(null);
  let loadingOlder = $state(false);

  // ---- what is going on ----
  const running = $derived(chat.messages.filter((m) => m.role === 'assistant' && m.status === 'running'));
  /** The reply being made, as opposed to those that wait behind it. */
  const current = $derived(running.find((m) => m.activity?.state !== 'waiting'));
  const full = $derived(running.filter((m) => m.origin !== 'telegram').length >= 4);
  const length = $derived(text.length < NEAR ? 0 : [...text].length);
  const blank = $derived(text.trim() === '');
  const label = $derived(blank && current && current.origin !== 'telegram' ? 'Stop' : 'Send');
  const canSend = $derived(!blank && !full && length <= MAX);

  const line = $derived.by(() => {
    if (note) return note;
    const count = (n: number) => `${n.toLocaleString('en')} ${n === 1 ? 'character' : 'characters'}`;
    if (length > MAX) return `${count(length - MAX)} too many.`;
    if (length >= NEAR) return `${count(MAX - length)} left`;
    if (chat.status === 'offline') return 'No connection. Trying again.';
    if (full) return 'Four replies are waiting. Send when one has ended.';
    if (current?.origin === 'telegram') return 'This reply is for Telegram. It cannot be stopped here.';
    return '';
  });

  /** Each card is drawn live once: in the newest message that shows it. */
  const newest = $derived.by(() => {
    const at: Record<string, number> = {};
    for (const m of chat.messages) for (const p of m.parts) if (p.type === 'surface') at[String(p.surface_id)] = m.id;
    return at;
  });

  // ---- the button ----
  // After Send the field is empty, so the button turns into Stop under the same finger. A tap counts only when the
  // word has not changed for half a second and was the same when the finger went down.
  let changedAt = 0;
  let downOn: string | null = null;
  $effect(() => {
    void label;
    changedAt = performance.now();
  });

  async function press() {
    const same = downOn === null || downOn === label;
    downOn = null;
    if (!same || performance.now() - changedAt < 500) return;
    if (label === 'Send') return send();
    const id = current!.id;
    note = '';
    if (!(await chat.stop(id)) && chat.status !== 'signin') note = 'Could not stop the reply. Try again.';
  }

  function send() {
    if (!canSend) return;
    note = '';
    chat.send(text);
    text = '';
    keepDraft();
    field?.focus();
    void tick().then(toEnd); // once the message is in the list
  }

  const canStart = $derived(
    !chat.starting && !chat.pending.some((p, i) => p.state === 'sending' && (stuck < 0 || i < stuck)),
  );

  async function startNew() {
    if (!canStart) return;
    note = '';
    if (!(await chat.startNew()) && chat.status !== 'signin') note = 'Could not start a new chat. Try again.';
  }

  function onKeydown(e: KeyboardEvent) {
    if (e.key !== 'Enter' || e.shiftKey || e.isComposing || e.keyCode === 229) return;
    // On a touch screen Enter is a new line and the button sends.
    const touch = typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches;
    if (touch && !e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    send();
  }

  // The draft survives the reload that signing in needs.
  function keepDraft() {
    try {
      if (text) sessionStorage.setItem(DRAFT, text);
      else sessionStorage.removeItem(DRAFT);
    } catch {
      // no storage: a reload loses the draft
    }
  }

  // ---- the list ----
  let atEnd = $state(true);
  let lastTop = 0;
  /** Only a reader who moves up leaves the end: when a reply grows fast, the page is behind for a moment by itself. */
  function onScroll() {
    if (innerHeight + scrollY >= document.documentElement.scrollHeight - 80) atEnd = true;
    else if (scrollY < lastTop) atEnd = false;
    lastTop = scrollY;
  }
  // At the end this page holds the place; the browser would move it up when the text above is drawn again.
  $effect(() => {
    document.documentElement.style.overflowAnchor = atEnd ? 'none' : '';
    return () => void (document.documentElement.style.overflowAnchor = '');
  });

  function toEnd() {
    atEnd = true;
    scrollTo?.(0, document.documentElement.scrollHeight);
    lastTop = scrollY;
  }

  // What makes the list longer (new text, a card that has loaded, the field growing) moves the page only for a reader
  // who is at its end.
  let page: HTMLElement | null = $state(null);
  $effect(() => {
    if (!page || typeof ResizeObserver !== 'function') return;
    const grown = new ResizeObserver(() => {
      if (atEnd) toEnd();
    });
    grown.observe(page);
    return () => grown.disconnect();
  });

  /** The pressed button is about to go: a press by keyboard or screen reader (detail 0) goes on in the field. A
   * finger's does not, since the field would open the keyboard. */
  function refocus(e: MouseEvent) {
    if (e.detail === 0) void tick().then(() => field?.focus());
  }

  async function older() {
    if (loadingOlder) return;
    loadingOlder = true;
    atEnd = false; // whoever asks for older messages reads there, also when the list is shorter than the window
    const height = document.documentElement.scrollHeight;
    const top = scrollY;
    await chat.loadOlder();
    await tick();
    loadingOlder = false;
    // Hold the place, unless the browser has done so itself (it does not at the very top).
    const grown = document.documentElement.scrollHeight - height;
    if (scrollY === top && grown > 0) scrollBy(0, grown);
  }

  // ---- said once to a screen reader; the growing text is not a live region ----
  let replying: number | null = null;
  $effect(() => {
    const now = current?.id ?? null;
    const messages = chat.messages;
    untrack(() => {
      if (now === replying) return;
      const ended = messages.find((m) => m.id === replying && m.status !== 'running');
      const words = [ended ? word(SAID, ended.status, 'Reply finished') : '', now !== null ? 'Nous is replying' : ''];
      said = words.filter(Boolean).join('. ') || said;
      replying = now;
    });
  });
  /** The first message that did not get through; those behind it wait for it. */
  const stuck = $derived(chat.pending.findIndex((p) => p.state === 'failed' && !p.final));
  const unsent = $derived(chat.pending.filter((p) => p.state === 'failed').length);
  $effect(() => {
    say(unsent > 0 ? 'Message not sent' : '', 'unsent');
  });
  /** What stands beside the button, but not every step of the count. */
  const spoken = $derived(length > MAX && !note ? 'The message is too long.' : note || length < NEAR ? line : '');
  $effect(() => {
    say(spoken, 'line');
  });

  /** Says a sentence, and takes it back when it no longer holds, so that it is said again the next time. */
  const last: Record<string, string> = {};
  function say(words: string, about: string) {
    untrack(() => {
      if (words) said = words;
      else if (said === last[about]) said = '';
      last[about] = words;
    });
  }

  onMount(() => {
    try {
      text = sessionStorage.getItem(DRAFT) ?? '';
    } catch {
      // no storage
    }
    chat.open();
    if (place !== null) {
      atEnd = false;
      void tick().then(() => scrollTo?.(0, place ?? 0));
    }
    return () => {
      place = atEnd ? null : lastTop; // the list is gone by now, and the page is at its top
      chat.close();
    };
  });

  const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
  const dated = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
  function when(at: string): string {
    const d = new Date(at);
    if (Number.isNaN(d.getTime())) return '';
    return (d.toDateString() === new Date().toDateString() ? clock : dated).format(d);
  }

  function plain(m: Message | Pending): string {
    return 'clientId' in m ? m.text : m.parts.map((p) => (p.type === 'text' ? (p.text ?? '') : '')).join('');
  }
</script>

<svelte:window onscroll={onScroll} onresize={() => atEnd && toEnd()} />

{#snippet closed(part: Part, words: string)}
  <p class="gone">
    {#if part.title}<strong>{part.title}</strong>{/if}
    {words}
  </p>
{/snippet}

<div class="chat" bind:this={page}>
  <h1 class="sr">Chat</h1>
  {#if chat.status === 'off' || chat.status === 'missing'}
    <p class="state">The chat is switched off. <a href="#/">Back to the cards</a></p>
    <button class="btn older" onclick={(e) => (chat.open(), refocus(e))}>Check again</button>
  {:else}
    {#if chat.hasOlder}
      <button class="btn older" aria-disabled={loadingOlder} onclick={older}>Show older messages</button>
    {/if}

    {#if chat.shown.length === 0}
      <p class="state">
        {#if chat.status === 'live'}
          No messages yet. What you write here and in Telegram is one conversation.
        {:else if chat.status === 'loading'}
          Loading the chat.
        {/if}
      </p>
    {/if}

    <ol class="list" aria-label="Messages">
      {#each chat.shown as m ('clientId' in m ? m.clientId : (m.client_id ?? m.id))}
        {#if 'clientId' in m || m.role === 'user'}
          <li class="mine">
            <span class="sr">You</span>
            <p class="bubble" dir="auto">{plain(m)}</p>
            <p class="meta">
              {#if !('clientId' in m)}
                {#if m.origin === 'telegram'}<span>Telegram</span>{/if}
                <time datetime={m.at}>{when(m.at)}</time>
              {:else if m.state === 'failed'}
                <span class="bad">Not sent{m.error ? `. ${m.error}` : ''}</span>
                {#if !m.final}<button class="link" onclick={(e) => (chat.retry(m.clientId), refocus(e))}>Send again</button>{/if}
                <button class="link" onclick={(e) => (chat.discard(m.clientId), refocus(e))}>Remove</button>
              {:else if stuck >= 0 && m.state === 'sending' && chat.pending.indexOf(m) > stuck}
                <span>Waits for the message above</span>
              {:else}
                <span>Sending</span>
              {/if}
            </p>
          </li>
        {:else if m.role === 'new'}
          <li class="divider"><span>New chat</span></li>
        {:else}
          <li class="reply" aria-busy={m.status === 'running'}>
            <span class="sr">Nous</span>
            {#each m.parts as part, i (i)}
              {#if part.type === 'text'}
                <Text surfaceId="" comp={{ id: `m${m.id}-${i}`, component: 'Text', text: part.text ?? '' }} />
              {:else if part.type === 'surface'}
                {@const id = String(part.surface_id)}
                {#if newest[id] !== m.id}
                  {@render closed(part, 'Shown again further down.')}
                {:else if part.state === 'closed' || chat.openCards?.has(id) === false}
                  {@render closed(part, String(part.message ?? 'This is no longer available.'))}
                {:else if store.find(id)}
                  {@render card(id)}
                {:else}
                  {@render closed(part, 'Loading this card.')}
                {/if}
              {:else}
                <p class="gone">This part cannot be shown here.</p>
              {/if}
            {/each}
            <p class="meta">
              {#if m.status === 'running'}
                <span class="now">{word(ACTIVITY, m.activity?.state, 'Working')}</span>
              {:else}
                {#if word(ENDED, m.status, '')}<span class={m.status === 'failed' ? 'bad' : 'ended'}>{word(ENDED, m.status, '')}</span>{/if}
                {#if m.origin === 'telegram'}<span>Telegram</span>{/if}
                <time datetime={m.at}>{when(m.at)}</time>
              {/if}
            </p>
          </li>
        {/if}
      {/each}
    </ol>

    <div class="composer">
      {#if chat.status === 'signin'}
        <p class="line">Sign in again to chat.</p>
        <div class="row"><button class="btn primary" onclick={() => location.reload()}>Sign in</button></div>
      {:else}
        <label class="sr" for="chat-field">Message</label>
        <textarea
          id="chat-field"
          rows="1"
          dir="auto"
          placeholder="Write to Nous"
          bind:this={field}
          bind:value={text}
          oninput={keepDraft}
          onkeydown={onKeydown}
          aria-describedby="chat-line"
        ></textarea>
        <div class="row">
          <button class="btn quiet" aria-disabled={!canStart} onclick={startNew}>New chat</button>
          <p id="chat-line" class="line" class:bad={length > MAX || !!note}>{line}</p>
          <button
            class="btn primary"
            aria-disabled={label === 'Send' && !canSend}
            onpointerdown={() => (downOn = label)}
            onclick={press}>{label}</button
          >
        </div>
      {/if}
    </div>
  {/if}
  <p class="sr" role="status">{said}</p>
</div>

<style>
  .chat {
    display: flex;
    flex-direction: column;
    gap: 1rem;
    min-height: calc(100dvh - var(--bar-h, 3.5rem) - 1rem);
  }
  .list {
    list-style: none;
    margin: 0;
    padding: 0;
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: 1.25rem;
  }
  /* The owner's words are a card at the right; what Nous says is set on the page itself, so a card it
     shows is never a card inside a card. */
  .mine {
    align-self: flex-end;
    max-width: min(85%, 34rem);
    display: flex;
    flex-direction: column;
    align-items: flex-end;
  }
  .bubble {
    margin: 0;
    padding: 0.65rem 0.9rem;
    background: var(--surface);
    border: var(--card-border);
    border-radius: var(--radius);
    box-shadow: var(--card-shadow);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
  /* What the keyboard reaches is not left under the bar above or the field below. */
  .list :global(:is(a, button, input, select, textarea, summary, pre, [tabindex])) {
    scroll-margin-block: 4.5rem 9rem;
  }
  .reply {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
    min-width: 0;
  }
  .reply :global(.md) {
    max-width: 72ch;
  }
  .reply :global(ul) {
    list-style: disc; /* the messages are a list themselves */
  }
  .meta {
    margin: 0;
    min-height: 1.25rem;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0 0.6rem;
    color: var(--muted);
    font-size: 0.75rem;
    font-variant-numeric: tabular-nums;
  }
  .mine .meta {
    max-width: 100%;
    padding-top: 0.25rem;
    justify-content: flex-end;
  }
  .mine .meta span {
    min-width: 0;
    overflow-wrap: anywhere;
  }
  .ended {
    color: var(--text);
    font-weight: 600;
  }
  /* What Nous is doing stands where the reply will be, in the reply's own size. */
  .now {
    color: var(--text);
    font-size: 0.9375rem;
    font-weight: 600;
    animation: waiting 2s ease-in-out infinite;
  }
  @keyframes waiting {
    50% {
      opacity: 0.55;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .now {
      animation: none;
    }
  }
  .bad {
    color: var(--crit);
    font-weight: 600;
  }
  .gone {
    margin: 0;
    padding: 0.7rem 0.9rem;
    border: 1px solid var(--border);
    border-radius: var(--radius-md);
    color: var(--muted);
    font-size: 0.875rem;
    overflow-wrap: anywhere;
  }
  .gone strong {
    display: block;
    color: var(--text);
    font-weight: 600;
  }
  .divider {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    color: var(--muted);
    font-size: 0.75rem;
    font-weight: 600;
  }
  .divider::before,
  .divider::after {
    content: '';
    flex: 1;
    border-top: 1px solid var(--ctl-border);
  }
  .state {
    margin: 0;
    padding: 3rem 1rem;
    text-align: center;
    color: var(--muted);
  }
  .state a {
    color: var(--accent);
  }
  .composer {
    position: sticky;
    bottom: 0;
    z-index: 5;
    margin: auto -1rem 0; /* over the shadows of the messages that pass under it */
    padding: 0.75rem 1rem calc(0.75rem + env(safe-area-inset-bottom));
    background: var(--bg);
    border-top: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }
  /* A phone on its side with the keyboard open: the messages need the room. */
  @media (max-height: 480px) {
    .composer {
      position: static;
    }
  }
  textarea {
    font: inherit;
    font-size: 1rem; /* below 16px a phone zooms into the field */
    line-height: 1.5;
    color: var(--text);
    background: var(--field-bg);
    border: 1px solid var(--field-border);
    border-radius: var(--radius-sm);
    padding: 0.6rem 0.75rem;
    min-height: var(--tap-min);
    max-height: calc(6 * 1.5rem + 1.2rem);
    box-sizing: border-box;
    resize: none;
    field-sizing: content;
    overflow-y: auto;
    caret-color: var(--accent);
  }
  textarea::placeholder {
    color: var(--muted);
    opacity: 1;
  }
  textarea:focus {
    outline: var(--field-focus);
    outline-offset: 1px;
    border-color: var(--accent);
  }
  .row {
    display: flex;
    flex-wrap: wrap; /* at twice the text size on a small phone */
    align-items: center;
    gap: 0.5rem 0.75rem;
  }
  .line {
    margin: 0;
    flex: 1;
    min-width: 0;
    color: var(--muted);
    font-size: 0.8125rem;
    line-height: 1.35;
  }
  .btn {
    flex: none;
    font: inherit;
    font-size: 0.875rem;
    font-weight: 500;
    color: var(--text);
    background: var(--ctl-bg);
    border: 1px solid var(--ctl-border);
    border-radius: var(--ctl-radius);
    padding: 0.45rem 1.1rem;
    min-height: var(--tap-min);
    cursor: pointer;
    transition: background var(--transition);
  }
  .btn:hover:not([aria-disabled='true']) {
    border-color: var(--accent);
  }
  .btn:focus-visible,
  .link:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }
  .btn[aria-disabled='true'] {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .btn.primary {
    min-width: 5.5rem; /* Send and Stop keep one width */
    background: var(--accent);
    border-color: var(--accent);
    color: var(--on-accent);
  }
  .btn.primary:hover:not([aria-disabled='true']) {
    background: var(--accent-dim);
  }
  .btn.quiet {
    background: none;
    border-color: transparent;
    color: var(--muted);
    padding-inline: 0.25rem;
  }
  .btn.quiet:hover:not([aria-disabled='true']) {
    color: var(--text);
  }
  .older {
    align-self: center;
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
  .sr {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: -1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
</style>
