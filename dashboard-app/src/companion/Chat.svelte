<script module lang="ts">
  /** Where the reader was when the chat left the screen; null at its end. A card opened on its own comes back here. */
  let place: number | null = null;
</script>

<script lang="ts">
  // F127: the owner's chat, one conversation with the private Telegram chat. Reading and sending are in
  // talk.svelte.ts; this is the screen. The rules of the format are in docs/reference/companion-chat.md.
  import { onMount, tick, untrack, type Snippet } from 'svelte';
  import Earlier from './Earlier.svelte';
  import Text from './catalog/Text.svelte';
  import WebMedia, { type MediaPart } from './WebMedia.svelte';
  import QuickCard, { type CardPart } from './QuickCard.svelte';
  import ChatFile, { type FilePart } from './ChatFile.svelte';
  import BrowserView, { pictureName, pictures, pictureUrl, shows, type Picture } from './BrowserView.svelte';
  import ChatUploads, { MAX_FILES, type Upload } from './ChatUploads.svelte';
  import ChatChart from './ChatChart.svelte';
  import LargeView from './LargeView.svelte';
  import CopyButton from './CopyButton.svelte';
  import ReadAloud from './ReadAloud.svelte';
  import { aloud } from './aloud.svelte';
  import { replyText, spokenText } from './markdown';
  import Steps from './Steps.svelte';
  import NextSteps from './NextSteps.svelte';
  import { blocks, chat, type Message, type Part, type Pending } from './talk.svelte';
  import { store } from './store.svelte';

  /** `card` draws one live card in its own frame: the frame's style belongs to the shell. `roomy`: there is room beside
   * the chat for what Nous sees. */
  let { card, roomy = false, earlier, uploads = $bindable() }: {
    card: Snippet<[string]>;
    roomy?: boolean;
    earlier?: string;
    uploads: Upload[];
  } = $props();
  const reading = $derived(earlier !== undefined);

  const MAX = 32000;
  const NEAR = 30000;
  const DRAFT = 'nous.chat.draft';

  const ACTIVITY: Record<string, string> = {
    waiting: 'Waiting its turn',
    thinking: 'Thinking',
    tool: 'Using a tool',
    writing: 'Writing',
  };
  const TELEGRAM = 'This reply is for Telegram. It cannot be stopped here.';
  const ENDED: Record<string, string> = { stopped: 'Stopped', failed: 'Failed', interrupted: 'Cut off' };
  const SAID: Record<string, string> = {
    stopped: 'Reply stopped',
    failed: 'Reply failed',
    interrupted: 'Reply was cut off',
  };

  /** The page's word for a value of the server, which may be one this page does not know. */
  const word = (words: Record<string, string>, value: string | undefined, other: string) =>
    value !== undefined && Object.hasOwn(words, value) ? words[value] : other;

  let picker = $state<ReturnType<typeof ChatUploads>>();

  let text = $state('');
  let note = $state(''); // what went wrong with Stop or New chat
  let said = $state(''); // for a screen reader, one sentence at a time
  let root: HTMLElement | null = $state(null);
  let composer: HTMLElement | undefined = $state();
  let composerHeight = $state(0);
  let field: HTMLTextAreaElement | null = $state(null);
  let loadingOlder = $state(false);

  // ---- what is going on ----
  // A device may only see the new owner message, never another copy of the question.
  const answers = $derived.by(() => {
    const found = new Map<string, string>();
    for (const message of chat.messages) {
      if (message.role === 'user' && message.client_id?.startsWith('card:') && typeof message.parts[0]?.answer === 'string') {
        found.set(message.client_id.slice(5), message.parts[0].answer);
      }
    }
    return found;
  });

  const running = $derived(chat.messages.filter((m) => m.role === 'assistant' && m.status === 'running'));
  /** The reply being made, as opposed to those that wait behind it. After New chat an older one can still be ending
   * beside it: the newer one counts. */
  const current = $derived(running.findLast((m) => m.steps || m.activity?.state !== 'waiting'));
  let nowMs = $state(0);
  const received = $derived.by(() => {
    // The server clock takes over at the first step. Before it, use the reply timestamp.
    const started = current && !current.steps ? Date.parse(current.at) : NaN;
    return performance.now() - (Number.isFinite(started) ? Math.max(0, Date.now() - started) : 0);
  });
  const elapsed = $derived(Math.max(0, nowMs - received) / 1000);
  let visible = $state(document.visibilityState !== 'hidden');
  $effect(() => {
    if (!visible || !current) return;
    nowMs = performance.now();
    const timer = setInterval(() => nowMs = performance.now(), 1000);
    return () => clearInterval(timer);
  });

  // ---- what Nous sees in its browser, or on a computer it uses ----
  /** The reply that uses one of them at this moment. A computer is in use between its steps too: its picture comes after
   * the step. */
  const browsing = $derived.by(() => {
    const step = current?.steps?.items.findLast((item) => item.kind !== 'think');
    const used = shows(step) && (step?.kind !== 'browser' || step.state === 'running');
    return current && current.origin !== 'telegram' && used ? current.id : 0;
  });
  let watched = $state(0); // that reply, and for 3 seconds after
  let unwatched = $state(0); // the reply for which the owner pressed Hide
  $effect(() => {
    if (browsing) {
      watched = browsing;
      return;
    }
    const timer = setTimeout(() => (watched = 0), 3000);
    return () => clearTimeout(timer);
  });
  // Earlier supplies the reply from its own read. In the current chat the loop replaces it on each read.
  let selected = $state<Message>();
  const unavailable = $derived(chat.status === 'off' || chat.status === 'signin');
  const details = $derived(reading ? selected : selected && chat.messages.find(m => m.id === selected?.id));
  const watching = $derived(reading || (watched === unwatched && details?.id !== watched) ? 0 : watched);
  const heading = $derived(details?.status === 'running' ? 'What Nous is doing' : 'What Nous did');

  function closeDetails() {
    const opener = root?.querySelector<HTMLButtonElement>('.head button[aria-expanded="true"]');
    selected = undefined;
    void tick().then(() => opener?.focus({ preventScroll: true }));
  }

  $effect.pre(() => {
    void earlier;
    void unavailable;
    selected = undefined;
  });

  // A panel beside the chat goes on with the next reply, unless the owner opened an older one.
  let lastWithSteps = 0;
  $effect.pre(() => {
    // A short thinking step can disappear when writing begins. Keep this reply in place until a newer one has steps.
    const last = chat.messages.findLast((m) => m.id === lastWithSteps || m.steps?.items.length);
    if (!last || last.id === lastWithSteps) return;
    if (roomy && !reading && untrack(() => selected)?.id === lastWithSteps) selected = last;
    lastWithSteps = last.id;
  });

  // A sheet takes one Back press without changing the conversation hash.
  function sheet(dialog: HTMLDialogElement) {
    const follow = !reading && atEnd;
    const page = document.documentElement;
    const overflow = page.style.overflow;
    page.style.overflow = 'hidden';
    history.pushState({ replyDetails: true }, '');
    // History restores the old scroll position after popstate, even if the reply has grown.
    function resume() {
      if (follow) requestAnimationFrame(() => { if (root?.isConnected) toEnd(); });
    }
    const back = () => closeDetails();
    window.addEventListener('popstate', back);
    dialog.showModal();
    dialog.querySelector('button')?.focus({ preventScroll: true });
    return {
      destroy() {
        window.removeEventListener('popstate', back);
        page.style.overflow = overflow;
        dialog.close?.();
        if (history.state?.replyDetails) {
          window.addEventListener('popstate', resume, { once: true });
          history.back();
        } else resume();
      },
    };
  }

  // ---- one sound at a time ----
  function quiet(but?: EventTarget | null) {
    root?.querySelectorAll<HTMLMediaElement>('audio, video').forEach((other) => other !== but && other.pause());
  }
  function mediaPlaying() {
    return !!root?.querySelector('iframe[src]') ||
      Array.from(root?.querySelectorAll<HTMLMediaElement>('audio, video') ?? []).some(item => !item.paused && !item.ended);
  }
  $effect(() => {
    if (!visible || reading || unavailable) return;
    untrack(() => chat.enterReader(mediaPlaying));
    return () => chat.reader.leave();
  });
  // The reading ends when its reply leaves the screen, and with the right to read it.
  $effect(() => {
    void earlier;
    void unavailable;
    return leave;
  });
  $effect(() => {
    const id = aloud.id || aloud.note.of;
    if (!reading && id && !chat.messages.some((m) => m.id === id)) leave();
  });
  $effect(() => {
    if (!aloud.waiting) return;
    const reply = chat.messages.find((m) => m.id === aloud.waiting);
    if (reply && reply.status !== 'running') aloud.finished(spokenText(reply.parts));
  });
  function leave() {
    aloud.stop();
    aloud.clear();
  }

  let scroll = $state<HTMLElement>();
  $effect.pre(() => {
    const pane = scroll;
    const count = details?.steps?.items.length;
    void details?.status;
    if (!pane || !count || pane.scrollHeight - pane.clientHeight - pane.scrollTop > 2) return;
    void tick().then(() => pane.scrollTop = pane.scrollHeight);
  });

  async function showFailed(reply: Message) {
    selected = reply;
    await tick();
    const row = scroll?.querySelector('li.failed')?.getBoundingClientRect();
    if (!scroll || !row) return;
    const pane = scroll.getBoundingClientRect();
    scroll.scrollTop += row.top - pane.top - (pane.height - row.height) / 2;
  }

  const stepsOf = (id: number) => chat.messages.find((m) => m.id === id)?.steps?.items ?? [];
  const viewed = $derived(stepsOf(watching).findLast(shows));
  const title = $derived(shows(viewed));
  const pictureOnly = $derived(!unavailable && roomy && title && !details);
  /** The place has the shape of the screen; most have this one until the first picture tells. */
  const shape = $derived.by(() => {
    if (viewed?.kind === 'browser') return undefined;
    const known = stepsOf(watching).flatMap((step) => step.views ?? []).find((view) => view.width);
    return known ? `${known.width} / ${known.height}` : '16 / 9';
  });
  const seen = $derived(pictures(stepsOf(watching).filter((step) => shows(step) === title)));

  /** The large view: kept pictures, or those of a reply as they come. `at` null is the newest one. */
  let viewing = $state<{ kept?: Picture[]; reply: number; at: number | null }>({ reply: 0, at: null });
  let large = $state<LargeView>();
  let viewOpener: HTMLElement | null = null;
  const frames = $derived(viewing.kept ?? pictures(stepsOf(viewing.reply)));
  const frame = $derived(Math.min(viewing.at ?? Infinity, frames.length - 1));

  function enlarge(what: typeof viewing, opener: HTMLElement) {
    viewing = what;
    viewOpener = opener;
    large?.show();
  }

  function turn(by: number) {
    const next = frame + by;
    if (next >= 0 && next < frames.length) viewing.at = next === frames.length - 1 ? null : next;
  }

  const stoppable = $derived(chat.previous.filter(m => !m.telegram));
  const previous = $derived(stoppable[0] ?? chat.previous[0]);
  const full = $derived(running.filter((m) => m.origin !== 'telegram').length + stoppable.length >= 4);
  const length = $derived(text.length < NEAR ? 0 : [...text].length);
  const blank = $derived(text.trim() === '' && !uploads.length);
  /** What a Stop button does now, by the reply it ends; empty when no reply can be stopped from here. */
  const stopKey = $derived(current && current.origin !== 'telegram' ? `Stop ${current.id}` : '');
  /** The filled button, and the Stop beside it that is there while there is a draft. */
  const mainDoes = $derived(blank && stopKey ? stopKey : 'Send');
  const asideDoes = $derived(blank ? '' : stopKey);
  const label = $derived(mainDoes === 'Send' ? 'Send' : 'Stop');
  const textBytes = $derived(uploads.reduce((n, u) => n + (u.saved?.media_type === 'text/plain' ? u.saved.size : 0), 0));
  const filesTooLong = $derived(textBytes > 2 * 1024 * 1024);
  const canSend = $derived(!blank && !full && length <= MAX && !filesTooLong && uploads.every((u) => u.saved));

  const line = $derived.by(() => {
    if (note) return note;
    if (filesTooLong) return 'Text files together may be up to 2 MB.';
    const count = (n: number) => `${n.toLocaleString('en')} ${n === 1 ? 'character' : 'characters'}`;
    if (length > MAX) return `${count(length - MAX)} too many.`;
    if (length >= NEAR) return `${count(MAX - length)} left`;
    if (chat.status === 'offline') return 'Offline. Trying again.';
    if (full) return 'Four replies are waiting. Send when one has ended.';
    if (current?.origin === 'telegram') return TELEGRAM;
    return '';
  });

  /** Each card is drawn live once: in the newest message that shows it. */
  const newest = $derived.by(() => {
    const at: Record<string, number> = {};
    for (const m of chat.messages) for (const p of m.parts) if (p.type === 'surface') at[String(p.surface_id)] = m.id;
    return at;
  });

  /** The reply whose next steps can be pressed: the newest of all, with nothing on its way and no question in it. */
  const offering = $derived.by(() => {
    const m = chat.messages.at(-1);
    if (!m?.next?.length || m.role !== 'assistant' || m.status !== 'done' || chat.pending.length || chat.starting) return 0;
    const asks = (p: Part) => p.type === 'card' ||
      (p.type === 'surface' && p.kind !== 'micro_app' && p.state === 'open' && chat.openCards?.has(String(p.surface_id)) !== false);
    return m.parts.some(asks) ? 0 : m.id;
  });

  // ---- the buttons ----
  // After Send the field is empty, so the button turns into Stop under the same finger, and the next reply can begin
  // under it. A tap counts only when what the button does has not changed for half a second and was the same when the
  // finger went down.
  const changedAt = { main: 0, aside: 0 };
  const downOn: { main: string | null; aside: string | null } = { main: null, aside: null };
  $effect(() => {
    void mainDoes;
    changedAt.main = performance.now();
  });
  $effect(() => {
    void asideDoes;
    changedAt.aside = performance.now();
  });

  function meant(button: 'main' | 'aside', now: string): boolean {
    const same = downOn[button] === null || downOn[button] === now;
    downOn[button] = null;
    return same && performance.now() - changedAt[button] >= 500;
  }

  /** The press ended without a click. A finger's leaves the button also just before its click, so only a mouse counts. */
  function dropped(button: 'main' | 'aside', e: PointerEvent) {
    if (e.type === 'pointercancel' || e.pointerType === 'mouse') downOn[button] = null;
  }

  function press() {
    if (!meant('main', mainDoes)) return;
    if (label === 'Send') send();
    else void stop();
  }

  function pressAside(e: MouseEvent) {
    if (!meant('aside', asideDoes)) return;
    void stop();
    refocus(e);
  }

  async function stop(id = current!.id) {
    note = '';
    if (!(await chat.stop(id)) && (current?.id === id || previous?.id === id)) {
      note = 'Could not stop the reply. Try again.';
    }
  }
  // It is about the reply that was there: another one, or none, makes it untrue, and it would hide the other lines.
  $effect(() => {
    void current?.id;
    void previous?.id;
    note = '';
  });

  function send() {
    if (!canSend) return;
    note = '';
    if (uploads.length) chat.send(text, uploads.map((u) => u.saved!));
    else chat.send(text);
    uploads = [];
    text = '';
    keepDraft();
    field?.focus();
    void tick().then(toEnd); // once the message is in the list
  }

  function toField(words: string) {
    text = text.trim() ? `${text}\n${words}` : words;
    keepDraft();
    field?.focus({ preventScroll: true });
  }

  const canStart = $derived(
    !chat.starting && !chat.pending.some((p, i) => p.state === 'sending' && (stuck < 0 || i < stuck)),
  );

  async function startNew() {
    if (!canStart) return;
    note = '';
    selected = undefined;
    aloud.stop();
    if (!(await chat.startNew())) note = 'Could not start a new chat. Try again.';
  }

  function onKeydown(e: KeyboardEvent) {
    if (e.key !== 'Enter' || e.shiftKey || e.isComposing || e.keyCode === 229) return;
    // On a touch screen Enter is a new line and the button sends.
    const touch = typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches;
    if (touch && !e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    send();
  }

  // A browser without `field-sizing` (style below): the field gets the height of its text; the style keeps the limit.
  $effect(() => {
    void text;
    if (!field || globalThis.CSS?.supports?.('field-sizing', 'content')) return;
    field.style.height = 'auto';
    field.style.height = `${field.scrollHeight + 2}px`; // 2: its border
  });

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
    if (reading) return;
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
    if (reading || (details && !roomy)) return;
    atEnd = true;
    const top = scrollY;
    scrollTo?.(0, document.documentElement.scrollHeight);
    lastTop = scrollY;
    if (lastTop !== top) store.moved(); // the cards moved with it
  }

  // Keep this instance, its draft, and its uploads while reading another conversation.
  let returning = false;
  $effect(() => {
    if (reading) {
      returning = true;
      scrollTo?.(0, 0);
    } else if (returning) {
      returning = false;
      if (atEnd) toEnd();
      else scrollTo?.(0, lastTop);
      root?.querySelector<HTMLElement>('.earlier')?.focus({ preventScroll: true });
    }
  });

  // What makes the page longer (new text, a card that has loaded, the field growing, a notice above the chat) moves it
  // only for a reader who is at its end.
  $effect(() => {
    if (typeof ResizeObserver !== 'function') return;
    const grown = new ResizeObserver(() => {
      composerHeight = composer?.offsetHeight ?? 0;
      if (atEnd) toEnd();
    });
    grown.observe(document.body);
    if (composer) grown.observe(composer);
    return () => grown.disconnect();
  });

  /** The pressed button is about to go: a press by keyboard, screen reader (detail 0) or mouse goes on in the field. A
   * finger's does not, since the field would open the keyboard. */
  function refocus(e: MouseEvent) {
    if (e.detail === 0 || (e as PointerEvent).pointerType === 'mouse') void tick().then(() => field?.focus({ preventScroll: true }));
  }

  // The field goes when the login has run out or the chat is switched off: who was in it goes on at the button there.
  let inComposer = false;
  $effect.pre(() => {
    void chat.status;
    inComposer = !!document.activeElement?.closest('.composer');
  });
  $effect(() => {
    if (chat.status !== 'signin' && chat.status !== 'off') return;
    if (inComposer) root?.querySelector<HTMLElement>(chat.status === 'off' ? '.older' : '.composer .btn')?.focus();
  });

  async function older(e: MouseEvent) {
    if (loadingOlder) return;
    loadingOlder = true;
    const wasAtEnd = atEnd;
    atEnd = false; // who asks for older messages reads there, also when the list is shorter than the window
    const height = document.documentElement.scrollHeight;
    const top = scrollY;
    await chat.loadOlder();
    await tick();
    loadingOlder = false;
    if (!root) return; // the chat has left the screen
    if (!chat.hasOlder) refocus(e);
    // Hold the place, unless the browser has done so itself (it does not at the very top).
    const grown = document.documentElement.scrollHeight - height;
    if (scrollY === top && grown > 0) scrollBy(0, grown);
    if (grown <= 0) atEnd = wasAtEnd; // nothing came
  }

  // ---- said once to a screen reader; the growing text is not a live region ----
  let replying: number | null = null;
  let announced = "";
  $effect(() => {
    if (reading) return;
    const now = current?.id ?? null;
    const messages = chat.messages;
    const items = current?.steps?.items;
    const active = items?.at(-1);
    // The reason can arrive later and the clock keeps changing. Neither starts a new step.
    const key = items && active?.state === 'running'
      ? [now, items.length, active.kind, items.at(-2)?.count].join('/') : '';
    untrack(() => {
      if (now === replying && announced === key) return;
      announced = key;
      const ended = messages.find((m) => m.id === replying && m.status !== 'running');
      const words = [
        ended && word(SAID, ended.status, 'Reply finished'),
        now !== replying && now !== null && 'Nous is replying',
        key && active?.label,
        key && now !== replying && line === TELEGRAM && TELEGRAM,
      ];
      const next = words.filter(Boolean).join('. ');
      if (next) said = next === said ? `${next}\u00a0` : next; // the same words twice are heard only when the text differs
      replying = now;
    });
  });
  /** The first message that did not get through; those behind it wait for it. */
  const stuck = $derived(chat.pending.findIndex(blocks));
  const unsent = $derived(chat.pending.filter((p) => p.state === 'failed').length);
  $effect(() => {
    if (!reading) say(unsent > 0 ? 'Message not sent' : '', 'unsent');
  });
  /** What stands beside the button, but not every step of the count. */
  const spoken = $derived(chat.status === 'signin' ? 'Sign in again to chat.' : chat.status === 'off' ? 'The chat is switched off.' : length > MAX && !note ? 'The message is too long.' : note || length < NEAR ? line : '');
  $effect(() => {
    // Keep the first step and the Telegram notice together in the same announcement.
    if (!reading && (spoken !== TELEGRAM || !current?.steps?.items.length)) say(spoken, 'line');
  });

  // Here and not at the button, which can be drawn again in another place while the sentence stands.
  $effect(() => say(aloud.note.text, 'aloud'));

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
    aloud.open();
    try {
      text = sessionStorage.getItem(DRAFT) ?? '';
    } catch {
      // no storage
    }
    if (chat.about) field?.focus();
    if (!reading && place !== null) {
      atEnd = false;
      void tick().then(() => scrollTo?.(0, place ?? 0));
    }
    return () => {
      aloud.close(chat.reader.armed);
      place = atEnd ? null : lastTop; // not scrollY: the list is gone by now, and the page has moved up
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

<svelte:document onvisibilitychange={() => {
  visible = document.visibilityState !== 'hidden';
  if (!visible) aloud.stop();
  else aloud.open();
}} />
<svelte:window onscroll={onScroll} onresize={() => atEnd && toEnd()} />

{#snippet closed(part: Part, words: string)}
  <p class="gone">
    {#if part.title}<strong>{part.title}</strong>{/if}
    {words}
  </p>
{/snippet}

{#snippet browser()}
  <BrowserView {seen} {shape} onopen={(e) => enlarge({ reply: watching, at: null }, e.currentTarget as HTMLElement)} />
{/snippet}

{#snippet thread(shown: (Message | Pending)[])}
  <!-- Result links leave the sign on the last reply until the owner writes again. -->
  {@const last = shown.findLast(m => 'clientId' in m || m.role !== 'result')}
  {@const signed = last && 'id' in last && last.role !== 'user' ? last.id : 0}
  <ol class="list" aria-label="Messages">
    {#each shown as m ('clientId' in m ? m.clientId : (m.client_id ?? m.id))}
      {#if 'clientId' in m || m.role === 'user'}
        {@const about = 'clientId' in m ? (m.about && 'About: ' + m.about.title) : m.parts.find((p) => p.type === 'about')?.text}
        <li class="mine">
          <span class="sr">You</span>
          {#if about}<p class="meta">{about}</p>{/if}
          {#if !('clientId' in m) && m.parts[0]?.page}
            <p class="meta">From the page &ldquo;{m.parts[0].page.title}&rdquo;</p>
          {/if}
          {#if plain(m)}<p class="bubble" dir="auto">{plain(m)}</p>{/if}
          {#each ('clientId' in m ? m.files ?? [] : m.parts) as part}
            {#if part.type === 'file' || part.type === 'image'}
              <div class="attached"><ChatFile file={part as FilePart} /></div>
            {/if}
          {/each}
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
      {:else if m.role === 'result'}
        <li><a class="result" href={'#/updates/' + m.parts[0]?.update}>{m.parts[0]?.text}</a></li>
      {:else}
        {@const words = m.role === 'assistant' && m.status !== 'running' ? replyText(m.parts) : ''}
        {@const texts = words ? spokenText(m.parts) : []}
        {@const alone = m.id === signed && !m.steps?.items.length}
        <li class="reply" aria-busy={m.status === 'running'}>
          <span class="sr">Nous</span>
          {#each m.parts as part, i (i)}
            {#if part.type === 'text'}
              <Text surfaceId="" tables streaming={m.status === 'running' && i === m.parts.length - 1} comp={{ id: `m${m.id}-${i}`, component: 'Text', text: part.text ?? '' }} />
            {:else if part.type === 'web_media'}
              {#key part.url}
                <WebMedia media={part as MediaPart} />
              {/key}
            {:else if part.type === 'card'}
              {#if reading && part.state === 'open'}
                {@render closed(part, 'Not answered')}
              {:else}
                {#key part.id}
                  <QuickCard card={part as CardPart} message={m.id} answer={reading ? undefined : answers.get(String(part.id))} />
                {/key}
              {/if}
            {:else if part.type === 'chart' && part.chart}
              <ChatChart chart={part.chart} />
            {:else if part.type === 'file' || part.type === 'image' || part.type === 'video'}
              <ChatFile file={part as FilePart} />
            {:else if part.type === 'surface'}
              {@const id = String(part.surface_id)}
              {#if !reading && newest[id] !== m.id}
                {@render closed(part, 'Shown again further down.')}
              {:else if part.state === 'closed' || chat.openCards?.has(id) === false}
                <!-- The chat's word comes first: the card stream can be interrupted and still hold a closed card. -->
                {@render closed(part, String(part.message ?? 'This is no longer available.'))}
              {:else if reading}
                <p class="gone"><strong>{part.title}</strong><a class="link" href={'#/s/' + encodeURIComponent(id)}>Open in Cards</a></p>
              {:else if store.find(id)}
                {@render card(id)}
              {:else}
                {@render closed(part, store.skipped > 0 || store.connection === 'error' || store.connection === 'refused' ? 'This card cannot be shown right now.' : 'Loading this card.')}
              {/if}
            {:else}
              <p class="gone">This part cannot be shown here.</p>
            {/if}
          {/each}
          {#if m.steps?.items.length || m.status === 'running' || alone}
            <Steps
              steps={m.steps} live={m.status === 'running'} word={word(ACTIVITY, m.activity?.state, 'Working')}
              writing={m.activity?.state === 'writing'} elapsed={current?.id === m.id ? elapsed : 0} {meta} {copy}
              view={!roomy && !details && watching === m.id ? browser : undefined}
              expanded={details?.id === m.id} ondetails={() => selected = details?.id === m.id ? undefined : m}
              onfailed={() => showFailed(m)}
            />
          {/if}
          {#if m.status !== 'running' && !alone}{@render meta()}{/if}
          {#if !reading && offering === m.id}<NextSteps message={m.id} words={m.next!} onpress={refocus} ongone={toField} />{/if}
          {#snippet copy()}
            {#if words}<CopyButton value={words} announce={message => say(message, 'copy')} />{/if}
            {#if texts.length || (m.status === 'running' && m.role === 'assistant' && m.voice_ready && aloud.live)}
              <ReadAloud id={m.id} {texts} onstart={() => (quiet(), say('', 'aloud'))} />
            {/if}
          {/snippet}
          {#snippet meta()}
            <div class="meta">
              {#if word(ENDED, m.status, '')}<span class={m.status === 'failed' ? 'bad' : 'ended'}>{word(ENDED, m.status, '')}</span>{/if}
              {#if m.origin === 'telegram'}<span>Telegram</span>{/if}
              <time datetime={m.at}>{when(m.at)}</time>
              {#if !alone && !m.steps?.items.length}{@render copy()}{/if}
            </div>
          {/snippet}
        </li>
      {/if}
    {/each}
  </ol>
{/snippet}

{#snippet panel(reply: Message)}
  <div class="row">
    <h2>{heading}</h2>
    <button class="btn" onclick={closeDetails}>Close</button>
  </div>
  {#key reply.id}
    <div class="contents" bind:this={scroll}>
      {#if !reply.steps?.items.length}
        <p>{reply.status === 'running' ? 'The next step appears here.' : 'Nous took no steps for this reply.'}</p>
      {:else}
        {#if watching === reply.id}
          <h3>{title}</h3>
          {@render browser()}
        {/if}
        <Steps list steps={reply.steps} live={reply.status === 'running'} elapsed={current?.id === reply.id ? elapsed : 0}
          onpictures={(kept, button) => enlarge({ kept, reply: 0, at: 0 }, button)} />
      {/if}
    </div>
  {/key}
{/snippet}

<!-- One sound at a time. The play event does not bubble, so it is caught on the way down. -->
<div class="chat" bind:this={root} onplaycapture={(e) => (aloud.stop(), quiet(e.target))}
  onclickcapture={(e) => (e.target as Element).closest('.gate.video') && aloud.stop()} style:--composer-height={composerHeight + 'px'}>
  {#if !reading}<h1 class="sr">Chat</h1>{/if}
  {#if chat.status === 'off'}
    <p class="state">The chat is switched off. <a href="#/">Back to the cards</a></p>
    <button class="btn older" onclick={(e) => (chat.open(), refocus(e))}>Check again</button>
  {:else if earlier !== undefined}
    {#if chat.status === 'signin'}
      <p class="state">Sign in again to read earlier conversations. <a href="#/chat">Back to chat</a></p>
    {:else}
      <Earlier session={earlier} {thread} />
    {/if}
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

    {@render thread(chat.shown)}

    <div class="composer" bind:this={composer}>
      {#if chat.status === 'signin'}
        <p class="line">Sign in again to chat.</p>
        <div class="row"><button class="btn primary" onclick={() => location.reload()}>Sign in</button></div>
      {:else}
        {#if previous}
          {#key previous.id}
            <div class="previous">
              <span role="status">Nous is still answering in the previous conversation.{previous.telegram ? ' ' + TELEGRAM : ''}</span>
              {#if !previous.telegram}
                <button class="link" onclick={() => stop(previous.id)}>Stop</button>
              {/if}
              <a class="link" href={'#/chat/earlier/' + encodeURIComponent(previous.session)}>Show</a>
            </div>
          {/key}
        {/if}
        {#if chat.about}
          <div class="about">
            <span>About: {chat.about.title}</span>
            <button class="link" onclick={() => { chat.about = null; field?.focus(); }}>Remove</button>
          </div>
        {/if}
        <ChatUploads bind:this={picker} bind:uploads bind:note {field} />
        {#snippet attach()}
          <button class="btn" disabled={uploads.length >= MAX_FILES} onclick={() => picker?.choose()}>Attach</button>
        {/snippet}
        {#if aloud.cloud}
          <div class="row voice">
            {@render attach()}
            <label>
              Read replies aloud
              <input type="checkbox" role="switch" checked={chat.reader.enabled}
                onchange={(e) => chat.reader.toggle(e.currentTarget.checked)} />
            </label>
          </div>
          {#if chat.reader.enabled && aloud.autoNote}<p class="line" role="status">{aloud.autoNote}</p>{/if}
        {/if}
        <label class="sr" for="chat-field">Message</label>
        <textarea
          id="chat-field"
          rows="1"
          dir="auto"
          placeholder="Write to Nous"
          bind:this={field}
          bind:value={text}
          oninput={() => ((note = ''), keepDraft())}
          onkeydown={onKeydown}
          aria-describedby="chat-line"
        ></textarea>
        <div class="row">
          <div class="choices">
            <button class="btn quiet" aria-disabled={!canStart} onclick={startNew}>New chat</button>
            <button class="btn quiet earlier" onclick={() => location.hash = '#/chat/earlier'}>Earlier</button>
          </div>
          <p id="chat-line" class="line" class:bad={length > MAX || filesTooLong || !!note}>{line}</p>
          <div class="acts">
            {#if !aloud.cloud}{@render attach()}{/if}
            {#if asideDoes}
              <button
                class="btn"
                onpointerdown={() => (downOn.aside = asideDoes)}
                onpointercancel={(e) => dropped('aside', e)}
                onpointerleave={(e) => dropped('aside', e)}
                onclick={pressAside}>Stop</button
              >
            {/if}
            <button
              class="btn primary"
              aria-disabled={label === 'Send' && !canSend}
              onpointerdown={() => (downOn.main = mainDoes)}
              onpointercancel={(e) => dropped('main', e)}
              onpointerleave={(e) => dropped('main', e)}
              onclick={press}>{label}</button
            >
          </div>
        </div>
      {/if}
    </div>
  {/if}
  {#if !unavailable}
    <LargeView bind:this={large} src={frames[frame] ? pictureUrl(frames[frame]) : ''} alt={`${pictureName(frames[frame])}, picture ${frame + 1}`}
      name={`Picture ${frame + 1} of ${frames.length}`} onclose={() => viewOpener?.focus({ preventScroll: true })}>
      <button class="action" aria-disabled={frame <= 0} onclick={() => turn(-1)}>Previous</button>
      <button class="action" aria-disabled={frame >= frames.length - 1} onclick={() => turn(1)}>Next</button>
    </LargeView>
  {/if}
  {#if details && roomy}
    <div class="beside"><aside class="panel" id="reply-details" aria-label={heading}>{@render panel(details)}</aside></div>
  {:else if details}
    <dialog class="panel" id="reply-details" aria-label={heading} use:sheet oncancel={(e) => { e.preventDefault(); closeDetails(); }}>
      {@render panel(details)}
      <p class="sr" role="status">{said}</p>
    </dialog>
  {:else if pictureOnly}
    <div class="beside">
      <aside class="panel" aria-label={title}>
        <div class="row">
          <h2>{title}</h2>
          <button class="btn quiet" onclick={(e) => ((unwatched = watching), refocus(e))}>Hide</button>
        </div>
        <div class="contents">
          {@render browser()}
          {#if viewed?.detail}<p>{viewed.detail}</p>{/if}
          {#if current?.id === watching}
            <button class="link" aria-expanded="false" onclick={() => selected = current}>Details</button>
          {/if}
        </div>
      </aside>
    </div>
  {/if}
  {#if !details || roomy}<p class="sr" role="status">{said}</p>{/if}
</div>

<style>
  :global([data-theme='nous-dark']) .chat {
    --muted: var(--soft);
    --tap-min: 44px;
  }
  .chat {
    position: relative;
    display: flex;
    flex-direction: column;
    gap: 1rem;
    min-height: calc(100dvh - var(--bar-h, 3.5rem) - 1rem);
  }
  /* Beside the chat and outside its flow, so that it can come and go without moving a word. */
  .beside {
    position: absolute;
    top: 0;
    bottom: 0;
    left: calc(100% + 1rem + 16px); /* past the page's edge space; Companion keeps the room free */
    width: 420px;
  }
  .panel {
    box-sizing: border-box;
    display: flex;
    flex-direction: column;
    color: var(--text);
    background: var(--surface);
    padding: 0 1.25rem;
    border: none;
    overflow: hidden;
  }
  aside.panel {
    position: sticky;
    top: calc(var(--bar-h, 3.5rem) + 1rem);
    max-height: calc(100dvh - var(--bar-h, 3.5rem) - 2rem);
    border-radius: var(--radius);
  }
  dialog.panel {
    width: 420px;
    max-width: 100%;
    height: 100dvh;
    max-height: 100%;
    margin: 0 0 0 auto;
    padding-top: env(safe-area-inset-top);
  }
  @media (max-width: 720px) {
    dialog.panel { width: 100%; }
  }
  dialog.panel::backdrop { background: var(--scrim); }
  .panel .row { justify-content: space-between; padding: 0.75rem 0; border-bottom: 1px solid var(--border); }
  .panel .btn, .panel .link { min-height: 44px; min-width: 44px; }
  .panel .link { color: var(--text); padding: 0; text-align: left; }
  .panel .btn:not(.quiet) { border-color: var(--muted); }
  .panel h2 { margin: 0; font-size: 1.125rem; font-weight: 600; }
  .panel h3 { margin: 0 0 0.625rem; font-size: 0.9375rem; font-weight: 600; }
  .contents {
    overflow: auto;
    overscroll-behavior: contain;
    padding: 0.75rem 0.5rem calc(1rem + env(safe-area-inset-bottom));
    margin: 0 -0.5rem;
    scrollbar-width: thin;
  }
  .panel :global(.view) { border-color: var(--muted); }
  .contents p:not(.sr) {
    margin: 0.5rem 0 0;
    color: var(--muted);
    font-size: 0.875rem;
    line-height: 1.45;
    overflow-wrap: anywhere;
  }
  .about {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 1rem;
    overflow-wrap: anywhere;
    font-size: 0.9rem;
  }
  .about .link { flex: none; }
  :global([data-theme='nous-dark']) .result {
    color: color-mix(in srgb, var(--accent), var(--text) 25%);
  }
  .result {
    display: inline-block;
    padding-block: 0.75rem;
    color: var(--accent);
    text-underline-offset: 0.25em;
    overflow-wrap: anywhere;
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
  .attached {
    width: 100%;
    min-width: 0;
  }
  :is(.bubble, .attached) + .attached { margin-top: 0.5rem; }
  .attached :global(.picture) {
    margin-left: auto;
    justify-items: end;
  }
  .mine:has(.attached) {
    width: min(85%, 24rem);
  }
  .bubble {
    max-width: 100%;
    box-sizing: border-box;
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
  :global([data-appearance='dark']) .bubble {
    background: var(--mine, var(--accent-glow));
    border-color: transparent;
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
  .state {
    margin: 0;
    padding: 3rem 1rem;
    text-align: center;
    color: var(--muted);
  }
  .state a {
    color: var(--accent);
  }
  .previous {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    color: var(--muted);
    font-size: 0.875rem;
    line-height: 1.45;
  }
  .previous span { flex: 1; }
  .previous .link { min-width: 44px; justify-content: center; }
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
  .voice label {
    margin-left: auto;
    display: flex;
    align-items: center;
    gap: 0.625rem;
    min-height: var(--tap-min);
    cursor: pointer;
    font-size: 0.875rem;
  }
  .voice input {
    appearance: none;
    flex: none;
    width: 2.5rem;
    height: 1.5rem;
    padding: 0.1875rem;
    margin: 0;
    border-radius: 9999px;
    background: var(--muted);
    cursor: pointer;
  }
  .voice input::before {
    content: '';
    display: block;
    width: 1.125rem;
    height: 1.125rem;
    border-radius: 50%;
    background: var(--bg);
  }
  .voice input:checked { background: var(--accent); }
  .voice input:checked::before { margin-left: auto; }
  .voice input:focus-visible { outline: var(--field-focus); }
  .choices { display: flex; gap: 0.5rem; }
  .row {
    display: flex;
    flex-wrap: wrap; /* at twice the text size on a small phone */
    align-items: center;
    gap: 0.5rem 0.75rem;
  }
  .line {
    margin: 0;
    flex: 1 1 12rem; /* with large text it gets a row of its own */
    min-width: 0;
    color: var(--muted);
    font-size: 0.8125rem;
    line-height: 1.35;
  }
  .line.bad {
    color: var(--crit);
  }
  .line:empty {
    flex-basis: 0;
  }
  @media (max-width: 480px) {
    .composer .row { column-gap: 0.25rem; }
    .composer .acts .btn { padding-inline: 0.75rem; }
    .composer .line:not(:empty) { order: -1; flex-basis: 100%; }
  }
  .acts {
    display: flex;
    flex-wrap: wrap; /* twice the text size at 320px */
    justify-content: flex-end;
    gap: 0.5rem;
    margin-left: auto; /* also in a row of its own: Send does not move */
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
  .btn:disabled,
  .btn[aria-disabled='true'] {
    opacity: 0.5;
    cursor: not-allowed;
  }
  .acts .btn:not(.primary) { border-color: var(--muted); }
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
  a.link { display: inline-flex; align-items: center; }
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
