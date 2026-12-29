// Owner chat: the reading loop and the sending of messages (docs/reference/companion-chat.md).
// One read at a time across Cards, Chat and Updates.
import { ReadReplies } from './readReplies.svelte';
import type { FilePart } from './ChatFile.svelte';
import type { Chart } from './chartData';
import type { ApiAnswerError } from '../lib/api';

/** 'off': 404 CHAT_OFF. 'signin': 401, 403, a redirect, or a 2xx that is not JSON. 'offline': any other failure. */
export type Status = 'loading' | 'live' | 'offline' | 'off' | 'signin';

export interface Step {
  kind: string;
  label: string;
  detail: string | null;
  state: 'running' | 'done' | 'failed' | 'stopped';
  seconds: number;
  count: number;
  /** Why it failed, in the server's words. */
  failure?: string;
  /** The runs of Nous's browser in this step, or of a computer it uses, and how many pictures each has: 0 until the first
   * one of a computer is there, and then with its size. */
  views?: { run: string; count: number; source?: 'computer'; width?: number; height?: number }[];
}

export type UpdateGroup = 'checks' | 'tasks' | 'goals';

export interface UpdateItem {
  group?: UpdateGroup;
  needs_look?: boolean;
  id: number;
  kind: 'report' | 'warning' | 'result';
  title: string;
  source: string;
  preview: string;
  created_at: string;
  read_at: string | null;
}

export interface Report extends UpdateItem {
  body: string;
  parts: Part[];
}

interface About {
  id: number;
  title: string;
}

export interface CardAnswer {
  message: number;
  id: string;
  button: string;
  values: Record<string, string | number | number[]>;
}

export interface Part {
  update?: number;
  type: string;
  chart?: Chart;
  text?: string;
  [key: string]: unknown;
}

/** Values of role, origin, status and part type can grow: the screen shows an unknown one as the page says. */
export interface Message {
  id: number;
  role: string;
  origin: string;
  status: string;
  voice_ready?: boolean;
  reply_to: number | null;
  client_id: string | null;
  session: string | null;
  at: string;
  activity: { state: string; tool?: string } | null;
  steps?: { seconds: number; items: Step[] } | null;
  parts: Part[];
  /** What the owner may say next with one press, in the words of the reply. */
  next?: string[];
}

/** A message the owner wrote that the list does not show yet. */
export interface Pending {
  clientId: string;
  text: string;
  files?: FilePart[];
  about?: About;
  /** When the owner pressed Send or Send again (ms). */
  at: number;
  /** 'sent': the server accepted it (202); it leaves this list when the loop reads it. */
  state: 'sending' | 'sent' | 'failed';
  /** A 4xx that is final: sending it again would fail the same way. */
  final: boolean;
  error: string;
  /** From before this page was loaded or a new chat was asked for: it blocks no other and goes only when it is pressed. */
  kept?: boolean;
}

export interface Conversation {
  session: string;
  first: number;
  at: string;
  messages: number;
  title: string;
  telegram: boolean;
}

export interface SearchHit {
  id: number;
  session: string;
  at: string;
  role: 'user' | 'assistant';
  current: boolean;
  field: 'text' | 'name' | 'caption' | 'title';
  left: string;
  match: string;
  right: string;
}

export interface SearchPage {
  hits: SearchHit[];
  before: number | null;
  scanned_to: string | null;
}

const messagesPath = '/conversation/messages?tables=1&charts=1&files=1&views=1&updates=1&cards=1&media=1&next=1';

interface Page {
  start?: number;
  unread?: number;
  updates_rev?: string;
  rev: string;
  reset: boolean;
  more: boolean;
  /** Every card and app that is open now, wherever it is shown. */
  open_surfaces?: string[];
  messages: Message[];
}

/** An answer that ends the loop. */
class Ended extends Error {
  constructor(readonly status: 'off' | 'signin') {
    super(status);
  }
}

export interface ChatOptions {
  fetchImpl?: typeof fetch;
  /** First pause after an error; doubles up to 30 s. */
  backoffMs?: number;
  /** The server holds a read for up to 20 s; this must be longer. */
  timeoutMs?: number;
}

/** One try of New chat: three of them and their pauses end within about 50 s. */
const NEW_CHAT_MS = 15000;
/** A message that has waited this long since it was pressed goes only when it is pressed again. */
const LATE_MS = 60000;
/** An unsent message is kept in the browser this long after it was pressed. */
const KEEP_MS = 3 * 24 * 3600 * 1000;

export class Chat {
  readonly reader = new ReadReplies();

  enterReader(media: () => boolean) {
    if (this.reader.enter(media)) {
      this.skipSeen = true;
      this.readAgain();
    }
  }

  unread = $state(0);
  updatesRev = $state('');
  updateGroup = $state<UpdateGroup>();
  about = $state<About | null>(null);
  messages = $state<Message[]>([]);
  /** Follow pre-boundary replies without keeping their contents in the live chat. */
  previous = $state<{ id: number; session: string; telegram: boolean }[]>([]);
  pending = $state<Pending[]>([]);
  /** Set by the reading loop only ('loading' when the screen starts it); whatever else fails makes it read again. */
  status = $state<Status>('loading');
  /** Older messages exist. */
  hasOlder = $state(false);
  /** The server has answered with a page: the chat is switched on. The way to it is shown only then. */
  available = $state(false);

  /** A new chat is being asked for. */
  starting = $state(false);
  /** The cards that are open, by the newest answer of the loop: one that is not among them was closed. */
  openCards = $state<Set<string> | null>(null);

  private fetchImpl: typeof fetch;
  private backoffMs: number;
  private timeoutMs: number;
  private run = 0; // which loop is current; a stale loop ends at its next await
  private ctl: AbortController | null = null;
  private seen: string | null = null; // kept while the chat is off the screen
  private skipSeen = false; // an older page brought a running reply: no read waits until one has succeeded
  private onScreen = false;
  private screen = new AbortController(); // ends a read of older messages when the chat leaves the screen
  private base = 0; // grows when the held page is replaced, so a late "older" answer is dropped
  private loadingOlder = false;
  private start = 0;
  private pumping = false;
  private asking: Promise<void> | undefined; // one question at a time
  /** The last probe got an answer, also when that was no. */
  answered = false;

  constructor(opts: ChatOptions = {}) {
    this.fetchImpl = opts.fetchImpl ?? ((...args) => fetch(...args));
    this.backoffMs = opts.backoffMs ?? 1000;
    this.timeoutMs = opts.timeoutMs ?? 30000;
    this.pending = loadUnsent();
  }

  /** Is the chat switched on? Asked until it is known to be; an answer that says neither changes nothing. */
  async probe(): Promise<void> {
    if (this.available || this.ctl) return;
    await (this.asking ??= this.ask().finally(() => (this.asking = undefined)));
  }

  private async ask(): Promise<void> {
    try {
      await this.read('limit=1', new AbortController().signal);
      this.available = this.answered = true;
    } catch (err) {
      // off, signed out or no connection: nothing is shown, and the page asks again later
      this.answered = err instanceof Ended;
    }
  }

  /** What a screen draws: the held messages, then what is still on its way. */
  get shown(): (Message | Pending)[] {
    return [...this.messages.filter(m => m.role !== 'new'), ...this.pending];
  }

  /** The chat is on the screen: read, and follow the page's visibility. */
  open(): void {
    this.close();
    this.onScreen = true;
    this.screen = new AbortController();
    document.addEventListener('visibilitychange', this.onVisible);
    this.onVisible();
  }

  close(): void {
    this.onScreen = false;
    this.screen.abort();
    document.removeEventListener('visibilitychange', this.onVisible);
    this.halt();
  }

  private onVisible = (): void => {
    if (document.visibilityState === 'hidden') return this.halt();
    if (this.ctl) return;
    this.status = 'loading';
    this.readAgain();
  };

  /** End the read under way, if any, and read at once. Does nothing while the chat is off the screen. */
  private readAgain(): void {
    if (!this.onScreen || document.visibilityState === 'hidden') return;
    this.halt();
    const ctl = (this.ctl = new AbortController());
    void this.loop(this.run, ctl);
  }

  private halt(): void {
    this.run++;
    this.ctl?.abort();
    this.ctl = null;
  }

  private async loop(run: number, ctl: AbortController): Promise<void> {
    let fails = 0;
    while (run === this.run) {
      try {
        if (this.seen === null) {
          const page = await this.read('', ctl.signal);
          this.take(page, true);
          this.noteCards(page);
          this.seen = page.rev;
        } else {
          const seen = this.skipSeen ? '' : `&seen=${encodeURIComponent(this.seen)}`;
          let page = await this.read(`after=${this.after()}${seen}`, ctl.signal);
          const rev = page.rev;
          this.take(page);
          this.noteCards(page);
          while (page.more && !page.reset) {
            page = await this.read(`after=${page.messages.at(-1)!.id}`, ctl.signal);
            this.take(page);
            this.noteCards(page);
          }
          if (run !== this.run) return; // ended between two steps: what it asked for since stays asked for
          this.skipSeen = false;
          this.seen = rev; // what changed while paging is read at once
        }
        this.status = 'live';
        this.available = true;
        this.reader.update(this.messages);
        fails = 0;
      } catch (err) {
        if (run !== this.run) return;
        if (this.ended(err)) return;
        this.status = 'offline'; // a lost connection, a timeout, any 5xx, whatever its body
        await sleep(Math.min(this.backoffMs * 2 ** fails++, 30000), ctl.signal);
      }
    }
  }

  /** Lowest of: the highest id held (0 when empty), and one below the lowest reply still running. */
  private after(): number {
    const running = this.messages.filter((m) => m.status === 'running').map((m) => m.id - 1);
    return Math.min(this.messages.at(-1)?.id ?? 0, ...running, ...this.previous.map(m => m.id - 1));
  }

  private async read(query: string, signal: AbortSignal): Promise<Page> {
    const page = await this.call<Page>(`${messagesPath}${query ? '&' + query : ''}`, 'GET', undefined, signal);
    signal.throwIfAborted(); // the loop was stopped while this answer came in
    if (!Array.isArray(page?.messages) || typeof page.rev !== 'string') throw new Error('not a page');
    if (page.unread != null) this.unread = page.unread;
    if (page.updates_rev != null) this.updatesRev = page.updates_rev;
    return page;
  }

  // A refusal while reading a snapshot or searching ends access just like a refused live read.
  ended(err: unknown): boolean {
    if (!(err instanceof Ended)) return false;
    this.reader.cancel();
    this.status = err.status;
    if (err.status === 'off') this.available = false;
    this.unread = 0;
    this.about = null;
    this.halt();
    return true;
  }

  search(q: string, before: number | undefined, limit: number, signal: AbortSignal) {
    return this.call<SearchPage>('/conversation/search', 'POST', { q, before, limit }, signal);
  }

  earlier(params: URLSearchParams, signal: AbortSignal) {
    return this.call<{ conversations: Conversation[]; more: boolean }>(`/conversation/earlier?${params}`, 'GET', undefined, signal);
  }

  days(tz: string, month: string, signal: AbortSignal) {
    return this.call<{ days: Record<string, number> }>(`/conversation/days?${new URLSearchParams({ tz, month })}`, 'GET', undefined, signal);
  }

  // A snapshot never takes part in live polling, card state, unread counts or delivery receipts.
  conversation(session: string, signal: AbortSignal, before?: number) {
    const query = new URLSearchParams({ session });
    if (before) query.set('before', String(before));
    return this.call<Page>(`${messagesPath}&${query}`, 'GET', undefined, signal);
  }

  updates(before?: number, signal?: AbortSignal, group?: UpdateGroup) {
    return this.call<{ updates: UpdateItem[]; more: boolean; unread: number }>(
      `/updates?limit=30${group ? '&group=' + group : ''}${before ? '&before=' + before : ''}`, 'GET', undefined, signal,
    );
  }

  report(id: number, signal: AbortSignal) {
    return this.call<Report>(`/updates/${id}?files=1`, 'GET', undefined, signal);
  }

  async markRead(change: { ids: number[] } | { up_to: number }) {
    const answer = await this.call<{ unread: number }>('/updates/read', 'POST', change);
    this.unread = answer.unread;
  }

  /** Native upload progress. Only this endpoint takes bytes, with a header a form cannot send. */
  upload(file: File, signal: AbortSignal, progress: (percent: number) => void, draft: string[]): Promise<FilePart> {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/conversation/files');
      xhr.setRequestHeader('X-Nous-Filename', encodeURIComponent(file.name));
      xhr.setRequestHeader('Content-Type', file.type || 'application/octet-stream');
      if (draft.length) xhr.setRequestHeader('X-Nous-Draft-Files', draft.join(','));
      xhr.timeout = 180000;
      xhr.responseType = 'json';
      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable && event.total) progress(Math.floor(100 * event.loaded / event.total));
      };
      const abort = () => xhr.abort();
      signal.addEventListener('abort', abort);
      xhr.onloadend = () => {
        signal.removeEventListener('abort', abort);
        if (xhr.status === 201 && xhr.response?.id) return resolve(xhr.response);
        let reason = xhr.response?.error?.message;
        if (xhr.status === 401 || xhr.status === 403 || (xhr.status === 200 && !xhr.response)) {
          reason = 'Sign in again to attach files.';
          this.readAgain();
        }
        reject(new Error(reason || (xhr.status === 413 ? 'This file is too large.' : 'The upload did not finish.')));
      };
      xhr.send(file);
    });
  }

  /** Check availability without fetching the file body. */
  fileStatus(id: string, signal: AbortSignal) {
    return this.call<number>(`/conversation/files/${encodeURIComponent(id)}`, 'HEAD', undefined, signal);
  }

  /** 200 while a picture of what Nous sees is kept, 410 afterwards. */
  viewStatus({ run, n }: { run: string; n: number }) {
    return this.call<number>(`/conversation/views/${encodeURIComponent(run)}/${n}`, 'HEAD');
  }

  /**
   * One JSON call or HEAD, ended after `timeoutMs`, its body included. Throws Ended for the answers that stop the chat (see
   * Status), an ApiAnswerError for any other refusal of the chat, and a plain error when the chat has not answered.
   * `redirect: 'manual'`: a redirect to a login on another origin is then a redirect, not a network error.
   */
  private async call<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal, timeoutMs = this.timeoutMs): Promise<T> {
    // Not AbortSignal.any and .timeout: Safari has the first only since 17.4.
    const ctl = new AbortController();
    const end = () => ctl.abort();
    const timer = setTimeout(end, timeoutMs);
    signal?.addEventListener('abort', end);
    if (signal?.aborted) end();
    try {
      const init: RequestInit = { method, redirect: 'manual', signal: ctl.signal };
      // The server asks for the type on every POST, also without a body.
      if (method === 'POST') init.headers = { 'Content-Type': 'application/json' };
      if (body !== undefined) init.body = JSON.stringify(body);
      if (method === 'HEAD') init.cache = 'no-store'; // whether it is still kept, not whether this browser holds a copy
      const res = await this.fetchImpl(path, init);
      if (res.type === 'opaqueredirect' || (res.status >= 300 && res.status < 400) || res.status === 401 || res.status === 403) {
        throw new Ended('signin');
      }
      if (method === 'HEAD') return res.status as T;
      const parsed = parse(await res.text()); // a body that breaks off throws: that is no login page
      if (res.status === 404 || res.status === 405) {
        if (parsed?.error?.code === 'CHAT_OFF') throw new Ended('off');
        throw new Error('no answer of the chat'); // a proxy gives one while the server restarts
      }
      if (!res.ok) throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status, body: parsed }) as ApiAnswerError;
      if (parsed === undefined) throw new Ended('signin'); // the login proxy's page in a 200
      return parsed;
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener('abort', end);
    }
  }

  /** Put a page in its place by id. A reset (or the first read) drops what is held. */
  private take(page: Page, replace = page.reset): void {
    if (replace) {
      this.base++;
      this.hasOlder = page.more;
      this.messages = [];
      this.previous = [];
      // Accepted before the reset: if it is still there, the loop brings it. What did not get through stays the owner's.
      if (page.reset) this.pending = this.pending.filter((p) => p.state !== 'sent');
    }
    if (page.start !== undefined && page.start !== this.start) {
      this.start = page.start;
      this.base++; // discard an outstanding older read across a boundary
    }
    // Match accepted sends even on a catch-up page that belongs entirely to the previous conversation.
    this.hold(page.messages);
    if (this.start) {
      // A catch-up read may span several pages. A reply leaves only when its own row ends.
      const previous = new Map(this.previous.map(m => [m.id, m]));
      for (const m of this.messages) {
        if (m.id >= this.start) break;
        if (m.role === 'assistant' && m.status === 'running' && m.session) {
          previous.set(m.id, { id: m.id, session: m.session, telegram: m.origin === 'telegram' });
        } else previous.delete(m.id);
      }
      this.previous = [...previous.values()];
      this.messages = this.messages.filter(m => m.id >= this.start);
      if (this.messages[0]?.id === this.start) this.hasOlder = false;
    }
  }

  /** Only for an answer of the loop: a page of older messages can be from before a card was closed. */
  private noteCards(page: Page): void {
    this.openCards = page.open_surfaces ? new Set(page.open_surfaces) : null;
  }

  private hold(messages: Message[]): void {
    const held = new Map<number, Message>(this.messages.map((m) => [m.id, m]));
    for (const m of messages) held.set(m.id, m);
    this.messages = [...held.values()].sort((a, b) => a.id - b.id);
    const shown = new Set(this.messages.map((m) => m.client_id));
    const arrived = this.pending.filter((p) => shown.has(p.clientId));
    if (arrived.length === 0) return;
    for (const p of arrived) forget(p.clientId);
    this.pending = this.pending.filter((p) => !shown.has(p.clientId));
    void this.pump(); // one of them may have held back those behind it
  }

  /** Older messages, from one below the lowest id held. */
  async loadOlder(): Promise<void> {
    const lowest = this.messages[0]?.id;
    if (!this.hasOlder || lowest === undefined || this.loadingOlder) return;
    this.loadingOlder = true;
    const base = this.base;
    try {
      const page = await this.read(`before=${lowest}`, this.screen.signal);
      if (base !== this.base || (page.start !== undefined && page.start !== this.start)) return;
      if (!page.reset) this.hasOlder = page.more;
      this.take(page);
      const running = page.messages.filter((m) => m.status === 'running');
      if (running.length > 0) {
        // It can have made a card since the loop's last answer, which then does not know it.
        const cards = running.flatMap((m) => m.parts).filter((part) => part.type === 'surface' && part.state !== 'closed');
        if (this.openCards) this.openCards = new Set([...this.openCards, ...cards.map((part) => String(part.surface_id))]);
        this.skipSeen = true;
        this.readAgain(); // the read under way does not follow that reply
      }
    } catch {
      // the screen may ask again; the loop finds a lost login or a switched-off chat by itself
    } finally {
      this.loadingOlder = false;
    }
  }

  /** The text shows at once; the server's message replaces it, matched by client_id. */
  send(text: string, files?: FilePart[]): void {
    if (!text.trim() && !files?.length) return;
    const p: Pending = { clientId: crypto.randomUUID(), text, at: Date.now(), state: 'sending', final: false, error: '' };
    if (files?.length) p.files = files;
    if (this.about) {
      p.about = this.about;
      this.about = null;
    }
    this.reader.sent(p.clientId);
    this.pending.push(p);
    keep(p);
    void this.pump();
  }

  /** Send a failed message again under the same client_id: the server never makes it twice. */
  retry(clientId: string): void {
    const p = this.pending.find((q) => q.clientId === clientId);
    if (p?.state !== 'failed' || p.final) return;
    this.reader.sent(clientId);
    p.state = 'sending';
    p.kept = false; // pressed now: those written after it wait for it again
    p.at = Date.now();
    void this.pump();
  }

  /** Drop a message that failed for good (for example too long), or one the owner no longer wants to send. */
  discard(clientId: string): void {
    if (this.pending.some(p => p.clientId === clientId && p.state === 'failed')) {
      this.reader.accepted(clientId, undefined, this.messages);
    }
    this.pending = this.pending.filter((p) => p.clientId !== clientId);
    forget(clientId);
    void this.pump(); // those behind it may go now
  }

  /** One send at a time, oldest first: wait for each 202. A failed one that can still work blocks those written after it. */
  private async pump(): Promise<void> {
    if (this.pumping) return;
    this.pumping = true;
    try {
      for (let p; (p = this.pending.find((q) => q.state === 'sending' || blocks(q))) && p.state === 'sending'; ) await this.post(p);
    } finally {
      this.pumping = false;
    }
  }

  private async post(p: Pending): Promise<void> {
    if (Date.now() - p.at > LATE_MS) {
      p.state = 'failed';
      p.error = 'It waited too long. Send it again.';
      return keep(p);
    }
    try {
      const answer = await this.call<{ id?: number; new?: boolean }>('/conversation/messages', 'POST', {
        text: p.text, client_id: p.clientId, ...(p.about ? { update: p.about.id } : {}), ...(p.files ? { files: p.files.map((file) => file.id) } : {}),
      });
      this.reader.accepted(p.clientId, answer?.id, this.messages);
      // No message to wait for: `{"new": true}` (the text was /new), or one that had arrived before what is held. The
      // reply id of a 202 is not kept: it is not a message held.
      if (answer?.new || answer?.id! <= (this.messages.at(-1)?.id ?? 0)) this.discard(p.clientId);
      else {
        p.state = 'sent';
        forget(p.clientId);
      }
      if (!this.ctl) this.readAgain(); // the loop had ended, and the chat answers again
    } catch (err) {
      p.state = 'failed'; // the message stays, to send again with the same client_id
      const { status, body } = err as ApiAnswerError & { body?: { error?: { message?: unknown } } };
      if (err instanceof Ended) p.error = ''; // the line beside the button says what is wrong
      else if (status) {
        p.final = status < 500 && status !== 429; // any other 4xx
        const said = body?.error?.message;
        if (typeof said === 'string') p.error = said;
        else p.error = p.final ? 'Nous did not accept this message.' : 'Nous could not take it just now. Send it again.';
      } else p.error = 'No answer. Send it again.'; // it may have arrived: the same client_id makes that safe
      if (p.final) this.reader.accepted(p.clientId, undefined, this.messages);
      if (this.pending.includes(p)) keep(p); // not one that was removed meanwhile
      this.readAgain();
    }
  }

  /** An answer has its own idempotency key on the server. Leave the draft and its update alone. */
  answerCard(card: CardAnswer): Promise<void> {
    return this.answer({ card });
  }

  /** Say a next step of this reply. The server lets one through for each reply, so a repeat is safe. */
  takeStep(message: number, text: string): Promise<void> {
    return this.answer({ next: { message, text } });
  }

  useCardInstead(message: number, surfaceId: string, nonce: string): Promise<void> {
    return this.answer({ page: { message, surfaceId, nonce } });
  }

  private async answer(body: { card: CardAnswer } | { next: { message: number; text: string } }
    | { page: { message: number; surfaceId: string; nonce: string } }): Promise<void> {
    const send = this.reader.sent();
    try {
      const reply = await this.call<{ id: number }>('/conversation/messages', 'POST', body);
      if (!reply.id) throw new Error('missing reply');
      this.reader.accepted(send, reply.id, this.messages);
      if (!this.ctl) this.readAgain();
    } catch (err) {
      this.reader.accepted(send, undefined, this.messages);
      this.readAgain();
      throw err;
    }
  }

  /** Stop a reply. False when it cannot be stopped from here (Telegram) or nothing answered. */
  async stop(id: number): Promise<boolean> {
    this.reader.stopped(id);
    try {
      await this.call(`/conversation/messages/${id}/stop`, 'POST');
      return true;
    } catch {
      this.readAgain();
      return false;
    }
  }

  /**
   * The next message starts a new chat; the "new" marker arrives through the loop. Repeated with the same id when
   * nothing answered, which the server counts once; false when that did not help either. Nothing is sent meanwhile.
   * What was written for the other chat then waits, each message for a press of its own.
   */
  async startNew(): Promise<boolean> {
    if (this.pumping) return false;
    this.reader.cancel();
    this.pumping = this.starting = true;
    const body = { client_id: crypto.randomUUID() };
    const began = Date.now();
    try {
      for (const pause of [0, 1, 4]) {
        await sleep(pause * this.backoffMs, new AbortController().signal);
        try {
          await this.call('/conversation/new', 'POST', body, undefined, NEW_CHAT_MS);
          this.holdBack('It was written before the new chat.', (p) => p.at < began);
          return true;
        } catch (err) {
          const refused = (err as ApiAnswerError).status;
          if (err instanceof Ended || (refused && refused < 500 && refused !== 429)) break;
        }
      }
      this.holdBack('The new chat was not started.', () => true);
      this.readAgain();
      return false;
    } finally {
      this.pumping = this.starting = false;
      void this.pump();
    }
  }

  /** Those of the unsent messages go only when they are pressed, each by itself. */
  private holdBack(why: string, those: (p: Pending) => boolean): void {
    for (const p of this.pending) {
      if (p.state === 'sent' || !those(p)) continue;
      if (p.state === 'sending') Object.assign(p, { state: 'failed', error: why });
      p.kept = true;
      keep(p);
    }
  }
}

/** Does this message hold back those written after it? */
export const blocks = (p: Pending): boolean => p.state === 'failed' && !p.final && !p.kept;

/** The JSON of a body; undefined when it is something else. */
function parse(text: string) {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

// What has not reached the server is kept with its client_id, also when the tab is closed or the owner signs in again.
// One entry for each message: two tabs then never write over each other's.
const UNSENT = 'nous.chat.unsent.';

function keep({ clientId, text, at, final, error, files, about }: Pending): void {
  // A reload cannot silently retry just the caption of a file message.
  if (files) {
    if (!text.trim()) return;
    final = true;
    error = 'Attach the files again in a new message.';
  }
  if (about) {
    final = true;
    error = 'Open the update to ask about it again.';
  }
  try {
    localStorage.setItem(UNSENT + clientId, JSON.stringify({ at, text, final, error }));
  } catch {
    // no storage: a closed tab loses it
  }
}

function forget(clientId: string): void {
  try {
    localStorage.removeItem(UNSENT + clientId);
  } catch {
    // no storage
  }
}

function loadUnsent(): Pending[] {
  const found: Pending[] = [];
  try {
    for (const key of Object.keys(localStorage).filter((k) => k.startsWith(UNSENT))) {
      const clientId = key.slice(UNSENT.length);
      const { text, at, final, error } = parse(localStorage.getItem(key)!) ?? {};
      if (typeof text === 'string' && Date.now() - at < KEEP_MS) {
        found.push({ clientId, text, at, state: 'failed', final: final === true, error: String(error ?? ''), kept: true });
      } else forget(clientId); // too old, or not readable
    }
  } catch {
    // no storage
  }
  return found.sort((a, b) => a.at - b.at);
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const end = () => {
      clearTimeout(t);
      signal.removeEventListener('abort', end);
      resolve();
    };
    const t = setTimeout(end, ms);
    signal.addEventListener('abort', end);
  });
}

export const chat = new Chat();
