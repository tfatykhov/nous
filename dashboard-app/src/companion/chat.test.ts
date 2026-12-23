import { describe, it, expect, afterEach } from 'vitest';
import { Chat, type Message } from './chat.svelte';

// A fake server that follows docs/reference/companion-chat.md: ids by order, `rev` = "epoch-count", a read with `after`
// and the current `seen` waits for a change, a read without `seen` never waits, a repeated client_id gives the first
// reply id, four running replies are the most.
type Intercept = (req: { method: string; q: URLSearchParams }) => Response | 'lost' | undefined;

class Server {
  epoch = 1;
  count = 0;
  nextId = 1;
  msgs: Message[] = [];
  waiting: { wake: () => void; fail: (e: unknown) => void }[] = [];
  mode: 'on' | 'off' | 'nowhere' | 'forbidden' | 'login' | 'redirect' | 'down' | 'html502' = 'on';
  reads: URLSearchParams[] = [];
  answers: Page[] = []; // what each read was answered with
  posts: { client_id?: string; text: string }[] = [];
  open = 0; // POSTs in flight
  maxOpen = 0;
  news: string[] = []; // the client_id of each New chat
  cards: string[] | undefined; // open_surfaces; undefined: a server that does not name them
  postDelay = 0;
  failNext: ('lost' | 429 | 503 | 413)[] = []; // for the next sends: 'lost' = made, but the answer never arrives
  intercept: Intercept | null = null; // answers a read or a send by itself, once per call it returns something for
  held = false; // new messages do not wake the waiting reads until release()
  readTimes: number[] = [];

  get rev() {
    return `${this.epoch}-${this.count}`;
  }
  note() {
    this.count++;
    if (!this.held) this.waiting.splice(0).forEach((w) => w.wake());
  }
  release() {
    this.held = false;
    this.waiting.splice(0).forEach((w) => w.wake());
  }
  add(role: string, text: string, extra: Partial<Message> = {}): Message {
    const m: Message = {
      id: this.nextId++, role, origin: 'companion', status: 'done', reply_to: null, client_id: null,
      session: role === 'new' ? null : 's1', at: '2026-12-22T10:00:00+00:00', activity: null,
      parts: role === 'new' ? [] : [{ type: 'text', text }], ...extra,
    };
    this.msgs.push(m);
    return m;
  }
  fill(n: number) {
    for (let i = 0; i < n; i++) this.add(i % 2 ? 'assistant' : 'user', `m${this.nextId}`);
    this.note();
  }
  get(id: number) {
    return this.msgs.find((m) => m.id === id)!;
  }
  grow(id: number, more: string) {
    this.get(id).parts[0].text += more;
    this.note();
  }
  finish(id: number) {
    Object.assign(this.get(id), { status: 'done', activity: null });
    this.note();
  }
  /** The process restarts: connections drop, a running reply is read as interrupted, the epoch is new. */
  restart() {
    this.epoch++;
    this.count = 0;
    this.msgs.filter((m) => m.status === 'running').forEach((m) => Object.assign(m, { status: 'interrupted', activity: null }));
    this.waiting.splice(0).forEach((w) => w.fail(new TypeError('connection lost')));
  }

  fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = new URL(String(input), 'http://x');
    const method = init?.method ?? 'GET';
    const json = (body: unknown, status = 200) =>
      new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
    const err = (status: number, code: string) => json({ error: { code, message: `${code} text` } }, status);
    if (method === 'GET') this.readTimes.push(Date.now());
    if (this.mode === 'login') return new Response('<html>Sign in</html>', { status: 200, headers: { 'content-type': 'text/html' } });
    if (this.mode === 'redirect') return { type: 'opaqueredirect', status: 0, ok: false } as Response; // what fetch gives for redirect: 'manual'
    if (this.mode === 'forbidden') return json({ error: 'forbidden' }, 403);
    if (this.mode === 'off') return err(404, 'CHAT_OFF');
    if (this.mode === 'nowhere') return new Response('Not found', { status: 404 });
    if (this.mode === 'down') return err(503, 'DOWN');
    if (this.mode === 'html502') return new Response('<html>Bad gateway</html>', { status: 502 });
    const taken = this.intercept?.({ method, q: url.searchParams });
    if (taken === 'lost') throw new TypeError('connection lost');
    if (taken) {
      this.intercept = null;
      return taken;
    }

    if (method === 'POST') {
      if (url.pathname === '/conversation/new') {
        const { client_id } = JSON.parse(String(init!.body)) as { client_id: string };
        this.news.push(client_id);
        const fail = this.failNext.shift();
        if (fail === 503) return err(503, 'NOT_SAVED');
        if (!this.msgs.some((m) => m.client_id === client_id)) this.add('new', '', { client_id });
        this.note();
        if (fail === 'lost') throw new TypeError('connection lost');
        return json({ ok: true }, 202);
      }
      const stop = url.pathname.match(/^\/conversation\/messages\/(\d+)\/stop$/);
      if (stop) {
        const m = this.get(Number(stop[1]));
        if (m?.origin === 'telegram') return err(409, 'TELEGRAM_REPLY');
        if (m?.status === 'running') this.finish(m.id);
        return json({ ok: true });
      }
      const body = JSON.parse(String(init!.body));
      this.posts.push(body);
      this.maxOpen = Math.max(this.maxOpen, ++this.open);
      try {
        if (this.postDelay) await wait(this.postDelay);
        const fail = this.failNext.shift();
        if (fail === 429) return err(429, 'BUSY');
        if (fail === 503) return err(503, 'NOT_SAVED');
        if (fail === 413) return err(413, 'TOO_LONG');
        const asked = this.msgs.find((u) => u.client_id === body.client_id);
        let reply = this.msgs.find((m) => m.role === 'assistant' && m.reply_to === asked?.id);
        if (!reply) {
          if (this.msgs.filter((m) => m.status === 'running').length >= 4) return err(429, 'BUSY');
          const q = this.add('user', body.text, { client_id: body.client_id ?? null });
          reply = this.add('assistant', '', { status: 'running', reply_to: q.id, activity: { state: 'waiting' } });
          this.note();
        }
        if (fail === 'lost') throw new TypeError('connection lost');
        return json({ id: reply.id }, 202);
      } finally {
        this.open--;
      }
    }

    const q = url.searchParams;
    this.reads.push(q);
    const after = q.has('after') ? Number(q.get('after')) : null;
    if (after !== null && q.get('seen') === this.rev) {
      await new Promise<void>((wake, fail) => {
        const w = { wake, fail };
        this.waiting.push(w);
        init?.signal?.addEventListener('abort', () => {
          this.waiting = this.waiting.filter((x) => x !== w);
          fail(new DOMException('aborted', 'AbortError'));
        });
      });
      if (this.mode !== 'on') return this.fetch(input, init);
    }
    const limit = Math.min(Math.max(Number(q.get('limit') ?? 50), 1), 100);
    let rows = this.msgs.filter((m) => (after !== null ? m.id > after : q.has('before') ? m.id < Number(q.get('before')) : true));
    if (after === null) rows = rows.reverse();
    const more = rows.length > limit;
    rows = rows.slice(0, limit);
    if (after === null) rows.reverse();
    const page: Page = { rev: this.rev, reset: false, more, messages: structuredClone(rows), ...(this.cards && { open_surfaces: [...this.cards] }) };
    this.answers.push(page);
    return json(page);
  };

  /** The next read is answered with this newest page, as a reset. */
  resetTo(page: Message[], more = false) {
    this.intercept = ({ method }) =>
      method === 'GET' ? (this.msgs = [...page], new Response(JSON.stringify({ rev: this.rev, reset: true, more, messages: page }))) : undefined;
  }
}
interface Page { rev: string; reset: boolean; more: boolean; messages: Message[] }

const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));
async function until(cond: () => boolean, what = 'condition') {
  for (let i = 0; i < 400; i++) {
    if (cond()) return;
    await wait(5);
  }
  throw new Error(`timed out: ${what}`);
}

let open: Chat[] = [];
function start(server: Server, backoffMs = 5, timeoutMs = 30000) {
  const chat = new Chat({ fetchImpl: server.fetch as typeof fetch, backoffMs, timeoutMs });
  open.push(chat);
  chat.open();
  return chat;
}
afterEach(() => {
  sessionStorage.clear();
  open.forEach((c) => c.close());
  open = [];
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
});
const ids = (c: Chat) => c.messages.map((m) => m.id);
const range = (a: number, b: number) => Array.from({ length: b - a + 1 }, (_, i) => a + i);
const textOf = (m: Message) => m.parts.map((p) => p.text).join('');
const hide = (v: 'hidden' | 'visible') => {
  Object.defineProperty(document, 'visibilityState', { value: v, configurable: true });
  document.dispatchEvent(new Event('visibilitychange'));
};
/** A server with n messages and a chat that waits on it. */
async function live(n = 2) {
  const s = new Server();
  s.fill(n);
  const c = start(s);
  await until(() => c.status === 'live' && s.waiting.length === 1);
  return { s, c };
}

describe('reading', () => {
  it('follows a reply that grows, and replaces the sent text by the server message once', async () => {
    const { s, c } = await live();
    expect(ids(c)).toEqual([1, 2]);
    c.send('hello');
    expect(c.shown.at(-1)).toMatchObject({ text: 'hello', state: 'sending' }); // at once, before any answer
    await until(() => c.messages.length === 4);
    expect(c.pending).toEqual([]);
    expect(c.messages.filter((m) => textOf(m) === 'hello')).toHaveLength(1);

    const reply = c.messages[3];
    expect(reply.status).toBe('running');
    s.grow(reply.id, 'a');
    await until(() => textOf(c.messages[3]) === 'a');
    s.grow(reply.id, 'bc');
    await until(() => textOf(c.messages[3]) === 'abc');
    expect(s.reads.at(-1)!.get('after')).toBe(String(reply.id - 1)); // while it runs: one below its id
    s.finish(reply.id);
    await until(() => c.messages[3].status === 'done');
    await until(() => s.reads.at(-1)!.get('after') === String(reply.id)); // after it: the highest id
    expect(s.reads.at(-1)!.get('seen')).toBe(s.rev);
  });

  it('starts with the newest page (no parameters), then reads with seen and after = 0 on an empty chat', async () => {
    const s = new Server();
    const c = start(s);
    await until(() => c.status === 'live' && s.waiting.length === 1);
    expect([...s.reads[0].keys()]).toEqual([]);
    expect(s.reads[1].get('after')).toBe('0');
    expect(s.reads[1].get('seen')).toBe(s.rev);
  });

  it('pages a gap of more than one page after coming back, without seen, and keeps the first rev as seen', async () => {
    const { s, c } = await live(10);
    const seen0 = s.rev;
    hide('hidden');
    expect(s.waiting.length).toBe(0); // the waiting read was aborted
    const n = s.reads.length;
    s.fill(120);
    await wait(30);
    expect(s.reads.length).toBe(n); // nothing is read while hidden
    // a change while the last page is read
    let paged = 0;
    s.intercept = ({ method, q }) => (method === 'GET' && !q.has('seen') && ++paged === 2 ? (s.fill(1), undefined) : undefined);
    hide('visible');
    await until(() => c.messages.length === 131);
    expect(ids(c)).toEqual(range(1, 131));
    const rs = s.reads.slice(n);
    expect(rs[0].get('seen')).toBe(seen0); // the old seen came back
    expect(rs[0].get('after')).toBe('10'); // step 2, not step 1: the list was kept
    expect(rs[1].has('seen')).toBe(false);
    expect(rs[1].get('after')).toBe('60'); // the highest id of the page before
    expect(rs[2].has('seen')).toBe(false);
    expect(rs[2].get('after')).toBe('110');
    // the first page's rev is the next seen: it differs from the rev now, so the message that came meanwhile is read at once
    expect(rs[3].get('seen')).toBe(s.answers[s.answers.length - 4].rev);
    expect(rs[3].get('seen')).not.toBe(s.rev);
    await until(() => s.waiting.length === 1);
  });

  it('shows offline while the first read fails (any 5xx, whatever its body), then reads the newest page', async () => {
    const s = new Server();
    s.fill(3);
    s.mode = 'down';
    const c = start(s, 10);
    await until(() => s.readTimes.length >= 3);
    expect(c.status).toBe('offline');
    expect(c.messages).toEqual([]);
    s.mode = 'html502';
    const n = s.readTimes.length;
    await until(() => s.readTimes.length > n + 1);
    expect(c.status).toBe('offline');
    s.mode = 'on';
    await until(() => c.status === 'live');
    expect(ids(c)).toEqual([1, 2, 3]);
    expect(s.reads.every((q, i) => i === s.reads.length - 1 || q.size === 0)).toBe(true); // first read again, no seen
  });

  it('keeps the old seen when a page in the middle fails, and goes on from the highest id held', async () => {
    const { s, c } = await live(10);
    const seen0 = s.rev;
    const n = s.reads.length;
    let paged = 0;
    s.intercept = ({ method, q }) => (method === 'GET' && !q.has('seen') && ++paged === 1 ? new Response('x', { status: 503 }) : undefined);
    s.fill(120);
    await until(() => c.messages.length === 130);
    expect(ids(c)).toEqual(range(1, 130));
    const reads = s.reads.slice(n - 1); // the read that was waiting is the first page
    expect([reads[0].get('after'), reads[0].get('seen')]).toEqual(['10', seen0]); // page 1 (50 messages)
    // page 2 failed (the fake does not count what it answers by itself); step 2 again: the old seen, page 1 stays
    expect([reads[1].get('after'), reads[1].get('seen')]).toEqual(['60', seen0]);
    expect(paged).toBe(1);
    await until(() => s.waiting.length === 1);
  });

  it('reads on from the oldest running reply while newer messages are held, and does not loop on it', async () => {
    const s = new Server();
    s.add('user', 'q');
    s.add('assistant', '', { status: 'running', reply_to: 1 });
    s.note();
    const c = start(s);
    await until(() => c.status === 'live' && s.waiting.length === 1);
    s.fill(120);
    await until(() => c.messages.length === 122);
    await until(() => s.waiting.length === 1);
    expect(s.reads.length).toBeLessThan(12); // nothing changed, so the read waits
    expect(s.reads.at(-1)!.get('after')).toBe('1');
    s.finish(2);
    await until(() => s.reads.at(-1)?.get('after') === '122');
    expect(textOf(c.messages[1])).toBe('');
    expect(c.messages[1].status).toBe('done');
  });

  it('survives a restart in the middle of a reply: no reset, the reply is interrupted', async () => {
    const { s, c } = await live();
    c.send('go');
    await until(() => c.messages.length === 4);
    s.grow(4, 'half');
    await until(() => textOf(c.messages[3]) === 'half');
    s.restart();
    await until(() => c.messages[3].status === 'interrupted');
    await until(() => c.status === 'live');
    expect(ids(c)).toEqual([1, 2, 3, 4]);
    expect(textOf(c.messages[3])).toBe('half');
    expect(s.reads.at(-1)!.get('seen')).toBe(s.rev);
  });

  it('shows 503 on reads as offline, with a pause that grows, and comes back live', async () => {
    const s = new Server();
    s.fill(2);
    const c = start(s, 20);
    await until(() => c.status === 'live' && s.waiting.length === 1);
    s.mode = 'down';
    s.note();
    await until(() => s.readTimes.length >= 7);
    expect(c.status).toBe('offline');
    const t = s.readTimes.slice(-4); // pauses of about 40, 80, 160 ms
    const gaps = t.slice(1).map((x, i) => x - t[i]);
    expect(gaps[2]).toBeGreaterThan(gaps[0] * 1.5);
    s.mode = 'on';
    await until(() => c.status === 'live');
    expect(ids(c)).toEqual([1, 2]);
  });

  it('times out a read that never answers and reads again', async () => {
    const s = new Server();
    s.fill(1);
    const c = start(s, 5, 40);
    await until(() => c.status === 'live');
    const before = s.reads.length;
    await until(() => s.reads.length >= before + 2); // every waiting read is cut after 40 ms
    expect(c.status).toBe('offline');
  });

  it('keeps what it holds and what it saw when the chat leaves the screen, and goes on at step 2', async () => {
    const { s, c } = await live(3);
    hide('hidden');
    s.fill(2);
    hide('visible');
    expect(c.status).toBe('loading');
    await until(() => c.messages.length === 5);
    const back = s.reads.find((q, i) => i > 1 && q.get('after') === '3')!;
    expect(back.has('seen')).toBe(true);
    await until(() => s.waiting.length === 1);
  });

  it('holds values it does not know as they are, and reads on', async () => {
    const s = new Server();
    s.add('robot', 'beep', { origin: 'carrier pigeon', status: 'dreaming', activity: { state: 'conjuring' }, extra: 1 } as Partial<Message>);
    s.add('assistant', 'x', { parts: [{ type: 'hologram', depth: 3 }, { type: 'text', text: 'hi' }] });
    s.note();
    const c = start(s);
    await until(() => c.status === 'live' && s.waiting.length === 1);
    expect(c.messages[0]).toMatchObject({ role: 'robot', status: 'dreaming', origin: 'carrier pigeon', activity: { state: 'conjuring' } });
    expect(c.messages[1].parts[0]).toEqual({ type: 'hologram', depth: 3 });
    expect(s.reads.at(-1)!.get('after')).toBe('2'); // an unknown status is not running
    s.add('assistant', 'y');
    s.note();
    await until(() => c.messages.length === 3);
  });
});

describe('what ends the loop', () => {
  async function ends(mode: Server['mode'], status: Chat['status']) {
    const { s, c } = await live();
    s.mode = mode;
    s.note();
    await until(() => c.status === status);
    const n = s.reads.length;
    await wait(40);
    expect(s.reads.length).toBe(n); // no read after it
    expect(ids(c)).toEqual([1, 2]);
    return { s, c };
  }

  it('CHAT_OFF: stops and says the chat is off', async () => {
    await ends('off', 'off');
  });
  it('a 404 without CHAT_OFF: the route is not there', async () => {
    await ends('nowhere', 'missing');
  });
  it('403: sign in', async () => {
    await ends('forbidden', 'signin');
  });
  it('a redirect: sign in, not offline', async () => {
    await ends('redirect', 'signin');
  });
  it('a login page in a 200: sign in, not an error to read again', async () => {
    const { s, c } = await ends('login', 'signin');
    // and a send answered by the login page is kept
    c.send('hi');
    await until(() => c.pending[0]?.state === 'failed');
    expect(c.pending[0].final).toBe(false);
    expect(c.status).toBe('signin');
    expect(s.posts).toHaveLength(0);
  });

  it('starts again when the chat comes back on the screen', async () => {
    const { s, c } = await ends('off', 'off');
    s.mode = 'on';
    hide('hidden');
    hide('visible');
    await until(() => c.status === 'live');
  });

  it('stops reading while the page is hidden', async () => {
    const { s } = await live(3);
    hide('hidden');
    const n = s.reads.length;
    s.fill(2);
    await wait(40);
    expect(s.reads.length).toBe(n);
  });
});

describe('reset and older messages', () => {
  it('drops what it holds on reset (step 2) and uses the page as a first read', async () => {
    const { s, c } = await live(60);
    expect(c.hasOlder).toBe(true);
    await c.loadOlder();
    expect(c.messages.length).toBe(60);
    expect(c.hasOlder).toBe(false);
    s.resetTo([s.add('user', 'new page')], true);
    s.note();
    await until(() => c.messages.length === 1);
    expect(textOf(c.messages[0])).toBe('new page');
    expect(c.hasOlder).toBe(true); // `more` now means older messages
    await until(() => s.waiting.length === 1);
    expect(s.reads.at(-1)!.get('after')).toBe('61');
  });

  it('a reset in a later page stops the paging and drops what was held', async () => {
    const { s, c } = await live(10);
    s.fill(120);
    let paged = 0;
    s.intercept = ({ method, q }) => {
      if (method !== 'GET' || q.has('seen') || ++paged < 2) return undefined;
      s.resetTo([s.add('user', 'fresh')]);
      return undefined;
    };
    await until(() => c.messages.length === 1);
    expect(textOf(c.messages[0])).toBe('fresh');
    await until(() => s.waiting.length === 1);
  });

  it('loads older messages from one below the lowest id', async () => {
    const { s, c } = await live(120);
    expect(ids(c)[0]).toBe(71);
    expect(c.hasOlder).toBe(true);
    await c.loadOlder();
    expect(s.reads.at(-1)!.get('before')).toBe('71');
    expect(ids(c)[0]).toBe(21);
    await c.loadOlder();
    expect(ids(c)[0]).toBe(1);
    expect(c.hasOlder).toBe(false);
    expect(c.messages).toHaveLength(120);
  });

  it('throws away an older page when a reset emptied the list after it was asked for', async () => {
    const { s, c } = await live(120);
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const orig = s.fetch;
    s.fetch = async (input, init) => {
      const res = await orig(input, init);
      if (String(input).includes('before=')) await gate;
      return res;
    };
    (c as unknown as { fetchImpl: typeof fetch }).fetchImpl = s.fetch as typeof fetch;
    const older = c.loadOlder();
    await wait(10);
    s.resetTo([s.add('user', 'fresh')]);
    s.note();
    await until(() => c.messages.length === 1);
    release();
    await older;
    expect(c.messages.map(textOf)).toEqual(['fresh']);
  });

  it('leaves seen out of the next read once when an older page brings a running reply', async () => {
    const s = new Server();
    s.add('user', 'q');
    s.add('assistant', '', { status: 'running', reply_to: 1 });
    s.fill(100); // ids 3..102: the newest page (53..102) holds no running reply, the oldest page does
    const c = start(s);
    await until(() => c.status === 'live' && s.waiting.length === 1);
    expect(ids(c)[0]).toBe(53);
    await c.loadOlder();
    await c.loadOlder();
    expect(c.messages.some((m) => m.status === 'running')).toBe(true);
    // at once, not only when the waiting read ends
    await until(() => s.reads.some((q) => q.get('after') === '1' && !q.has('seen')));
    await until(() => s.waiting.length === 1);
    expect(s.reads.at(-1)!.get('seen')).toBe(s.rev); // and then seen again
  });

  it('reads that reply at once also when the page was hidden meanwhile', async () => {
    const s = new Server();
    s.add('user', 'q');
    s.add('assistant', '', { status: 'running', reply_to: 1 });
    s.fill(60);
    const c = start(s);
    await until(() => c.status === 'live' && s.waiting.length === 1);
    hide('hidden');
    await c.loadOlder();
    const before = s.reads.length;
    hide('visible');
    await until(() => s.reads.length > before);
    expect([s.reads[before].get('after'), s.reads[before].has('seen')]).toEqual(['1', false]);
  });

  it('knows the open cards of each page while it reads several', async () => {
    const { s, c } = await live();
    s.cards = ['a'];
    hide('hidden');
    s.fill(120);
    let pages = 0;
    let between: string[] = [];
    s.intercept = ({ method }) => {
      if (method === 'GET' && ++pages === 2) {
        between = [...(c.openCards ?? [])]; // the first page is in, the second is being asked for
        s.cards = ['b'];
      }
      return undefined;
    };
    hide('visible');
    await until(() => c.openCards?.has('b') === true);
    expect(between).toEqual(['a']);
  });
});

describe('sending', () => {
  it('keeps a message whose answer was lost, sends it again under the same client_id, never twice', async () => {
    const { s, c } = await live();
    s.held = true; // the loop does not show the message before the retry
    s.failNext.push('lost');
    c.send('once');
    await until(() => c.pending[0]?.state === 'failed');
    expect(c.pending[0].error).toBe('No answer. Send it again.');
    expect(c.pending[0].final).toBe(false);
    c.retry(c.pending[0].clientId);
    await until(() => c.pending[0]?.state === 'sent');
    s.release();
    await until(() => c.pending.length === 0);
    expect(c.messages.filter((m) => textOf(m) === 'once')).toHaveLength(1);
    expect(c.messages.filter((m) => m.role === 'assistant')).toHaveLength(2); // 1 filled, 1 sent
    expect(s.posts).toHaveLength(2);
    expect(s.posts[0].client_id).toBe(s.posts[1].client_id);
  });

  it('shows a message whose answer was lost when the loop reads it first', async () => {
    const { s, c } = await live();
    s.failNext.push('lost');
    c.send('once');
    await until(() => c.messages.some((m) => textOf(m) === 'once') && c.pending.length === 0);
    expect(c.messages.filter((m) => textOf(m) === 'once')).toHaveLength(1);
  });

  it('waits for the 202 of the first message before the second goes out', async () => {
    const { s, c } = await live();
    s.postDelay = 20;
    c.send('one');
    c.send('two');
    expect(c.pending.map((p) => p.text)).toEqual(['one', 'two']);
    expect(new Set(c.pending.map((p) => p.clientId)).size).toBe(2);
    await until(() => c.messages.length === 6);
    expect(s.maxOpen).toBe(1);
    expect(s.posts.map((p) => p.text)).toEqual(['one', 'two']);
    expect(c.pending).toEqual([]);
    expect(c.messages.slice(2).filter((m) => m.role === 'user').map(textOf)).toEqual(['one', 'two']);
  });

  it('keeps the second message behind a first one that failed, until the first is sent or removed', async () => {
    const { s, c } = await live();
    s.failNext.push(503);
    c.send('one');
    c.send('two');
    await until(() => c.pending[0]?.state === 'failed');
    await wait(30);
    expect(s.posts.map((p) => p.text)).toEqual(['one']);
    c.retry(c.pending[0].clientId);
    await until(() => c.messages.length === 6);
    expect(s.posts.map((p) => p.text)).toEqual(['one', 'one', 'two']);
    expect(c.messages.slice(2).filter((m) => m.role === 'user').map(textOf)).toEqual(['one', 'two']);
  });

  it('keeps a message after 429 and 503, and a final 4xx is not sent again but lets the next one go', async () => {
    const { s, c } = await live();
    s.failNext.push(429, 503, 413);
    c.send('a');
    await until(() => c.pending[0]?.state === 'failed');
    expect(c.pending[0]).toMatchObject({ final: false, error: 'BUSY text' });
    c.retry(c.pending[0].clientId);
    await until(() => c.pending[0]?.error === 'NOT_SAVED text');
    expect(c.pending[0].final).toBe(false);
    c.retry(c.pending[0].clientId); // 413: final
    await until(() => c.pending[0]?.final === true);
    const n = s.posts.length;
    c.retry(c.pending[0].clientId);
    await wait(30);
    expect(s.posts.length).toBe(n);
    c.send('b'); // goes out although the first one stays
    await until(() => c.messages.some((m) => textOf(m) === 'b'));
    c.discard(c.pending[0].clientId);
    expect(c.pending).toEqual([]);
  });

  it('keeps the message when the chat is off, with the same client_id for later', async () => {
    const { s, c } = await live();
    s.mode = 'off';
    c.send('later');
    await until(() => c.status === 'off');
    expect(c.pending[0]).toMatchObject({ state: 'failed', final: false });
    s.mode = 'on';
    s.held = true;
    c.retry(c.pending[0].clientId);
    await until(() => c.pending[0]?.state === 'sent');
    expect(s.posts[0].client_id).toBe(c.pending[0].clientId);
  });

  it('does not count the id of the 202 among the messages it holds', async () => {
    const { s, c } = await live();
    s.held = true;
    c.send('hi');
    await until(() => c.pending[0]?.state === 'sent');
    expect(ids(c)).toEqual([1, 2]); // the user message is 3, the reply 4: neither is held yet
    s.release();
    await until(() => c.messages.length === 4);
    expect(ids(c)).toEqual([1, 2, 3, 4]);
    expect(s.reads.every((q) => q.get('after') !== '4' || q.get('seen') !== null)).toBe(true);
  });

  it('shows no message for /new, which the server answers with {"new": true}', async () => {
    const { s, c } = await live();
    s.intercept = ({ method }) => (method === 'POST' ? new Response('{"new": true}', { status: 202 }) : undefined);
    c.send('/new');
    await until(() => s.posts.length === 1 || c.pending.length === 0);
    await until(() => c.pending.length === 0);
  });

  it('stops a reply and starts a new chat, with the type header on a POST without a body', async () => {
    const { s, c } = await live();
    c.send('x');
    await until(() => c.messages.length === 4);
    const seen: (string | undefined)[] = [];
    const orig = s.fetch;
    s.fetch = (input, init) => (seen.push((init?.headers as Record<string, string> | undefined)?.['Content-Type']), orig(input, init));
    (c as unknown as { fetchImpl: typeof fetch }).fetchImpl = s.fetch as typeof fetch;
    expect(await c.stop(4)).toBe(true);
    await until(() => c.messages[3].status === 'done');
    expect(await c.startNew()).toBe(true);
    await until(() => c.messages.at(-1)?.role === 'new');
    expect(seen.filter((h) => h === 'application/json')).toHaveLength(2);
  });

  it('repeats a New chat that was not answered, under one id, and lets no message overtake it', async () => {
    const { s, c } = await live();
    s.failNext = ['lost', 503];
    const started = c.startNew();
    c.send('the first of the new chat');
    expect(await started).toBe(true);
    await until(() => s.posts.length === 1 && c.messages.at(-1)?.role === 'assistant');
    expect(s.news).toHaveLength(3);
    expect(new Set(s.news).size).toBe(1);
    expect(c.messages.slice(-3).map((m) => m.role)).toEqual(['new', 'user', 'assistant']);
  });

  it('does not put what was written for a new chat into the old one when the new chat did not start', async () => {
    const { s, c } = await live();
    s.failNext = [503, 503, 503];
    const started = c.startNew();
    c.send('for the new chat');
    expect(await started).toBe(false);
    await wait(30);
    expect(s.posts).toHaveLength(0);
    expect(c.pending.map((p) => [p.text, p.state, p.final])).toEqual([['for the new chat', 'failed', false]]);
    c.retry(c.pending[0].clientId); // the owner's own choice
    await until(() => s.posts.length === 1);
  });

  it('sends what waits behind a message once the loop shows that this one had arrived', async () => {
    const { s, c } = await live();
    s.held = true; // the loop does not see it before the answer is lost
    s.failNext = ['lost'];
    c.send('one');
    c.send('two');
    await until(() => c.pending[0]?.state === 'failed');
    expect(s.posts).toHaveLength(1);
    s.release();
    await until(() => s.posts.length === 2 && c.pending.length === 0);
    expect(s.posts.map((p) => p.text)).toEqual(['one', 'two']);
  });

  it('gives a New chat up after three tries, and at once when the login has run out', async () => {
    const { s, c } = await live();
    s.failNext = [503, 503, 503, 503];
    expect(await c.startNew()).toBe(false);
    expect(s.news).toHaveLength(3);
    s.mode = 'forbidden';
    expect(await c.startNew()).toBe(false);
    expect([s.news.length, c.status]).toEqual([3, 'signin']);
    s.mode = 'on'; // signed in again: the word of the last try does not count for this one
    s.failNext = ['lost'];
    expect(await c.startNew()).toBe(true);
    expect(s.news).toHaveLength(5);
  });

  it('asks for one new chat at a time, and knows no open cards from a server that names none', async () => {
    const { s, c } = await live();
    const first = c.startNew();
    expect(c.starting).toBe(true);
    expect(await c.startNew()).toBe(false);
    expect(await first).toBe(true);
    expect([c.starting, s.news.length, c.openCards]).toEqual([false, 1, null]);
  });

  it('knows the open cards from the newest answer of the loop, not from older messages', async () => {
    const s = new Server();
    for (let i = 0; i < 60; i++) s.add('user', `m${i}`);
    s.cards = ['a', 'b'];
    const c = start(s);
    await until(() => c.openCards?.size === 2);
    s.cards = ['b'];
    s.note();
    await until(() => c.openCards?.has('a') === false);
    s.cards = ['a', 'b']; // an older page that comes in late
    await c.loadOlder();
    expect([...c.openCards!]).toEqual(['b']);
  });

  it('says false when a reply cannot be stopped', async () => {
    const { s, c } = await live();
    s.add('assistant', '', { origin: 'telegram', status: 'running' });
    expect(await c.stop(3)).toBe(false);
  });

  it('asks for redirects by hand, so that one to a login page is not taken for a lost connection', async () => {
    const asked: RequestInit[] = [];
    const c = new Chat({
      fetchImpl: (async (_url: string, init: RequestInit) => {
        asked.push(init);
        return { type: 'opaqueredirect', status: 0, ok: false, json: async () => ({}) } as unknown as Response;
      }) as typeof fetch,
    });
    expect(await c.startNew()).toBe(false);
    expect([asked[0].redirect, c.status]).toEqual(['manual', 'signin']);
  });
});
