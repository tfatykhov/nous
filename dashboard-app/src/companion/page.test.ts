import messages from "../../../tests/fixtures/a2ui_page_messages.json";
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import { connectPage, dataAge, pageLink, supportsPage } from './page';
import { store } from './store.svelte';
import { transport } from './transport';
import { chat } from './talk.svelte';
import Renderer from './Renderer.svelte';

const links = [{ id: 'guide', label: 'Guide', url: 'https://example.invalid/' }];

function seed(id: string, asks = false) {
  store.apply(null, {
    version: 'v1.0',
    createSurface: {
      surfaceId: id, catalogId: 'nous-core',
      components: [{ id: 'root', component: 'PageFrame', asks, summary: 'Test drawing', version: 3, minHeight: 320, links }],
      dataModel: { meta: { live: !asks } },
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
  function channel(reads?: Parameters<typeof connectPage>[1]["reads"]) {
    const frame = document.createElement('iframe');
    const postMessage = vi.fn();
    const inner = { postMessage } as unknown as Window;
    Object.defineProperty(frame, 'contentWindow', { value: { frames: [inner] } });
    const view = { status: vi.fn(), height: vi.fn(), error: vi.fn(), link: vi.fn() };
    const app = connectPage(frame, { ...view, reads });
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

  function live(interval = 15000) {
    const call = vi.fn().mockResolvedValue({ ok: true, value: messages.value });
    const checked = vi.fn();
    const test = channel({ call, checked, interval, queries: messages.frame.queries });
    test.app.reads!.connected(true);
    return { ...test, call, checked };
  }

  it('allows a declared query from init, maps errors and refuses invalid messages locally', async () => {
    const { app, send, postMessage, call } = live();
    expect(postMessage.mock.calls[0][0].can).toEqual(['query']);
    send(messages.query);
    await vi.advanceTimersByTimeAsync(1);
    expect(call).toHaveBeenCalledWith(messages.call.call, messages.call.args, expect.any(AbortSignal));
    expect(postMessage).toHaveBeenLastCalledWith(messages.answer, '*');
    for (const [status, answer] of [[422, messages.refused], [429, messages.hidden],
      [404, messages.unavailable], [500, messages.offline]] as const) {
      call.mockResolvedValueOnce({ ok: false, status, message: 'private' });
      send(messages.query);
      await vi.advanceTimersByTimeAsync(1);
      expect(postMessage).toHaveBeenLastCalledWith(answer, '*');
    }
    for (const bad of [{ query: 'unknown' }, { inputs: [] }, { inputs: { x: 'a'.repeat(2000) } }]) {
      send({ ...messages.query, ...bad });
      expect(postMessage).toHaveBeenLastCalledWith(messages.refused, '*');
    }
    postMessage.mockClear();
    for (const id of [-1, 1e9 + 1, 0.4, '1']) send({ ...messages.query, id });
    expect(postMessage).not.toHaveBeenCalled();
    app.reads!.connected(false);
    send(messages.query);
    expect(postMessage).toHaveBeenLastCalledWith(messages.offline, '*');
    expect(call).toHaveBeenCalledTimes(5);
    app.destroy();
  });

  it('limits the queue, cancels waiting requests on hide and drops late replies on replacement', async () => {
    const { app, send, postMessage, call } = live();
    let finish!: () => void;
    call.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({ ok: true, value: messages.value });
    }));
    for (let id = 1; id <= 5; id++) send({ ...messages.query, id });
    expect(call).toHaveBeenCalledOnce();
    expect(postMessage).toHaveBeenLastCalledWith({ ...messages.hidden, id: 5 }, '*');
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    document.dispatchEvent(new Event('visibilitychange'));
    for (let id = 2; id <= 4; id++) expect(postMessage).toHaveBeenCalledWith({ ...messages.hidden, id }, '*');
    send(messages.query);
    expect(postMessage).toHaveBeenLastCalledWith(messages.hidden, '*');
    hidden.mockReturnValue(false);
    app.destroy();
    const newer = live();
    finish();
    await vi.advanceTimersByTimeAsync(1);
    expect(postMessage).not.toHaveBeenCalledWith(messages.answer, '*');
    expect(newer.postMessage).not.toHaveBeenCalledWith(messages.answer, '*');
    newer.app.destroy();
  });

  it('times out calls after 25 seconds and drops expired waiting requests', async () => {
    const { app, send, postMessage, call } = live(0);
    call.mockImplementation((_name, _args, signal) => new Promise((_resolve, reject) =>
      signal.addEventListener('abort', () => reject(new Error()))));
    for (let id = 1; id <= 4; id++) send({ ...messages.query, id });
    await vi.advanceTimersByTimeAsync(25000);
    expect(postMessage).toHaveBeenCalledWith(messages.timeout, '*');
    await vi.advanceTimersByTimeAsync(25000);
    expect(call).toHaveBeenCalledTimes(2);
    app.destroy();
  });

  it('counts only dispatched queries against the rolling allowance', async () => {
    const { app, send, postMessage, call } = live();
    for (let i = 0; i < 31; i++) {
      send(messages.query);
      await vi.advanceTimersByTimeAsync(1);
    }
    expect(call).toHaveBeenCalledTimes(30);
    expect(postMessage).toHaveBeenLastCalledWith(messages.hidden, '*');
    await vi.advanceTimersByTimeAsync(60000);
    send(messages.query);
    expect(call).toHaveBeenCalledTimes(31);
    app.destroy();
  });

  it('runs only when ready, visible and online, pausing after three failures', async () => {
    const { app, send, call, checked } = live();
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    send({ type: 'ready' });
    await vi.advanceTimersByTimeAsync(20000);
    expect(call).not.toHaveBeenCalled();
    app.reads!.connected(false);
    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(1);
    expect(call).not.toHaveBeenCalled();
    call.mockResolvedValue({ ok: false });
    app.reads!.connected(true);
    const pong = setInterval(() => send({ type: 'pong' }), 4000);
    await vi.advanceTimersByTimeAsync(14999);
    expect(call).toHaveBeenCalledOnce();
    expect(call).toHaveBeenCalledWith('app.refresh', { auto: true }, expect.any(AbortSignal));
    await vi.advanceTimersByTimeAsync(45000);
    expect(call).toHaveBeenCalledTimes(3);
    expect(checked).toHaveBeenLastCalledWith(true, undefined);
    app.reads!.connected(false);
    app.reads!.connected(true);
    call.mockResolvedValue({ ok: true, value: messages.unchanged });
    await vi.advanceTimersByTimeAsync(1);
    expect(call).toHaveBeenCalledTimes(4);
    expect(checked).toHaveBeenLastCalledWith(false, messages.unchanged.checkedAt);
    app.destroy();
    clearInterval(pong);
    await vi.advanceTimersByTimeAsync(60000);
    expect(call).toHaveBeenCalledTimes(4);
  });
});

describe('questions from a page', () => {
  const fetchChat = vi.fn();
  const activation = { isActive: true };
  HTMLDialogElement.prototype.showModal ??= function () { this.open = true; };
  HTMLDialogElement.prototype.close ??= function () { this.open = false; };

  beforeEach(() => {
    Object.assign(chat, { available: true, status: 'live', starting: false });
    activation.isActive = true;
    Object.defineProperty(navigator, 'userActivation', { configurable: true, value: activation });
    vi.stubGlobal('fetch', fetchChat.mockReset());
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
    vi.spyOn(history, 'back').mockImplementation(() => {});
  });
  afterEach(() => {
    Reflect.deleteProperty(navigator, 'userActivation');
    vi.unstubAllGlobals();
  });

  async function open() {
    const card = seed('sample', true);
    await fireEvent.click(card.getByText('Open'));
    const frame = card.container.querySelector('iframe')!;
    const postMessage = vi.fn();
    const source = { postMessage } as unknown as Window;
    Object.defineProperty(frame.contentWindow!, '0', { value: source, configurable: true });
    frame.dispatchEvent(new Event('load'));
    const send = (data: unknown) => window.dispatchEvent(new MessageEvent('message', { source, origin: 'null', data }));
    return { card, frame, postMessage, send, ask: () => send(messages.ask) };
  }

  it('silently ignores bad ids and checks capability before the text', async () => {
    chat.available = false;
    const { postMessage, send } = await open();
    expect(postMessage.mock.calls[0][0].can).toBeUndefined();
    postMessage.mockClear();
    for (const id of [-1, 1e9 + 1, 0.4, '1']) send({ ...messages.ask, id });
    expect(postMessage).not.toHaveBeenCalled();
    send({ ...messages.ask, text: '/new' });
    expect(postMessage).toHaveBeenLastCalledWith({ ...messages.askCancelled, code: 'unavailable' }, '*');
  });

  it('checks gesture, readiness, visibility, New chat, link, connectivity and Cancel cooldown in order', async () => {
    const { card, send, ask, postMessage } = await open();
    const error = (code: string) => expect(postMessage).toHaveBeenLastCalledWith({ ...messages.askCancelled, code }, '*');
    activation.isActive = false;
    ask(); error('refused');
    activation.isActive = true;
    send({ ...messages.ask, text: '/new' }); error('refused');
    ask(); error('busy');
    send({ type: 'ready' });
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    ask(); error('busy');
    hidden.mockReturnValue(false);
    chat.starting = true;
    ask(); error('busy');
    chat.starting = false;
    send({ type: 'link', id: 'guide' });
    ask(); error('busy');
    await tick();
    await fireEvent.click(card.getByText('Cancel'));
    chat.status = 'offline';
    ask(); error('failed');
    chat.status = 'live';
    send({ ...messages.ask, text: messages.askTrim.input });
    send({ type: 'link', id: 'guide' });
    ask(); error('busy');
    await tick();
    expect(card.getByText('Test')).toBeTruthy();
    await fireEvent.click(card.getByText('Cancel'));
    error('cancelled');
    expect(card.queryByText('Open this link?')).toBeNull();
    await vi.advanceTimersByTimeAsync(9999);
    ask(); error('busy');
    await vi.advanceTimersByTimeAsync(1);
    ask();
    await tick();
    expect(card.getByText(messages.ask.text)).toBeTruthy();
    expect(fetchChat).not.toHaveBeenCalled();
  });

  it('delays Send again after hiding, shows failures and preserves the original question', async () => {
    const { card, send, ask, postMessage } = await open();
    send({ type: 'ready' });
    ask();
    await tick();
    const button = card.getByText('Send') as HTMLButtonElement;
    expect(document.activeElement).toBe(card.getByText('Cancel'));
    await vi.advanceTimersByTimeAsync(699);
    await fireEvent.click(button);
    expect(fetchChat).not.toHaveBeenCalled();
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(900);
    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(699);
    expect(button.disabled).toBe(true);
    await vi.advanceTimersByTimeAsync(60);
    expect(button.disabled).toBe(false);
    fetchChat.mockResolvedValueOnce(new Response('{}', { status: 429 }));
    await fireEvent.click(button);
    await vi.advanceTimersByTimeAsync(1);
    expect(JSON.parse(fetchChat.mock.calls[0][1].body).page).toEqual({ ...messages.askSend.page, version: 3 });
    expect(card.getByText('Your message was not sent.')).toBeTruthy();
    expect(postMessage).toHaveBeenCalledWith({ ...messages.askCancelled, code: 'busy' }, '*');
    ask();
    await tick();
    await vi.advanceTimersByTimeAsync(800);
    fetchChat.mockResolvedValueOnce(new Response('{"id":42}', { status: 202 }))
      .mockResolvedValueOnce(new Response('{"status":"stopped"}'));
    await fireEvent.click(card.getByText('Send'));
    await vi.advanceTimersByTimeAsync(1);
    expect(card.getByText('Nous did not answer. Look in the chat.')).toBeTruthy();
  });

  for (const stage of ['question', 'answer']) {
    it.each(['Hide', 'Close', 'Refresh', 'version', 'stopped'])('drops the ' + stage + ' on %s', async action => {
      vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: '' });
      const { send, ask, card, postMessage } = await open();
      send({ type: 'ready' });
      ask();
      await tick();
      const button = card.getByText('Send');
      let finish!: (response: Response) => void;
      if (stage === 'answer') {
        fetchChat.mockResolvedValueOnce(new Response('{"id":42}', { status: 202 }))
          .mockReturnValueOnce(new Promise(resolve => finish = resolve));
        await vi.advanceTimersByTimeAsync(800);
        await fireEvent.click(button);
        await vi.advanceTimersByTimeAsync(1);
        expect(card.getByText('Nous is answering')).toBeTruthy();
        ask();
        expect(postMessage).toHaveBeenCalledWith({ ...messages.askCancelled, code: 'busy' }, '*');
      }
      postMessage.mockClear();
      if (action === 'version') store.surfaces.sample.components.root.version = 4;
      else if (action === 'stopped') await vi.advanceTimersByTimeAsync(20000);
      else await fireEvent.click(card.getByText(action));
      await tick();
      expect(card.queryByRole('dialog')).toBeNull();
      if (stage === 'answer') {
        finish(new Response(JSON.stringify(messages.askDone)));
        await vi.advanceTimersByTimeAsync(1);
        expect(fetchChat.mock.calls[1][1].signal.aborted).toBe(true);
      } else expect(fetchChat).not.toHaveBeenCalled();
      expect(postMessage.mock.calls.some(([m]) => m.type === 'answer')).toBe(false);
    });
  }
});
