// Owner chat: the reading loop and the sending of messages (docs/reference/companion-chat.md).
// One read at a time. A read that waits is aborted when the chat leaves the screen.
import type { ApiAnswerError } from '../lib/api';

/** 'off': 404 CHAT_OFF. 'missing': this server has no such route. 'signin': 401, 403, a redirect, or a 2xx that is not JSON. */
export type Status = 'loading' | 'live' | 'offline' | 'off' | 'missing' | 'signin';

export interface Part {
  type: string;
  text?: string;
  [key: string]: unknown;
}

/** Values of role, origin, status and part type can grow: the screen shows an unknown one as the page says. */
export interface Message {
  id: number;
  role: string;
  origin: string;
  status: string;
  reply_to: number | null;
  client_id: string | null;
  session: string | null;
  at: string;
  activity: { state: string; tool?: string } | null;
  parts: Part[];
}

/** A message the owner wrote that the list does not show yet. */
export interface Pending {
  clientId: string;
  text: string;
  /** 'sent': the server accepted it (202); it leaves this list when the loop reads it. */
  state: 'sending' | 'sent' | 'failed';
  /** A 4xx that is final: sending it again would fail the same way. */
  final: boolean;
  error: string;
}

interface Page {
  rev: string;
  reset: boolean;
  more: boolean;
  /** Every card and app that is open now, wherever it is shown. */
  open_surfaces?: string[];
  messages: Message[];
}

/** An answer that ends the loop. */
class Ended extends Error {
  constructor(readonly status: 'off' | 'missing' | 'signin') {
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

export class Chat {
  messages = $state<Message[]>([]);
  pending = $state<Pending[]>([]);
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
  private skipSeen = false; // an older page brought a running reply: the next read does not wait
  private base = 0; // grows when the held page is replaced, so a late "older" answer is dropped
  private loadingOlder = false;
  private pumping = false;

  constructor(opts: ChatOptions = {}) {
    this.fetchImpl = opts.fetchImpl ?? ((...args) => fetch(...args));
    this.backoffMs = opts.backoffMs ?? 1000;
    this.timeoutMs = opts.timeoutMs ?? 30000;
    this.pending = loadUnsent();
  }

  /** Is the chat switched on? Asked until it is known to be; an answer that says neither changes nothing. */
  async probe(): Promise<void> {
    if (this.available) return;
    try {
      await this.read('limit=1', new AbortController().signal);
      this.available = true;
    } catch {
      // off, an older server, signed out or no connection: nothing is shown, and the page asks again later
    }
  }

  /** What a screen draws: the held messages, then what is still on its way. */
  get shown(): (Message | Pending)[] {
    return [...this.messages, ...this.pending];
  }

  /** The chat is on the screen: read, and follow the page's visibility. */
  open(): void {
    this.close();
    document.addEventListener('visibilitychange', this.onVisible);
    this.onVisible();
  }

  close(): void {
    document.removeEventListener('visibilitychange', this.onVisible);
    this.halt();
  }

  private onVisible = (): void => {
    if (document.visibilityState === 'hidden') return this.halt();
    if (this.ctl) return;
    this.status = 'loading';
    const ctl = (this.ctl = new AbortController());
    void this.loop(++this.run, ctl);
  };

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
          this.skipSeen = false;
          const rev = page.rev;
          this.take(page);
          this.noteCards(page);
          while (page.more && !page.reset) {
            page = await this.read(`after=${page.messages.at(-1)!.id}`, ctl.signal);
            this.take(page);
            this.noteCards(page);
          }
          this.seen = rev; // what changed while paging is read at once
        }
        fails = 0;
      } catch (err) {
        if (run !== this.run) return;
        if (err instanceof Ended) {
          this.status = err.status;
          if (err.status !== 'signin') this.available = false;
          this.halt();
          return;
        }
        this.status = 'offline'; // a lost connection, a timeout, any 5xx, whatever its body
        await sleep(Math.min(this.backoffMs * 2 ** fails++, 30000), ctl.signal);
      }
    }
  }

  /** Lowest of: the highest id held (0 when empty), and one below the lowest reply still running. */
  private after(): number {
    const running = this.messages.filter((m) => m.status === 'running').map((m) => m.id - 1);
    return Math.min(this.messages.at(-1)?.id ?? 0, ...running);
  }

  private async read(query: string, signal: AbortSignal): Promise<Page> {
    const page = await this.call<Page>(`/conversation/messages?${query}`, 'GET', undefined, signal);
    signal.throwIfAborted(); // the loop was stopped while this answer came in
    if (!Array.isArray(page?.messages) || typeof page.rev !== 'string') throw new Error('not a page');
    return page;
  }

  /**
   * One JSON call. Throws Ended for the answers that stop the chat (see Status) and an ApiAnswerError for any other
   * non-2xx answer. `redirect: 'manual'`: a redirect to a login on another origin is then a redirect, not a network error.
   */
  private async call<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
    const init: RequestInit = { method, redirect: 'manual', signal: AbortSignal.any([...(signal ? [signal] : []), AbortSignal.timeout(this.timeoutMs)]) };
    // The server asks for the type on every POST, also without a body.
    if (method !== 'GET') init.headers = { 'Content-Type': 'application/json' };
    if (body !== undefined) init.body = JSON.stringify(body);
    const res = await this.fetchImpl(path, init);
    if (res.type === 'opaqueredirect' || (res.status >= 300 && res.status < 400) || res.status === 401 || res.status === 403) {
      throw new Ended('signin');
    }
    const parsed = await res.json().catch(() => undefined);
    if (res.status === 404 || res.status === 405) throw new Ended(parsed?.error?.code === 'CHAT_OFF' ? 'off' : 'missing');
    if (!res.ok) throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status, body: parsed }) as ApiAnswerError;
    if (parsed === undefined) throw new Ended('signin'); // the login proxy's page in a 200
    return parsed;
  }

  /** Put a page in its place by id. A reset (or the first read) drops what is held. */
  private take(page: Page, replace = page.reset): void {
    if (replace) {
      this.base++;
      this.hasOlder = page.more;
      this.messages = [];
    }
    this.hold(page.messages);
    this.status = 'live';
    this.available = true;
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
    const before = this.pending.length;
    this.pending = this.pending.filter((p) => !shown.has(p.clientId));
    saveUnsent(this.pending);
    if (this.pending.length < before) void this.pump(); // it had arrived after all: those behind it may go
  }

  /** Older messages, from one below the lowest id held. */
  async loadOlder(): Promise<void> {
    const lowest = this.messages[0]?.id;
    if (!this.hasOlder || lowest === undefined || this.loadingOlder) return;
    this.loadingOlder = true;
    const base = this.base;
    try {
      const page = await this.read(`before=${lowest}`, new AbortController().signal);
      if (base !== this.base) return; // a reset emptied the list meanwhile
      this.take(page);
      if (!page.reset) this.hasOlder = page.more;
      if (page.messages.some((m) => m.status === 'running')) {
        // The waiting read asks from above this reply: begin again below it, without waiting.
        this.skipSeen = true;
        if (this.ctl) {
          this.halt();
          this.onVisible();
        }
      }
    } catch {
      // the screen may ask again; the loop finds a lost login or a switched-off chat by itself
    } finally {
      this.loadingOlder = false;
    }
  }

  /** The text shows at once; the server's message replaces it, matched by client_id. */
  send(text: string): void {
    if (!text.trim()) return;
    this.pending.push({ clientId: crypto.randomUUID(), text, state: 'sending', final: false, error: '' });
    saveUnsent(this.pending);
    void this.pump();
  }

  /** Send a failed message again under the same client_id: the server never makes it twice. */
  retry(clientId: string): void {
    const p = this.pending.find((q) => q.clientId === clientId);
    if (p?.state !== 'failed' || p.final) return;
    p.state = 'sending';
    void this.pump();
  }

  /** Drop a message that failed for good (for example too long), or one the owner no longer wants to send. */
  discard(clientId: string): void {
    this.pending = this.pending.filter((p) => p.clientId !== clientId);
    saveUnsent(this.pending);
    void this.pump(); // those behind it may go now
  }

  /** One send at a time, oldest first: wait for each 202. A failed one that can still work blocks those behind it. */
  private async pump(): Promise<void> {
    if (this.pumping) return;
    this.pumping = true;
    try {
      for (let p; (p = this.pending.find((q) => q.state !== 'sent' && !q.final)) && p.state === 'sending'; ) await this.post(p);
    } finally {
      this.pumping = false;
    }
  }

  private async post(p: Pending): Promise<void> {
    try {
      const answer = await this.call<{ new?: boolean }>('/conversation/messages', 'POST', { text: p.text, client_id: p.clientId });
      // `{"new": true}` (the text was /new) makes no message to wait for. The reply id of a 202 is not kept: it is not a message held.
      if (answer?.new) this.discard(p.clientId);
      else {
        p.state = 'sent';
        saveUnsent(this.pending);
      }
    } catch (err) {
      p.state = 'failed'; // the message stays, to send again with the same client_id
      p.error = '';
      if (err instanceof Ended) this.status = err.status;
      else if ((err as ApiAnswerError).status) {
        const { status, body } = err as ApiAnswerError & { body?: { error?: { message?: string } } };
        p.final = status! < 500 && status !== 429; // any other 4xx
        p.error = body?.error?.message ?? `HTTP ${status}`;
      } else p.error = 'No answer. Send it again.'; // it may have arrived: the same client_id makes that safe
    }
  }

  /** Stop a reply. False when it cannot be stopped from here (Telegram) or nothing answered. */
  async stop(id: number): Promise<boolean> {
    return this.ok(this.call(`/conversation/messages/${id}/stop`, 'POST'));
  }

  /**
   * The next message starts a new chat; the "new" marker arrives through the loop. Repeated with the same id when
   * nothing answered, which the server counts once; false when that did not help either. Nothing is sent meanwhile, and
   * what was written meanwhile for the new chat does not go into the old one by itself.
   */
  async startNew(): Promise<boolean> {
    if (this.pumping) return false;
    this.pumping = this.starting = true;
    const body = { client_id: crypto.randomUUID() };
    const earlier = new Set(this.pending.map((p) => p.clientId));
    let started = false;
    try {
      for (const pause of [0, 1, 4]) {
        await sleep(pause * this.backoffMs, new AbortController().signal);
        try {
          await this.call('/conversation/new', 'POST', body);
          return (started = true);
        } catch (err) {
          if (err instanceof Ended) this.status = err.status;
          const refused = (err as ApiAnswerError).status;
          if (err instanceof Ended || (refused && refused < 500 && refused !== 429)) return false;
        }
      }
      return false;
    } finally {
      if (!started) {
        for (const p of this.pending) {
          if (p.state !== 'sending' || earlier.has(p.clientId)) continue;
          p.state = 'failed';
          p.error = 'The new chat did not start. Send again puts it in this one.';
        }
        saveUnsent(this.pending);
      }
      this.pumping = this.starting = false;
      void this.pump();
    }
  }

  private async ok(answer: Promise<unknown>): Promise<boolean> {
    try {
      await answer;
      return true;
    } catch (err) {
      if (err instanceof Ended) this.status = err.status;
      return false;
    }
  }
}

// "Sign in" reloads the page, so what has not reached the server is kept for this tab, with its client_id.
const UNSENT = 'nous.chat.unsent';

function saveUnsent(pending: Pending[]): void {
  try {
    const unsent = pending.filter((p) => p.state !== 'sent').map(({ clientId, text }) => ({ clientId, text }));
    if (unsent.length) sessionStorage.setItem(UNSENT, JSON.stringify(unsent));
    else sessionStorage.removeItem(UNSENT);
  } catch {
    // no storage: a reload loses it
  }
}

function loadUnsent(): Pending[] {
  try {
    const kept = JSON.parse(sessionStorage.getItem(UNSENT) ?? '[]') as { clientId: string; text: string }[];
    return kept.map((p) => ({ ...p, state: 'failed', final: false, error: '' }));
  } catch {
    return [];
  }
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const t = setTimeout(resolve, ms);
    signal.addEventListener('abort', () => (clearTimeout(t), resolve()), { once: true });
  });
}

export const chat = new Chat();
