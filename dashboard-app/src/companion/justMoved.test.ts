import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import AppFooterView from './catalog/AppFooterView.svelte';
import MemoryGraphView from './catalog/MemoryGraphView.svelte';
import CardWork from './CardWork.svelte';
import Companion from './Companion.svelte';
import Renderer from './Renderer.svelte';
import { store, SurfaceStore } from './store.svelte';
import { transport } from './transport';

// For half a second after a card was rebuilt or the list of cards moved, a
// press is not sent and the pressed control says why. The clock is moved by
// hand, so no test waits.

const SENTENCE = 'The page just changed. Check it and press again.';
const SURFACE = 'nous:continuation:intention_active:aaa001';

let now = 0;

function create(surfaceId: string, nonce: string, components: Record<string, unknown>[] = []) {
  return {
    version: 'v1.0',
    createSurface: {
      surfaceId,
      catalogId: 'nous-core',
      components,
      dataModel: { nodes: [{ id: 'n1', label: 'a fact' }] },
      metadata: { extensions: { com_nous_nonce: nonce } },
    },
  } as never;
}
const gone = (surfaceId: string) => ({ version: 'v1.0', deleteSurface: { surfaceId } }) as never;
const rebuilt = (surfaceId: string) => ({ version: 'v1.0', updateComponents: { surfaceId, components: [] } }) as never;

/** One row per piece of work. */
function rows(...work: string[]): Record<string, unknown>[] {
  return [
    { id: 'root', component: 'Column', children: work.map((_, i) => `r${i}`) },
    ...work.flatMap((name, i) => [
      { id: `r${i}`, component: 'Button', child: `r${i}_l`, action: { event: { name: 'cancel', context: { work: name } } } },
      { id: `r${i}_l`, component: 'Text', text: `Cancel ${name}` },
    ]),
  ];
}

async function settle(): Promise<void> {
  await new Promise((r) => setTimeout(r, 0));
  await tick();
}

beforeEach(() => {
  now = 100_000;
  vi.spyOn(performance, 'now').mockImplementation(() => now);
  store.reset();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('SurfaceStore — what counts as just moved', () => {
  let s: SurfaceStore;
  beforeEach(() => {
    s = new SurfaceStore();
    s.apply(null, create('a', 'a1'));
  });

  /** Counts for half a second, then no longer. */
  function expectMoved(change: () => void) {
    expect(s.justMoved()).toBe('');
    change();
    expect(s.justMoved()).toBe(SENTENCE);
    now += 499;
    expect(s.justMoved()).toBe(SENTENCE);
    now += 1;
    expect(s.justMoved()).toBe('');
  }

  it('a card that comes, goes or is rebuilt while the page is open', () => {
    expectMoved(() => s.apply(1, create('b', 'b1')));
    expectMoved(() => s.apply(2, rebuilt('b')));
    expectMoved(() => s.apply(3, gone('b')));
  });

  it('not a changed value', () => {
    s.apply(1, { version: 'v1.0', updateDataModel: { surfaceId: 'a', path: '/meta', value: {} } } as never);
    expect(s.justMoved()).toBe('');
  });

  it('after a reconnect only a card that is new, gone or another one under the same id', () => {
    s.apply(null, create('a', 'a1'));
    s.pruneAbsent(new Set(['a']));
    expect(s.justMoved()).toBe('');

    expectMoved(() => s.apply(null, create('a', 'a2')));
    expectMoved(() => s.apply(null, create('b', 'b1')));
    expectMoved(() => s.pruneAbsent(new Set(['a'])));

    // Gone when the page loads it again, although the list still had it.
    s.apply(null, gone('b'));
    expect(s.justMoved(), 'it was not shown').toBe('');
    expectMoved(() => s.apply(null, gone('a')));
  });

  it('a resync ordered by the server, and each card that comes back after it', () => {
    expectMoved(() => s.resync());
    expectMoved(() => s.apply(null, create('a', 'a1')));
  });

  it('not the first card of a fresh page', () => {
    s = new SurfaceStore();
    s.apply(null, create('a', 'a1'));
    expect(s.justMoved()).toBe('');
  });
});

describe('a press right after the change is not sent', () => {
  it('a button of a rebuilt card', async () => {
    const post = vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: 'cancelled' });
    store.apply(null, create(SURFACE, 'n1', rows('first', 'second')));
    const { getByText, getByRole, queryByRole } = render(Renderer, {
      props: { surfaceId: SURFACE, componentId: 'root' },
    });
    store.apply(1, gone(SURFACE));
    store.apply(2, create(SURFACE, 'n2', rows('second')));
    await tick();

    await fireEvent.click(getByText('Cancel second'));
    await settle();
    expect(post).not.toHaveBeenCalled();
    expect(getByRole('alert').textContent).toBe(SENTENCE);

    now += 500;
    await fireEvent.click(getByText('Cancel second'));
    await settle();
    expect(post).toHaveBeenCalledExactlyOnceWith(SURFACE, 'cancel', 'r0', { work: 'second' });
    expect(queryByRole('alert')).toBeNull();
  });

  it('a button of a card that moved up in the list', async () => {
    vi.spyOn(transport, 'connect').mockResolvedValue(undefined);
    const post = vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: '' });
    const upper = 'nous:continuation:intention_proposal:aaa001';
    const lower = 'nous:continuation:intention_proposal:bbb002';
    store.apply(null, create(upper, 'n1', rows('upper')));
    store.apply(null, create(lower, 'n2', rows('lower')));
    now += 500;
    const { getByText, getByRole } = render(Companion);
    store.apply(1, gone(upper));
    await tick();

    await fireEvent.click(getByText('Cancel lower'));
    await settle();
    expect(post).not.toHaveBeenCalled();
    expect(getByRole('alert').textContent).toBe(SENTENCE);
  });

  it('the footer: an action, a refresh and the second tap of close', async () => {
    const post = vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: false, message: 'sent' });
    const call = vi.spyOn(transport, 'callAgentFunction').mockResolvedValue({ ok: false, message: 'sent' });
    store.apply(null, create(SURFACE, 'n1'));
    const { getByText, getByRole } = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'footer', component: 'AppFooter', agentActions: [{ id: 'go', label: 'Go' }] },
      },
    });
    const work = render(CardWork, { props: { surfaceId: SURFACE } }).container;
    let seq = 0;
    for (const press of ['Go', 'refresh', 'sure? close']) {
      if (press === 'sure? close') await fireEvent.click(getByText('close'));
      store.apply(++seq, rebuilt(SURFACE));
      await fireEvent.click(getByText(press));
      await settle();
      expect(getByRole('alert').textContent, press).toBe(SENTENCE);
      expect(post.mock.calls.length + call.mock.calls.length, press).toBe(seq - 1);

      now += 500;
      if (press === 'sure? close') await fireEvent.click(getByText('close'));
      await fireEvent.click(getByText(press));
      await settle();
      const reason = press === 'sure? close' ? getByRole('alert') : work.querySelector('.failed .words span');
      expect(reason?.textContent, press).toBe('sent');
      expect(post.mock.calls.length + call.mock.calls.length, press).toBe(seq);
    }
  });

  it('a point of the memory graph', async () => {
    const call = vi.spyOn(transport, 'callAgentFunction').mockResolvedValue({ ok: true, message: '', value: {} });
    store.apply(null, create(SURFACE, 'n1'));
    const { container, getByRole } = render(MemoryGraphView, {
      props: { surfaceId: SURFACE, comp: { id: 'g', component: 'MemoryGraph', nodes: { path: '/nodes' } } },
    });
    store.apply(1, rebuilt(SURFACE));
    await fireEvent.click(container.querySelector('g.node')!);
    await settle();
    expect(call).not.toHaveBeenCalled();
    expect(getByRole('alert').textContent).toBe(SENTENCE);

    now += 500;
    await fireEvent.click(container.querySelector('g.node')!);
    await settle();
    expect(call).toHaveBeenCalledOnce();
  });
});
