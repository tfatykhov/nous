import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import { connectPage, dataAge, pageLink, supportsPage } from './page';
import { store } from './store.svelte';
import { transport } from './transport';
import Renderer from './Renderer.svelte';

const links = [{ id: 'guide', label: 'Guide', url: 'https://example.invalid/' }];

function seed(id: string) {
  store.apply(null, {
    version: 'v1.0',
    createSurface: {
      surfaceId: id, catalogId: 'nous-core',
      components: [{ id: 'root', component: 'PageFrame', summary: 'Test drawing', version: 3, minHeight: 320, links }],
      dataModel: { meta: { live: true } },
      metadata: { extensions: { com_nous_title: 'Sample', com_nous_nonce: 'nonce' } },
    },
  } as never);
  return render(Renderer, { surfaceId: id, componentId: 'root' });
}

beforeEach(() => {
  store.reset();
  store.connection = 'live';
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Chrome/156.0');
  vi.useFakeTimers();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it('opens explicitly, embeds only a shell, and runs a single page across cards', async () => {
  const first = seed('nous:chat:page:abc');
  expect(first.container.textContent).toContain('Test drawing');
  expect(document.querySelector('iframe')).toBeNull();
  await fireEvent.click(first.container.querySelector('button')!);
  const frame = first.container.querySelector('iframe')!;
  expect(frame.getAttribute('src')).toBe('/a2ui/pages/nous%3Achat%3Apage%3Aabc/3/shell');
  expect(frame.getAttribute('referrerpolicy')).toBe('no-referrer');
  const second = seed('nous:chat:page:def');
  await fireEvent.click(second.container.querySelector('button')!);
  expect(document.querySelectorAll('iframe')).toHaveLength(1);
  expect(frame.isConnected).toBe(false);
  await vi.advanceTimersByTimeAsync(10000);
  await tick();
  expect(second.container.textContent).toContain('Try again');
  expect(document.querySelector('iframe')).toBeNull();
});

it('keeps the next page open when an earlier close finishes late', async () => {
  const first = seed('one');
  const second = seed('two');
  await fireEvent.click(first.container.querySelector('button')!);
  vi.advanceTimersByTime(501);
  let finish!: () => void;
  const close = vi.spyOn(transport, 'postAction').mockImplementation(() =>
    new Promise(resolve => { finish = () => resolve({ ok: true, message: '' }); }));
  await fireEvent.click(first.getByRole('button', { name: 'Close' }));
  expect(close).toHaveBeenCalledOnce();
  await fireEvent.click(second.container.querySelector('button')!);
  finish();
  await tick();
  expect(second.container.querySelector('iframe')).not.toBeNull();
});

it('keeps the summary on unsupported browsers', () => {
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Firefox/156');
  const card = seed('nous:chat:page:abc');
  expect(card.container.textContent).toContain('Open this in Chrome or Edge');
  expect(card.container.querySelector('button')).toBeNull();
  expect(supportsPage('Chrome/155.0')).toBe(false);
  expect(supportsPage('Chrome/156.0 Edg/157.0')).toBe(true);
  expect(dataAge({ live: false, composedAt: '2026-12-29T12:00:00Z' })).toContain('Fixed content from');
  expect(pageLink(links, 'unknown')).toBeNull();
  expect(pageLink([{ ...links[0], url: 'http://example.invalid' }], 'guide')).toBeNull();
  expect(pageLink(links, 'guide')).toEqual(links[0]);
});

describe('page channel', () => {
  function channel() {
    const frame = document.createElement('iframe');
    const postMessage = vi.fn();
    const inner = { postMessage } as unknown as Window;
    Object.defineProperty(frame, 'contentWindow', { value: { frames: [inner] } });
    const view = { status: vi.fn(), height: vi.fn(), error: vi.fn(), link: vi.fn() };
    const app = connectPage(frame, view);
    app.update('initial');
    frame.dispatchEvent(new Event('load'));
    const send = (data: unknown, source = inner) =>
      window.dispatchEvent(new MessageEvent('message', { source, origin: 'null', data }));
    return { app, view, postMessage, send };
  }

  it('accepts only the inner frame, clamps values, and never dispatches an action', () => {
    const action = vi.spyOn(transport, 'postAction');
    const call = vi.spyOn(transport, 'callAgentFunction');
    const { app, send, view } = channel();
    send({ type: 'ready' }, window);
    expect(view.status).not.toHaveBeenCalled();
    send({ type: 'ready' });
    expect(view.status).toHaveBeenCalledWith('ready');
    send({ type: 'height', height: -1 });
    send({ type: 'height', height: 9999 });
    send({ type: 'height', height: '320' });
    expect(view.height.mock.calls).toEqual([[120], [4000]]);
    send({ type: 'link', id: 'guide' });
    expect(view.link).toHaveBeenCalledWith('guide');
    for (let i = 0; i < 12; i++) send({ type: 'error', message: 'a'.repeat(500) });
    expect(view.error).toHaveBeenCalledTimes(10);
    expect(view.error).toHaveBeenCalledWith('a'.repeat(300));
    for (const type of ['action', 'app.close', 'chat', 'tool']) send({ type });
    expect(action).not.toHaveBeenCalled();
    expect(call).not.toHaveBeenCalled();
    app.destroy();
    send({ type: 'ready' });
    expect(view.status).toHaveBeenCalledTimes(1);
  });

  it('delivers the newest value at most four times a second and stops after three missed pongs', () => {
    const { app, postMessage, send, view } = channel();
    expect(postMessage.mock.calls[0][0]).toMatchObject({ type: 'init', data: 'initial' });
    send({ type: 'ready' });
    app.update(1);
    vi.advanceTimersByTime(1);
    app.update(2);
    app.update(3);
    vi.advanceTimersByTime(249);
    expect(postMessage.mock.calls.filter(([m]) => m.type === 'data').map(([m]) => m.data)).toEqual([1, 3]);
    vi.advanceTimersByTime(4750);
    send({ type: 'pong' });
    vi.advanceTimersByTime(15000);
    expect(view.status).not.toHaveBeenCalledWith('stopped');
    vi.advanceTimersByTime(5000);
    expect(view.status).toHaveBeenCalledWith('stopped');
    app.destroy();
    expect(vi.getTimerCount()).toBe(0);
  });
});
