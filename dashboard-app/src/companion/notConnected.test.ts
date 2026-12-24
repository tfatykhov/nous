import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import CardWork from './CardWork.svelte';
import Companion from './Companion.svelte';
import Renderer from './Renderer.svelte';
import { store } from './store.svelte';
import { Transport, transport, type StreamHandlers } from './transport';

// While the stream is not open, the card on screen may be out of date: a press
// sends nothing and says so where its answer would stand. The controls keep
// their look, so a short reconnect changes nothing on the card.

const SENTENCE =
  'Not sent: the page is not connected, so this card may be out of date. Press again when the connection is back.';
const SURFACE = 'nous:approval:hitl_checkpoint:aaa001';

/** A button, a graph and the footer on one card: every control that sends. */
function card(surfaceId: string) {
  return {
    version: 'v1.0',
    createSurface: {
      surfaceId,
      catalogId: 'nous-core',
      components: [
        { id: 'root', component: 'Column', children: ['yes', 'graph', 'footer'] },
        { id: 'yes', component: 'Button', child: 'yes_l', action: { event: { name: 'approve' } } },
        { id: 'yes_l', component: 'Text', text: 'Approve' },
        { id: 'graph', component: 'MemoryGraph', nodes: { path: '/nodes' } },
        { id: 'footer', component: 'AppFooter', agentActions: [{ id: 'go', label: 'Go' }] },
      ],
      dataModel: { nodes: [{ id: 'n1', label: 'a fact' }] },
      metadata: { extensions: { com_nous_nonce: 'n-' + surfaceId } },
    },
  } as never;
}

async function settle(): Promise<void> {
  await new Promise((r) => setTimeout(r, 0));
  await tick();
}

beforeEach(() => {
  store.reset();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('a press while the stream is not open', () => {
  it.each(['connecting', 'error', 'resyncing'] as const)('%s: nothing is sent, and each control says why', async (state) => {
    const sent = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => Response.json({ ok: true }));
    store.apply(null, card(SURFACE));
    store.connection = state;
    const { container, getByText, queryAllByRole } = render(Renderer, {
      props: { surfaceId: SURFACE, componentId: 'root' },
    });
    const work = render(CardWork, { props: { surfaceId: SURFACE } }).container;
    const alerts = () => queryAllByRole('alert').map((a) => a.textContent);

    await fireEvent.click(getByText('Approve'));
    await fireEvent.click(container.querySelector('g.node')!);
    await fireEvent.click(getByText('Go'));
    await settle();
    expect(alerts()).toEqual([SENTENCE, SENTENCE]);
    expect(work.querySelector('.failed .words span')?.textContent).toBe(SENTENCE);
    await fireEvent.click(work.querySelector('button')!);
    await fireEvent.click(getByText('refresh'));
    await settle();
    expect(work.querySelector('.failed .words span')?.textContent).toBe(SENTENCE);
    await fireEvent.click(getByText('close'));
    await fireEvent.click(getByText('sure? close'));
    await settle();
    expect(work.querySelector('.failed')).toBeNull();
    expect(alerts()).toEqual([SENTENCE, SENTENCE, SENTENCE]);
    expect(sent).not.toHaveBeenCalled();

    store.connection = 'live';
    await fireEvent.click(getByText('Approve'));
    await settle();
    expect(sent.mock.calls.map(([url]) => url)).toEqual(['/a2ui/action']);
  });

  it('the bar says so, and "close all apps", which has no place for an answer, waits', async () => {
    vi.spyOn(transport, 'connect').mockResolvedValue(undefined);
    store.apply(null, card('nous:chat:micro_app:aaa001'));
    store.apply(null, card('nous:chat:micro_app:bbb002'));
    const { container, getByText } = render(Companion);
    const closeAll = getByText('close all apps (2)') as HTMLButtonElement;

    store.connection = 'error';
    await tick();
    expect(container.querySelector('.conn')?.textContent).toBe('not connected');
    expect(closeAll.disabled).toBe(true);

    store.connection = 'live';
    await tick();
    expect(container.querySelector('.conn')?.textContent).toBe('live');
    expect(closeAll.disabled).toBe(false);
  });

  it('a short reconnect changes nothing on the card, and the focus stays', async () => {
    let stream!: StreamHandlers;
    const line = new Transport({
      backoffMs: 0,
      fetchImpl: (async (url: string) =>
        Response.json(
          url === '/a2ui/surfaces' ? { latest_seq: 1, surfaces: [{ surface_id: SURFACE }] } : card(SURFACE),
        )) as typeof fetch,
      streamFactory: (_url, handlers) => {
        stream = handlers;
        return { close: () => {} };
      },
    });
    await line.connect();
    stream.onOpen();
    const { container, getByText } = render(Renderer, { props: { surfaceId: SURFACE, componentId: 'root' } });
    const approve = getByText('Approve').closest('button')!;
    approve.focus();
    const changes: MutationRecord[] = [];
    const observer = new MutationObserver((records) => changes.push(...records));
    observer.observe(container, { subtree: true, childList: true, attributes: true, characterData: true });

    const dropped = stream;
    dropped.onError();
    expect(store.connection).toBe('error');
    await vi.waitFor(() => expect(stream).not.toBe(dropped));
    expect(store.connection).toBe('resyncing');
    stream.onOpen();
    expect(store.connection).toBe('live');
    await settle();

    expect(changes).toEqual([]);
    expect(document.activeElement).toBe(approve);
    observer.disconnect();
    line.stop();
  });
});
