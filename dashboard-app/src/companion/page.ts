import { askNous, questionText } from './pageAsk';

export type Question = { text: string; decide: (send: boolean) => void };
type AskOptions = {
  surface: string;
  version: number;
  available: () => boolean;
  lastPress: () => number;
  busy: () => boolean;
  online: () => boolean;
  show: (question: Question | null) => void;
  status: (line: string) => void;
};

// The inner window is opaque. Trust its WindowProxy for this opening only.
export interface PageLink { id: string; label: string; url: string }
export type PageStatus = 'loading' | 'ready' | 'late' | 'stopped' | 'unavailable';

export function supportsPage(agent: string) {
  const version = /(?:^|\s)(?:Chrome|Chromium)\/(\d{3,4})(?=\.|\s|$)/.exec(agent);
  return !!version && Number(version[1]) >= 156;
}

export function pageLink(links: unknown, id: unknown): PageLink | null {
  if (typeof id !== 'string' || !Array.isArray(links)) return null;
  const link = links.find(l => l?.id === id);
  if (typeof link?.url !== 'string' || typeof link.label !== 'string') return null;
  try {
    const url = new URL(link.url);
    return url.protocol === 'https:' && !url.username && !url.password
      ? { id, label: link.label, url: url.href } : null;
  } catch { return null; }
}

export function dataAge(meta: unknown, checkedAt = '', failed = false) {
  const { composedAt, live } = (meta ?? {}) as { composedAt?: string; live?: boolean };
  const checked = new Date(checkedAt);
  const composed = new Date(composedAt ?? '');
  const date = checked.getTime() > (composed.getTime() || 0) ? checked : composed;
  if (failed) return 'Could not update.' + (Number.isFinite(date.getTime())
    ? ' Data from ' + date.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) : '');
  if (!Number.isFinite(date.getTime())) return live ? 'Live data' : 'Fixed content';
  return live
    ? 'Live data, updated ' + date.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })
    : 'Fixed content from ' + date.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
}

export function connectPage(frame: HTMLIFrameElement, view: {
  reads?: ReadOptions;
  asks?: AskOptions;
  status: (status: PageStatus) => void;
  height: (value: number) => void;
  link: (id: string) => void;
  error: (message: string) => void;
}) {
  let ready = false, missed = 0, errors = 0, loaded = false;
  let next = 0, pending: ReturnType<typeof setTimeout> | undefined;
  let latest: unknown;
  const inner = () => frame.contentWindow?.frames[0];
  const send = (type: string, fields = {}) => inner()?.postMessage({ type, ...fields }, '*');
  const reads = view.reads && pageReads(view.reads, send);
  const lifetime = new AbortController();
  let canAsk = false, asking = false, confirming = false, allowedAt = 0;
  function ask(id: number, value: unknown) {
    if (!Number.isInteger(id) || id < 0 || id > 1e9) return;
    const refuse = (code: string) => send('answer', { id, ok: false, code });
    const options = view.asks;
    if (!canAsk || !options?.available()) return refuse('unavailable');
    const text = questionText(value);
    // Open and Refresh activate this document too. Canvas input can leave focus outside the frame.
    const pressed = document.activeElement === frame || performance.now() - options.lastPress() > 5000;
    if (!text || !navigator.userActivation?.isActive || !pressed) return refuse('refused');
    if (document.hidden || !ready || asking || options.busy()) return refuse('busy');
    if (!options.online()) return refuse('failed');
    if (Date.now() < allowedAt) return refuse('busy');
    confirming = asking = true;
    options.status('');
    options.show({ text, async decide(yes) {
      if (!confirming || lifetime.signal.aborted) return;
      confirming = false;
      options.show(null);
      if (!yes) {
        asking = false;
        allowedAt = Date.now() + 10000;
        return refuse('cancelled');
      }
      options.status('Nous is answering');
      let rejected = false;
      const result = await askNous(options.surface, options.version, text, lifetime.signal, () => rejected = true);
      if (lifetime.signal.aborted) return;
      asking = false;
      options.status(result.ok ? '' : rejected ? 'Your message was not sent.' : 'Nous did not answer. Look in the chat.');
      send('answer', { id, ...result });
    } });
  }
  const timeout = setTimeout(() => { if (!ready) view.status('late'); }, 10000);
  const ping = setInterval(() => {
    if (!ready || document.hidden) return;
    if (missed >= 3) return view.status('stopped');
    missed++;
    send('ping');
  }, 5000);
  function receive(event: MessageEvent) {
    if (!event.source || event.source !== inner() || event.origin !== 'null') return;
    const m = event.data;
    switch (m?.type) {
      case 'ask':
        ask(m.id, m.text);
        break;
      case 'query':
        if (loaded) reads?.query(m);
        break;
      case 'ready':
        reads?.ready();
        ready = true;
        clearTimeout(timeout);
        view.status('ready');
        break;
      case 'height':
        if (Number.isFinite(m.height)) view.height(Math.max(120, Math.min(4000, Math.round(m.height))));
        break;
      case 'link':
        if (!confirming && typeof m.id === 'string') view.link(m.id);
        break;
      case 'error':
        if (typeof m.message === 'string' && errors++ < 10) view.error(m.message.slice(0, 300));
        break;
      case 'pong':
        missed = 0;
        break;
    }
  }
  function theme() {
    const style = getComputedStyle(frame);
    return Object.fromEntries(['--bg', '--surface', '--text', '--muted', '--accent', '--border']
      .map(name => [name, style.getPropertyValue(name).trim()]));
  }
  function visibility() {
    reads?.visible();
    missed = 0;
    send('visible', { visible: !document.hidden });
  }
  function init() {
    if (!inner()) return view.status('unavailable');
    loaded = true;
    canAsk = !!view.asks?.available();
    const can = view.reads?.queries.length ? ['query'] : [];
    if (canAsk) can.push('ask');
    send('init', { data: latest, theme: theme(), ...(can.length ? { can } : {}) });
    visibility();
  }
  function flush() {
    pending = undefined;
    next = performance.now() + 250;
    send('data', { data: latest });
  }
  const observer = new MutationObserver(() => {
    if (loaded) send('theme', { theme: theme() });
  });
  for (let node = frame.parentElement; node; node = node.parentElement) {
    observer.observe(node, { attributes: true, attributeFilter: ['data-theme', 'class', 'style'] });
  }
  frame.addEventListener('load', init);
  window.addEventListener('message', receive);
  document.addEventListener('visibilitychange', visibility);
  return {
    reads,
    update(data: unknown) {
      latest = data;
      if (loaded && pending === undefined) pending = setTimeout(flush, Math.max(0, next - performance.now()));
    },
    destroy() {
      lifetime.abort();
      if (confirming) view.asks?.show(null);
      reads?.destroy();
      clearTimeout(timeout);
      clearTimeout(pending);
      clearInterval(ping);
      observer.disconnect();
      frame.removeEventListener('load', init);
      window.removeEventListener('message', receive);
      document.removeEventListener('visibilitychange', visibility);
    },
  };
}

type CallResult = { ok: boolean; status?: number; value?: unknown };
type Query = { id: number; query: string; inputs: Record<string, unknown> };
type ReadOptions = {
  interval: number;
  composedAt?: string;
  queries: string[];
  call: (name: string, args: Record<string, unknown>, signal: AbortSignal) => Promise<CallResult>;
  checked: (failed: boolean, at?: string) => void;
};

function pageReads(options: ReadOptions, send: (type: string, fields: object) => void) {
  const { interval, queries, call, checked } = options;
  const age = Date.now() - Date.parse(options.composedAt ?? '');
  let due = performance.now() + Math.max(0, interval - Math.max(0, Number.isFinite(age) ? age : interval));
  let online = false, ready = false, closed = false, manual = false, failures = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let updating: AbortController | undefined;
  let querying: AbortController | undefined;
  let started: number[] = [];
  const queue: (Query & { expires: number })[] = [];

  function schedule() {
    clearTimeout(timer);
    if (!interval || closed || manual || updating || !online || !ready || document.hidden || failures >= 3) return;
    timer = setTimeout(refresh, Math.max(0, due - performance.now()));
  }
  function record(result: CallResult) {
    if (closed) return;
    failures = result.ok ? 0 : failures + 1;
    due = performance.now() + interval;
    checked(!result.ok, (result.value as { checkedAt?: string })?.checkedAt);
    schedule();
  }
  async function refresh() {
    const controller = updating = new AbortController();
    const result = await call('app.refresh', { auto: true }, updating.signal).catch(() => ({ ok: false }));
    if (updating !== controller) return;
    updating = undefined;
    if (!manual) record(result);
  }

  function refuse(id: number, code: string) {
    send('answer', { id, ok: false, code });
  }
  function drain(code: string) {
    for (const q of queue.splice(0)) refuse(q.id, code);
  }
  async function run() {
    if (closed || querying) return;
    while (queue.length) {
      const { id, query, inputs, expires } = queue.shift()!;
      const now = performance.now();
      if (now >= expires) continue;
      started = started.filter(t => now - t < 60000);
      if (started.length >= 30) { refuse(id, 'busy'); continue; }
      started.push(now);
      const controller = querying = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 25000);
      const result: CallResult = await call('app.query', { query, inputs }, controller.signal).catch(() => ({ ok: false }));
      clearTimeout(timeout);
      querying = undefined;
      if (closed) return;
      if (result.ok) send('answer', { id, ok: true, data: (result.value as { data: unknown }).data });
      else refuse(id, result.status === 422 ? 'refused' : result.status === 429 ? 'busy'
        : result.status === 404 ? 'unavailable' : 'failed');
    }
  }
  return {
    ready() { ready = true; schedule(); },
    visible() { if (document.hidden) drain('busy'); schedule(); },
    connected(live: boolean) {
      if (live && !online) failures = 0;
      online = live;
      if (!live) drain('failed');
      schedule();
    },
    manual(result?: CallResult) {
      manual = !result;
      failures = 0;
      if (result) {
        updating = undefined;
        record(result);
      }
      else schedule();
    },
    query({ id, query, inputs }: Query) {
      if (!Number.isInteger(id) || id < 0 || id > 1e9) return;
      try {
        if (!queries.includes(query) || !inputs || typeof inputs !== 'object' ||
          Object.prototype.toString.call(inputs) !== '[object Object]' || JSON.stringify(inputs).length > 2000)
          return refuse(id, 'refused');
      } catch { return refuse(id, 'refused'); }
      while (queue.length && queue[0].expires <= performance.now()) queue.shift();
      if (document.hidden || queue.length >= 3) return refuse(id, 'busy');
      if (!online) return refuse(id, 'failed');
      queue.push({ id, query, inputs, expires: performance.now() + 30000 });
      void run();
    },
    destroy() {
      closed = true;
      clearTimeout(timer);
      updating?.abort();
      querying?.abort();
      queue.length = 0;
    },
  };
}
