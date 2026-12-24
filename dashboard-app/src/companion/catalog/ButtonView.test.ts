import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import CardWork from '../CardWork.svelte';
import Renderer from '../Renderer.svelte';
import { store } from '../store.svelte';
import { transport } from '../transport';

// #701: a findings card row holds Acknowledge / Resolve / Dismiss buttons for
// one finding. Each button kept its own success notice, so Acknowledge then
// Resolve left two contradictory notices under the same finding.

const SURFACE = 'button-test-surface';

async function settle(): Promise<void> {
  await new Promise((r) => setTimeout(r, 0));
  await tick();
}

function button(id: string, verb: string) {
  return [
    { id, component: 'Button', child: `${id}_l`, action: { event: { name: verb, context: {} } } },
    { id: `${id}_l`, component: 'Text', text: id },
  ];
}

function seed() {
  store.apply(null, {
    version: 'v1.0',
    createSurface: {
      surfaceId: SURFACE,
      catalogId: 'nous-core',
      components: [
        { id: 'root', component: 'Column', children: ['acts0', 'acts1'] },
        { id: 'acts0', component: 'Row', children: ['ack0', 'res0'] },
        { id: 'acts1', component: 'Row', children: ['ack1', 'dis1'] },
        ...button('ack0', 'heartbeat.acknowledge'),
        ...button('res0', 'heartbeat.resolve'),
        ...button('ack1', 'heartbeat.acknowledge'),
        ...button('dis1', 'heartbeat.dismiss'),
      ],
      dataModel: {},
      metadata: { extensions: { com_nous_nonce: 'test-nonce' } },
    },
  } as never);
}

beforeEach(() => {
  store.reset();
  vi.spyOn(transport, 'postAction').mockImplementation(async (_s, name) => ({
    ok: true,
    message: `done: ${name}`,
  }));
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('ButtonView label', () => {
  it('draws an address in the label as text, so the tap stays with the button', () => {
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'nous-core',
        components: [
          { id: 'root', component: 'Button', child: 'l', action: { event: { name: 'x', context: {} } } },
          { id: 'l', component: 'Text', text: 'Open https://a.b or [**this**](https://c.d)' },
        ],
        dataModel: {},
      },
    } as never);
    const { container } = render(Renderer, {
      props: { surfaceId: SURFACE, componentId: 'root' },
    });
    const label = container.querySelector('button')!;
    expect(label.querySelector('a')).toBeNull();
    expect(label.textContent?.trim()).toBe('Open https://a.b or this');
    expect(label.querySelector('strong')?.textContent).toBe('this');
  });
});

describe('ButtonView notices', () => {
  it('a press clears the success notice of its sibling buttons only', async () => {
    seed();
    const { container, getByText } = render(Renderer, {
      props: { surfaceId: SURFACE, componentId: 'root' },
    });
    await settle();
    const notices = () => [...container.querySelectorAll('.ok')].map((n) => n.textContent);

    await fireEvent.click(getByText('ack0'));
    await settle();
    expect(notices()).toEqual(['done: heartbeat.acknowledge']);

    await fireEvent.click(getByText('res0'));
    await settle();
    expect(notices()).toEqual(['done: heartbeat.resolve']);

    // Another finding's row is not a sibling: its press leaves row 0 alone.
    await fireEvent.click(getByText('dis1'));
    await settle();
    expect(notices()).toEqual(['done: heartbeat.resolve', 'done: heartbeat.dismiss']);
  });
});

describe('plain button feedback', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    seed();
  });
  afterEach(() => vi.useRealTimers());

  function show(componentId = 'root') {
    const buttons = render(Renderer, { props: { surfaceId: SURFACE, componentId } });
    const bar = render(CardWork, { props: { surfaceId: SURFACE } }).container;
    const notices = () => [...buttons.container.querySelectorAll('.ok')].map((n) => n.textContent);
    return { ...buttons, bar, notices };
  }

  async function press(button: HTMLElement, delay: number, message: string, ok = true) {
    vi.mocked(transport.postAction).mockImplementationOnce(
      () => new Promise((resolve) => setTimeout(() => resolve({ ok, message }), delay + 1)),
    );
    await fireEvent.click(button);
    await vi.advanceTimersByTimeAsync(delay);
  }

  it.each([0, 1000])('shows the answer at the button after %i ms', async (delay) => {
    const { getByText, bar, notices } = show('ack0');
    await press(getByText('ack0'), delay, 'Sent to Nous');
    expect(!!bar.querySelector('.working')).toBe(delay >= 1000);
    await vi.advanceTimersByTimeAsync(1);
    expect(bar.querySelector('.work-bar')).toBeNull();
    expect(notices()).toEqual(['Sent to Nous']);
    expect(store.doneAt[SURFACE]).toBeUndefined();
  });

  it.each([0, 1000])('replaces only the sibling notice after %i ms', async (delay) => {
    const { getByText, notices } = show();
    await fireEvent.click(getByText('ack0'));
    await fireEvent.click(getByText('dis1'));
    expect(notices()).toEqual(['done: heartbeat.acknowledge', 'done: heartbeat.dismiss']);
    await press(getByText('res0'), delay, '');
    await vi.advanceTimersByTimeAsync(1);
    expect(notices()).toEqual(['Done', 'done: heartbeat.dismiss']);
  });

  it.each([0, 1000])('shows one failure after %i ms', async (delay) => {
    const { getByText, bar, container, notices } = show();
    await press(getByText('ack0'), delay, 'Could not send', false);
    await vi.advanceTimersByTimeAsync(1);
    expect(bar.querySelector('.failed .words span')?.textContent).toBe(delay ? 'Could not send' : undefined);
    expect(container.querySelector('.err')?.textContent).toBe(delay ? undefined : 'Could not send');
    expect(notices()).toEqual([]);
  });

  it('ignores an old reply after the card has been replaced', async () => {
    const { getByText, notices } = show();
    await press(getByText('ack0'), 1000, 'Old reply');
    store.apply(1, { deleteSurface: { surfaceId: SURFACE } });
    seed();
    const token = store.beginActivity(SURFACE, 'refresh', 'refresh');
    await vi.advanceTimersByTimeAsync(1);
    expect(notices()).toEqual([]);
    expect(store.activity[SURFACE]?.token).toBe(token);
  });

  it('keeps a real update that arrived before the button answer', async () => {
    const { getByText, bar, notices } = show();
    const at = new Date().toISOString();
    await press(getByText('ack0'), 1000, 'Sent to Nous');
    store.apply(1, { version: 'v1.0', updateDataModel: {
      surfaceId: SURFACE, path: '/meta', value: { pendingAction: { id: 'check', label: 'Checking', at } },
    } });
    store.apply(2, { version: 'v1.0', updateDataModel: {
      surfaceId: SURFACE, path: '/meta', value: { composedAt: new Date().toISOString() },
    } });
    await vi.advanceTimersByTimeAsync(1);
    expect(bar.querySelector('.done strong')?.textContent).toBe('Updated');
    expect(bar.querySelector('.done .words span')?.textContent).toContain('Checking');
    expect(notices()).toEqual(['Sent to Nous']);
  });
});

describe('a link opens when its button is pressed', () => {
  const url = 'https://example.com/a';
  const call = { call: 'openUrl', args: { url } };
  afterEach(() => vi.unstubAllGlobals());

  it('opens nothing at draw time and one window per press', async () => {
    const open = vi.fn();
    vi.stubGlobal('open', open);
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'nous-core',
        components: [
          { id: 'root', component: 'Column', children: ['t', 'i', 'g', 'b', 'c'] },
          { id: 't', component: 'Text', text: call },
          { id: 'i', component: 'Image', url: call },
          { id: 'g', component: 'Text', text: { call: 'formatString', args: { value: { path: '/tmpl' } } } },
          { id: 'b', component: 'Button', child: 'bl', checks: [{ condition: call, message: 'no' }], action: { functionCall: call } },
          { id: 'bl', component: 'Text', text: 'go' },
          { id: 'c', component: 'Button', child: 'cl', action: { functionCall: call } },
          { id: 'cl', component: 'Text', text: 'open' },
        ],
        dataModel: { tmpl: `\${openUrl(url: '${url}')}` },
        metadata: { extensions: { com_nous_nonce: 'n' } },
      },
    } as never);
    const { getByText } = render(Renderer, { props: { surfaceId: SURFACE, componentId: 'root' } });
    await settle();
    expect(open).not.toHaveBeenCalled();

    await fireEvent.click(getByText('open'));
    await settle();
    expect(open).toHaveBeenCalledExactlyOnceWith(url, '_blank', 'noopener,noreferrer');
  });
});
