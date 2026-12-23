import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import Renderer from './Renderer.svelte';
import { store } from './store.svelte';
import { transport } from './transport';

// One press per card at a time: while a button waits for its answer, no other
// control of the card sends. The lock is the card's activity record in the
// store, so it also holds for a view built anew.

const CARD = 'nous:approval:hitl_checkpoint:aaa001';
const OTHER = 'nous:approval:hitl_checkpoint:bbb002';

function apply(surfaceId: string) {
  store.apply(null, {
    version: 'v1.0',
    createSurface: {
      surfaceId,
      catalogId: 'nous-core',
      components: [
        { id: 'root', component: 'Column', children: ['yes', 'no', 'footer'] },
        { id: 'yes', component: 'Button', child: 'yes_l', action: { event: { name: 'approve' } } },
        { id: 'yes_l', component: 'Text', text: 'Approve' },
        { id: 'no', component: 'Button', child: 'no_l', action: { event: { name: 'reject' } } },
        { id: 'no_l', component: 'Text', text: 'Reject' },
        { id: 'footer', component: 'AppFooter' },
      ],
      dataModel: {},
      metadata: { extensions: { com_nous_nonce: 'n-' + surfaceId } },
    },
  } as never);
}

function show(surfaceId: string) {
  const view = render(Renderer, { props: { surfaceId, componentId: 'root' } });
  const button = (label: string) => view.getByText(label).closest('button')!;
  return { ...view, button };
}

/** Every press waits until its test answers it. */
let answers: ((result: { ok: boolean; message: string }) => void)[] = [];
const sent = () => vi.mocked(transport.postAction).mock.calls.map(([surfaceId, name]) => [surfaceId, name]);

async function answer(): Promise<void> {
  answers.shift()!({ ok: true, message: 'done' });
  await new Promise((r) => setTimeout(r, 0));
  await tick();
}

beforeEach(() => {
  store.reset();
  answers = [];
  vi.spyOn(transport, 'postAction').mockImplementation(() => new Promise((resolve) => answers.push(resolve)));
  // Both cards have been on the page for a while when the first press comes.
  const clock = vi.spyOn(performance, 'now').mockReturnValue(0);
  apply(CARD);
  apply(OTHER);
  clock.mockReturnValue(60_000);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('one press per card at a time', () => {
  it('while Approve waits, Reject and the footer are off; all are free after the answer', async () => {
    const { button } = show(CARD);
    await fireEvent.click(button('Approve'));
    expect(button('Approve').disabled).toBe(true);
    expect(button('Reject').disabled).toBe(true);
    expect(button('refresh').disabled).toBe(true);
    await fireEvent.click(button('Reject'));
    expect(sent()).toEqual([[CARD, 'approve']]);

    await answer();
    expect(button('Approve').disabled).toBe(false);
    expect(button('refresh').disabled).toBe(false);
    await fireEvent.click(button('Reject'));
    expect(sent()).toEqual([[CARD, 'approve'], [CARD, 'reject']]);
  });

  it('two presses in the same moment: the first counts', async () => {
    const { button } = show(CARD);
    void fireEvent.click(button('Approve'));
    void fireEvent.click(button('Reject'));
    await tick();
    expect(sent()).toEqual([[CARD, 'approve']]);
  });

  it('a view built anew stays locked, and another card is free', async () => {
    const first = show(CARD);
    await fireEvent.click(first.button('Approve'));
    first.unmount();

    const again = show(CARD);
    expect(again.button('Reject').disabled).toBe(true);
    again.unmount();
    const other = show(OTHER);
    await fireEvent.click(other.button('Reject'));
    expect(sent()).toEqual([[CARD, 'approve'], [OTHER, 'reject']]);
  });

  it('the lock ends with the answer when the person has moved on to another card', async () => {
    const view = show(CARD);
    await fireEvent.click(view.button('Approve'));
    await view.rerender({ surfaceId: OTHER });
    expect(view.button('Reject').disabled).toBe(false);

    await answer();
    await view.rerender({ surfaceId: CARD });
    expect(view.button('Approve').disabled).toBe(false);
    expect(view.button('Reject').disabled).toBe(false);
  });

  it('a request without an answer ends after a minute: the card is free and the button says why', async () => {
    vi.mocked(transport.postAction).mockRestore();
    store.connection = 'live';
    const minute = new AbortController();
    const limit = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(minute.signal);
    // No answer ever comes: only the signal ends the request.
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      (_url, init) => new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(new Error('aborted')))),
    );
    const { button, getByText } = show(CARD);
    await fireEvent.click(button('Approve'));
    expect(button('Reject').disabled).toBe(true);

    minute.abort();
    await vi.waitFor(() => expect(button('Reject').disabled).toBe(false));
    expect(button('Approve').disabled).toBe(false);
    getByText('No answer came back. Check the card before trying again.');
    expect(limit).toHaveBeenCalledWith(60_000);
  });
});
