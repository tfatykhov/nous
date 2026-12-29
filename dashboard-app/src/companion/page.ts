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

export function dataAge(meta: unknown) {
  const { composedAt, live } = (meta ?? {}) as { composedAt?: string; live?: boolean };
  const date = new Date(composedAt ?? '');
  if (!Number.isFinite(date.getTime())) return live ? 'Live data' : 'Fixed content';
  return live
    ? 'Live data, updated ' + date.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })
    : 'Fixed content from ' + date.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
}

export function connectPage(frame: HTMLIFrameElement, view: {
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
      case 'ready':
        ready = true;
        clearTimeout(timeout);
        view.status('ready');
        break;
      case 'height':
        if (Number.isFinite(m.height)) view.height(Math.max(120, Math.min(4000, Math.round(m.height))));
        break;
      case 'link':
        if (typeof m.id === 'string') view.link(m.id);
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
    missed = 0;
    send('visible', { visible: !document.hidden });
  }
  function init() {
    if (!inner()) return view.status('unavailable');
    loaded = true;
    send('init', { data: latest, theme: theme() });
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
    update(data: unknown) {
      latest = data;
      if (loaded && pending === undefined) pending = setTimeout(flush, Math.max(0, next - performance.now()));
    },
    destroy() {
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
